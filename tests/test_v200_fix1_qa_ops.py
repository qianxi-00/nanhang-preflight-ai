"""Regression tests for v2.0.0 B-line Round-1 audit fixes (P0-1..5, P1-1..11, P2-1..5)."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Barrier, Event, Lock
from time import monotonic
from types import SimpleNamespace
from zipfile import ZipFile

import pymupdf
import pytest
from sqlalchemy import event, select

from preflight_ai.app import qa_api, qa_worker
from preflight_ai.app.qa_api import TurnStreamHub
from preflight_ai.modules.qa import knowledge as qa_knowledge
from preflight_ai.modules.qa import turns as qa_turns
from preflight_ai.modules.qa.knowledge import Knowledge, _record, _split_sub_queries, query_terms_with_weights
from preflight_ai.modules.qa.turns import Turns
from preflight_ai.platform import qa_docreader, qa_index_store
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_docreader import DocReader
from preflight_ai.platform.qa_index_store import IndexStore, _bm25_rank, _quote_cjk_token_stats, versions
from preflight_ai.platform.qa_sync_ledger import PgListenHub, TURN_EVENTS_CHANNEL
from preflight_ai.platform.qa_turn_store import TurnStore


REPO_ROOT = Path(__file__).resolve().parents[1]
_W_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
_CT_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Override PartName="/word/document.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '</Types>'
)


def _make_docx(body_xml: str, *, extra_xml: dict[str, str] | None = None) -> bytes:
    doc_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{_W_NS}"><w:body>{body_xml}</w:body></w:document>'
    )
    buf = BytesIO()
    with ZipFile(buf, 'w') as zf:
        zf.writestr('[Content_Types].xml', _CT_XML)
        zf.writestr('word/document.xml', doc_xml.encode('utf-8'))
        for path, xml_str in (extra_xml or {}).items():
            zf.writestr(path, xml_str.encode('utf-8'))
    return buf.getvalue()


class _MemProvider:
    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.notices: list[dict] = []

    def publish(self, text: str, *, name: str = 'manual.txt') -> dict:
        data = text.encode('utf-8')
        digest = sha256(data).hexdigest()
        url = f'https://files.example.test/{digest}'
        self.files[url] = data
        return {'file_name': name, 'file_url': url, 'sha256': digest}

    def file(self, url: str) -> bytes:
        return self.files[url]

    def document_status(self, payload: dict) -> None:
        self.notices.append(payload)


def _line_parse(name: str, data: bytes) -> list[dict]:
    fmt = name.rsplit('.', 1)[-1].lower()
    return [
        {'quote': line, 'locator': {'format': fmt, 'start_line': i, 'end_line': i}}
        for i, line in enumerate(data.decode('utf-8').splitlines(), 1)
        if line.strip()
    ]


# ── P0-1: trailing_blocks preserved in _unit_text & _merge_two_units ────────


def test_p0_1_small_table_trailing_note_preserved():
    body = (
        '<w:p><w:r><w:t>3.1 锂电池携带限额</w:t></w:r></w:p>'
        '<w:tbl>'
        '  <w:tr>'
        '    <w:tc><w:p><w:r><w:t>类型</w:t></w:r></w:p></w:tc>'
        '    <w:tc><w:p><w:r><w:t>限值</w:t></w:r></w:p></w:tc>'
        '  </w:tr>'
        '  <w:tr>'
        '    <w:tc><w:p><w:r><w:t>备用电池</w:t></w:r></w:p></w:tc>'
        '    <w:tc><w:p><w:r><w:t>≤100Wh</w:t></w:r></w:p></w:tc>'
        '  </w:tr>'
        '</w:tbl>'
        '<w:p><w:r><w:t>注：超过160Wh锂电池严禁携带。</w:t></w:r></w:p>'
    )
    chunks = DocReader()('battery_note.docx', _make_docx(body))
    combined = '\n'.join(c['quote'] for c in chunks)
    assert '| 备用电池 | ≤100Wh |' in combined
    assert '注：超过160Wh锂电池严禁携带。' in combined

    # _merge_two_units must also preserve extra_unit['trailing_blocks'] on table merges.
    tbl_unit = {
        'blocks': [{'text': '| A | B |\n| --- | --- |\n| 1 | 2 |'}],
        'leading_blocks': [],
        'trailing_blocks': [],
        'body_clauses': [],
        'heading_clauses': [],
        'is_table': True,
        'has_body': True,
    }
    extra_unit = {
        'blocks': [{'text': '主说明'}],
        'leading_blocks': [],
        'trailing_blocks': [{'text': '尾注条款'}],
        'body_clauses': [],
        'heading_clauses': [],
        'is_table': False,
        'has_body': True,
    }
    merged = qa_docreader._merge_two_units(tbl_unit, extra_unit, prepend=False)
    text = qa_docreader._unit_text(merged)
    assert '主说明' in text and '尾注条款' in text


# ── P0-2: oversized table row with >=2 long columns keeps every cell <= budget


def test_p0_2_oversized_table_row_two_long_columns_lossless_and_within_budget():
    col1_parts = [f'故障现象{i:02d}客舱烟雾探测器告警闪烁并伴随异味' for i in range(1, 21)]
    col2_parts = [f'处置步骤{i:02d}立即使用海伦灭火瓶并持续浇水降温防复燃' for i in range(1, 21)]
    col1 = '；'.join(col1_parts) + '。'
    col2 = '；'.join(col2_parts) + '。'
    md = (
        '# 应急处置表\n'
        '| 风险项 | 故障现象 | 处置措施 |\n'
        '| --- | --- | --- |\n'
        f'| 锂电池热失控 | {col1} | {col2} |\n'
    )
    chunks = DocReader(chunk_max_chars=320, chunk_overlap_chars=40)('multi_long_cols.md', md.encode('utf-8'))
    assert len(chunks) >= 3
    for chunk in chunks:
        assert len(chunk['quote']) <= 320
        for line in chunk['quote'].splitlines():
            if line.startswith('|'):
                assert line.endswith('|')
                assert line.count('|') == 4
    combined = '\n'.join(c['quote'] for c in chunks)
    # Zero dropped columns: every single item from col 0, col 1, and col 2 must survive!
    assert '锂电池热失控' in combined
    for i in (1, 10, 20):
        assert f'故障现象{i:02d}' in combined
        assert f'处置步骤{i:02d}' in combined

    # Narrow budget must also stay strictly <= budget (never overshoot due to max(12, ...)).
    narrow_row = '| 标签 | 第一列很长很长的说明文本 | 第二列很长很长的处置文本 |'
    narrow_budget = 22  # 3*3+1=10 overhead, only 12 chars available
    pieces = qa_docreader._split_oversized_table_row(narrow_row, 3, narrow_budget, 4)
    assert pieces
    assert all(len(p) <= narrow_budget for p in pieces)


# ── P0-3: _PYMUPDF_LOCK serializes concurrent PDF parses ────────────────────


def test_p0_3_pymupdf_lock_serializes_concurrent_pdf_parsing(monkeypatch):
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=595, height=842)
        page.insert_text((80, 120), '3.1 客舱安全检查要求：起飞前核对全部应急设备状态正常。', fontname='china-s', fontsize=11)
        pdf_bytes = doc.tobytes()
    finally:
        doc.close()

    real_open = pymupdf.open
    active = [0]
    peak = [0]
    guard = Lock()

    class _TrackedDoc:
        def __init__(self, inner):
            self._inner = inner

        def __len__(self):
            return len(self._inner)

        def __iter__(self):
            return iter(self._inner)

        def close(self):
            try:
                return self._inner.close()
            finally:
                with guard:
                    active[0] -= 1

    def tracked_open(*args, **kwargs):
        with guard:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        return _TrackedDoc(real_open(*args, **kwargs))

    monkeypatch.setattr(qa_docreader.pymupdf, 'open', tracked_open)
    barrier = Barrier(4, timeout=5)

    def worker(_):
        barrier.wait()
        return DocReader()('c.pdf', pdf_bytes)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(worker, range(4)))
    assert peak[0] == 1
    assert all(len(r) == 1 and '客舱安全检查要求' in r[0]['quote'] for r in results)


# ── P0-4: non-blocking async L2->L1 warmup & no persistent _cjk_positions ───


def test_p0_4_l2_cold_search_never_blocks_for_sync_prewarm_and_drops_cjk_positions(tmp_path, monkeypatch):
    store = IndexStore(f'sqlite:///{(tmp_path / "p04.db").as_posix()}', initialize=True)
    provider = _MemProvider()
    try:
        qa = Knowledge(store, provider=provider, parser=_line_parse)
        qa.submit('d1', 'v1', provider.publish('锂电池热失控海伦灭火瓶持续降温\n客舱日常巡视记录', name='手册1.txt'))
        assert qa.once()
        qa.submit('d2', 'v1', provider.publish('紧急撤离出口灯光确认\n客舱广播词标准流程', name='手册2.txt'))
        assert qa.once()

        with store._cache_lock:
            store._lex_cache.clear()
            store._lex_cache_chunks = 0

        # Ensure synchronous _load_lexical_versions is NEVER called on L2 request thread!
        def forbid_sync_load(*args, **kwargs):
            raise AssertionError('L2 cold query must NOT synchronously invoke _load_lexical_versions')

        monkeypatch.setattr(store, '_load_lexical_versions', forbid_sync_load)

        hits = store.lexical([('d1', 1), ('d2', 1)], ['锂电池', '灭火瓶'], 5, query_text='锂电池 灭火瓶')
        assert hits and hits[0]['document_id'] == 'd1'

        # Background thread warms L1 asynchronously using its own DB connection, without _cjk_positions!
        assert store.wait_lexical_warmup(timeout=5.0) is True
        assert ('d1', 1) in store._lex_cache
        for block in store._lex_cache.values():
            assert all('_cjk_positions' not in row for row in block['rows'])
    finally:
        store.close()


# ── P0-5 & P1-9: TurnStreamHub PG wakeup, exception survival, loop switch, close


def test_p0_5_and_p1_9_turn_stream_hub_pg_wakeup_exception_survival_loop_switch_and_close():
    # 1. PG LISTEN NOTIFY arriving during _fetch_batch must bump _wake_seq and re-fetch immediately (not hang 30s).
    class _FakePgHub:
        def __init__(self):
            self.connected = True
            self.callbacks: list = []

        def register_callback(self, channel, payload, cb):
            self.callbacks.append(cb)

        def unregister_callback(self, channel, payload, cb):
            if cb in self.callbacks:
                self.callbacks.remove(cb)

        def fire(self, payload=''):
            for cb in list(self.callbacks):
                cb(payload)

        def close(self):
            self.connected = False

    async def scenario_pg_and_exception():
        pg = _FakePgHub()
        call_num = [0]

        class _StubTurns:
            def events_batch(self, keys):
                call_num[0] += 1
                if call_num[0] == 1:
                    # Simulate PG NOTIFY arriving right in the middle of _fetch_batch!
                    pg.fire('turn')
                    return {k: (None, [('progress', {'stage': 'faq_match'})]) for k in keys}
                if call_num[0] == 2:
                    return {k: ('supported', [('progress', {'stage': 'faq_match'}), ('done', {'status': 'supported'})]) for k in keys}
                if call_num[0] == 3:
                    raise RuntimeError('unexpected transient driver bug')
                return {k: ('supported', [('done', {'status': 'supported'})]) for k in keys}

        hub = TurnStreamHub(_StubTurns(), poll_seconds=10.0)
        hub._pg_hub = pg
        pg.register_callback(TURN_EVENTS_CHANNEL, '', hub._on_external_wakeup)
        try:
            t0 = monotonic()
            slot = hub.register(('s1', 'r1'), immediate=True)
            while not slot.done:
                await asyncio.wait_for(slot.event.wait(), timeout=2.0)
                slot.event.clear()
            # Must complete in << 1s (NOT wait 30s fallback!)
            assert monotonic() - t0 < 2.0
            assert call_num[0] == 2
            hub.unregister(slot)

            # 2. Uncaught RuntimeError inside _fetch_batch must notify slot AND keep _runner alive!
            slot_err = hub.register(('s2', 'r2'), immediate=True)
            await asyncio.wait_for(slot_err.event.wait(), timeout=2.0)
            assert isinstance(slot_err.error, RuntimeError)
            hub.unregister(slot_err)
            assert hub._runner is not None and not hub._runner.done()

            # Subsequent stream still works because dispatcher survived!
            slot_ok = hub.register(('s3', 'r3'), immediate=True)
            await asyncio.wait_for(slot_ok.event.wait(), timeout=2.0)
            assert slot_ok.done is True
            hub.unregister(slot_ok)

            # 3. P1-9: close() wakes active waiting SSE slot immediately!
            slot_wait = hub.register(('s4', 'r4'), immediate=False)
            assert not slot_wait.event.is_set()
            hub.close()
            await asyncio.wait_for(slot_wait.event.wait(), timeout=1.0)
            assert slot_wait.closed is True
            assert hub.closed is True
        finally:
            hub.close()

    asyncio.run(scenario_pg_and_exception())

    # 4. Multi-event-loop switch cancels old runner and cleanly rebinds without cross-loop RuntimeError.
    class _SimpleTurns:
        def events_batch(self, keys):
            return {k: ('supported', [('done', {'status': 'supported'})]) for k in keys}

    hub2 = TurnStreamHub(_SimpleTurns(), poll_seconds=0.05)
    try:
        async def run_one(req_id: str):
            slot = hub2.register(('sess', req_id), immediate=True)
            try:
                await asyncio.wait_for(slot.event.wait(), timeout=2.0)
                assert slot.done is True
            finally:
                hub2.unregister(slot)

        asyncio.run(run_one('r-loop-1'))
        asyncio.run(run_one('r-loop-2'))
    finally:
        hub2.close()


# ── P1-1..P1-4 & P2-2: qa_docreader heading/box/numbering/PDF/MD fixes ──────


def test_p1_1_docx_styled_unnumbered_long_heading_not_swallowed():
    styles_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:styles xmlns:w="{_W_NS}">'
        f'  <w:style w:type="paragraph" w:styleId="H2">'
        f'    <w:name w:val="heading 2"/><w:pPr><w:outlineLvl w:val="1"/></w:pPr>'
        f'  </w:style>'
        f'</w:styles>'
    )
    body = (
        '<w:p><w:pPr><w:pStyle w:val="H2"/></w:pPr>'
        '  <w:r><w:t>关于客舱乘务员航前协作准备及安全检查程序说明</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>乘务长须在旅客登机前完成全部应急设备复核。</w:t></w:r></w:p>'
    )
    chunks = DocReader()('styled_heading.docx', _make_docx(body, extra_xml={'word/styles.xml': styles_xml}))
    assert len(chunks) == 1
    assert '说明乘务长' not in chunks[0]['quote']
    assert chunks[0]['locator']['section'] == '关于客舱乘务员航前协作准备及安全检查程序说明'


def test_p1_2_sequential_top_level_numbered_chapter_advances_section_stack():
    txt = (
        '1 总则\n'
        '1.1 适用范围\n'
        '本手册适用于全体客舱乘务员。\n'
        '2 客舱职责\n'
        '2.1 航前准备\n'
        '3、核对灭火瓶压力表与有效日期。\n'
    )
    chunks = DocReader()('chapters.txt', txt.encode('utf-8'))
    sec_paths = [c['locator'].get('section') for c in chunks]
    assert any(s == '2 客舱职责 / 2.1 航前准备' for s in sec_paths)
    assert all(not (s and s.startswith('1 总则 / 2.1')) for s in sec_paths)
    assert all(not (s and '3、核对' in s) for s in sec_paths)


def test_p1_3_pdf_single_row_callout_box_falls_back_to_prose():
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=595, height=842)
        page.insert_text((70, 80), '3.1 充电宝管理规定：随身携带不得托运。', fontname='china-s', fontsize=11)
        # Single-row, 2-column bordered callout box.
        xs = [70, 140, 510]
        ys = [120, 165]
        for y in ys:
            page.draw_line((xs[0], y), (xs[-1], y))
        for x in xs:
            page.draw_line((x, ys[0]), (x, ys[-1]))
        page.insert_text((80, 148), '特别提示', fontname='china-s', fontsize=10)
        page.insert_text((155, 148), '严禁在客舱内使用座椅电源给充电宝充电。', fontname='china-s', fontsize=10)
        pdf_bytes = doc.tobytes()
    finally:
        doc.close()

    chunks = DocReader()('callout.pdf', pdf_bytes)
    combined = '\n'.join(c['quote'] for c in chunks)
    assert '特别提示' in combined
    assert '严禁在客舱内使用座椅电源给充电宝充电。' in combined


def test_p1_4_docx_ilvl_override_lvloverride_and_pdf_continuation_guards():
    # 1. DOCX: style sets numId=1, ilvl=0; paragraph overrides ONLY ilvl=1; numbering has lvlOverride/lvl.
    styles_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:styles xmlns:w="{_W_NS}">'
        f'  <w:style w:type="paragraph" w:styleId="ListBase">'
        f'    <w:pPr><w:numPr><w:numId w:val="1"/><w:ilvl w:val="0"/></w:numPr></w:pPr>'
        f'  </w:style>'
        f'</w:styles>'
    )
    numbering_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:numbering xmlns:w="{_W_NS}">'
        f'  <w:abstractNum w:abstractNumId="1">'
        f'    <w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/></w:lvl>'
        f'    <w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2"/></w:lvl>'
        f'  </w:abstractNum>'
        f'  <w:num w:numId="1">'
        f'    <w:abstractNumId w:val="1"/>'
        f'    <w:lvlOverride w:ilvl="1">'
        f'      <w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="lowerLetter"/><w:lvlText w:val="(%2)"/></w:lvl>'
        f'    </w:lvlOverride>'
        f'  </w:num>'
        f'</w:numbering>'
    )
    body = (
        '<w:p><w:pPr><w:pStyle w:val="ListBase"/></w:pPr><w:r><w:t>主检查项目总要求说明</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:pStyle w:val="ListBase"/><w:numPr><w:ilvl w:val="1"/></w:numPr></w:pPr>'
        '  <w:r><w:t>核对压力表处于绿区</w:t></w:r></w:p>'
    )
    chunks = DocReader()('ilvl.docx', _make_docx(body, extra_xml={
        'word/styles.xml': styles_xml, 'word/numbering.xml': numbering_xml,
    }))
    combined = '\n'.join(c['quote'] for c in chunks)
    assert '1. 主检查项目总要求说明' in combined
    assert '(a) 核对压力表处于绿区' in combined

    # 2. PDF: (a) upper-page table on p1 followed by new table "| A320标准 | B737标准 |" on p2 must NOT falsely inherit;
    #         (b) bottom table on p2 followed by "续表" + headerless rows on p3 MUST inherit header!
    doc = pymupdf.open()
    try:
        xs = [70, 260, 500]
        # Page 1: small table in upper half (y=120..210).
        p1 = doc.new_page(width=595, height=842)
        ys1 = [120, 165, 210]
        for y in ys1:
            p1.draw_line((xs[0], y), (xs[-1], y))
        for x in xs:
            p1.draw_line((x, ys1[0]), (x, ys1[-1]))
        for r, (c1, c2) in enumerate([('设备名称', '检查项目'), ('灭火瓶', '检查铅封完好')]):
            p1.insert_text((80, ys1[r] + 25), c1, fontname='china-s', fontsize=10)
            p1.insert_text((270, ys1[r] + 25), c2, fontname='china-s', fontsize=10)

        # Page 2: brand-new table "| A320标准 | B737标准 |" at top + bottom table ending at y=720.
        p2 = doc.new_page(width=595, height=842)
        ys2a = [110, 155, 200]
        for y in ys2a:
            p2.draw_line((xs[0], y), (xs[-1], y))
        for x in xs:
            p2.draw_line((x, ys2a[0]), (x, ys2a[-1]))
        for r, (c1, c2) in enumerate([('A320标准', 'B737标准'), ('4名乘务员', '4名乘务员')]):
            p2.insert_text((80, ys2a[r] + 25), c1, fontname='china-s', fontsize=10)
            p2.insert_text((270, ys2a[r] + 25), c2, fontname='china-s', fontsize=10)

        ys2b = [600, 660, 720]
        for y in ys2b:
            p2.draw_line((xs[0], y), (xs[-1], y))
        for x in xs:
            p2.draw_line((x, ys2b[0]), (x, ys2b[-1]))
        for r, (c1, c2) in enumerate([('物品类别', '装载要求'), ('氧气瓶', '检查压力不低于1500PSI')]):
            p2.insert_text((80, ys2b[r] + 30), c1, fontname='china-s', fontsize=10)
            p2.insert_text((270, ys2b[r] + 30), c2, fontname='china-s', fontsize=10)

        # Page 3: "续表" label followed by headerless continuation rows.
        p3 = doc.new_page(width=595, height=842)
        p3.insert_text((70, 95), '续表', fontname='china-s', fontsize=10)
        ys3 = [115, 165, 215]
        for y in ys3:
            p3.draw_line((xs[0], y), (xs[-1], y))
        for x in xs:
            p3.draw_line((x, ys3[0]), (x, ys3[-1]))
        for r, (c1, c2) in enumerate([('防烟面罩', '真空包装完好'), ('应急手电', '指示灯正常闪烁')]):
            p3.insert_text((80, ys3[r] + 28), c1, fontname='china-s', fontsize=10)
            p3.insert_text((270, ys3[r] + 28), c2, fontname='china-s', fontsize=10)

        pdf_bytes = doc.tobytes()
    finally:
        doc.close()

    pdf_chunks = DocReader()('cont_guard.pdf', pdf_bytes)
    p2_text = '\n'.join(c['quote'] for c in pdf_chunks if c['locator']['page'] == 2)
    p3_text = '\n'.join(c['quote'] for c in pdf_chunks if c['locator']['page'] == 3)
    assert '| A320标准 | B737标准 |\n| --- | --- |' in p2_text
    assert '| 物品类别 | 装载要求 |\n| --- | --- |\n| 防烟面罩 | 真空包装完好 |' in p3_text


def test_p2_2_docreader_polish_five_items():
    # 1. No-space chapter heading "第一章总则" recognized without matching prose.
    assert qa_docreader._is_heading_line('第一章总则')[:3] == (True, 1, '第一章 总则')
    assert qa_docreader._is_heading_line('第一章中规定了乘务员应当遵守的原则')[0] is False

    # 2. Consecutive MD/TXT headings produce zero orphan heading-only chunks.
    md = '# 第一章 总则\n## 1.1 适用范围\n### 1.1.1 细则\n客舱乘务员须严格遵守本手册。\n'
    md_chunks = DocReader()('nested.md', md.encode('utf-8'))
    assert len(md_chunks) == 1
    assert md_chunks[0]['locator']['section'] == '第一章 总则 / 1.1 适用范围 / 1.1.1 细则'

    # 3. Multi-line leading headings before oversized table retain original top-down order [H1, H2].
    rows = ''.join(
        f'| 行{i:02d} | 详细操作规范内容第{i:02d}项须严格落实双人确认要求并记录。 |\n'
        for i in range(1, 16)
    )
    tbl_md = '| 序号 | 要求 |\n| --- | --- |\n' + rows
    blocks = [
        {'text': '3 风险管理', 'page': None, 'section': '3 风险管理', 'major_section': '3 风险管理',
         'leaf_heading': '3 风险管理', 'clause': None, 'is_heading': True, 'is_clause_start': False, 'is_table': False},
        {'text': '3.2 舱门风险', 'page': None, 'section': '3 风险管理 / 3.2 舱门风险', 'major_section': '3 风险管理 / 3.2 舱门风险',
         'leaf_heading': '3.2 舱门风险', 'clause': '3.2', 'is_heading': True, 'is_clause_start': True, 'is_table': False},
        {'text': tbl_md, 'page': None, 'section': '3 风险管理 / 3.2 舱门风险', 'major_section': '3 风险管理 / 3.2 舱门风险',
         'leaf_heading': '3.2 舱门风险', 'clause': '3.2', 'is_heading': False, 'is_clause_start': False, 'is_table': True},
    ]
    tbl_chunks = qa_docreader._chunk_blocks(blocks, 'docx', max_chars=300, overlap=40)
    first_q = tbl_chunks[0]['quote']
    assert first_q.index('3 风险管理') < first_q.index('3.2 舱门风险')

    # 4. Borderless 2-col KV table in PDF stays in row-by-row order (not scrambled into all keys then all values).
    kv_items = [
        (50.0, 100.0, 150.0, 114.0, '文件编号', False, 1),
        (320.0, 100.0, 480.0, 114.0, 'CSN-CCOM-01', False, 1),
        (50.0, 140.0, 150.0, 154.0, '生效日期', False, 1),
        (320.0, 140.0, 480.0, 154.0, '2026-01-01', False, 1),
        (50.0, 180.0, 150.0, 194.0, '编制部门', False, 1),
        (320.0, 180.0, 480.0, 194.0, '客舱安全部', False, 1),
        (50.0, 220.0, 150.0, 234.0, '适用机型', False, 1),
        (320.0, 220.0, 480.0, 234.0, 'A320/B737', False, 1),
    ]
    ordered_kv = qa_docreader._order_pdf_items_reading_order(kv_items, page_width=595.0, page_height=842.0)
    assert [it[4] for it in ordered_kv[:4]] == ['文件编号', 'CSN-CCOM-01', '生效日期', '2026-01-01']

    # 5. Multi-line wrapped PDF block uses original visual line count so large gap isn't falsely stitched.
    # 5 original lines spanning 75pt -> true line_h = 15pt -> line_gap = 27pt; next block 36pt below must NOT merge!
    prose_items = [
        (70.0, 100.0, 500.0, 175.0, '这是一段原先占五行的客舱安全说明正文但未以句号结尾', False, 5),
        (70.0, 211.0, 500.0, 226.0, '独立的新段落内容。', False, 1),
    ]
    merged_prose = qa_docreader._merge_wrapped_pdf_prose(prose_items)
    assert len(merged_prose) == 2


# ── P1-5 & P2-1 & P2-3: partial embedding safety, dynamic byte batching, 4xx abort


def test_p1_5_p2_1_p2_3_partial_embedding_safety_byte_batching_and_4xx_abort(tmp_path):
    store = IndexStore(f'sqlite:///{(tmp_path / "p15.db").as_posix()}', initialize=True)
    provider = _MemProvider()
    try:
        # 1. Partial batch failure during _index() must leave versions.embedding_id = None for backfill!
        fail_second = [0]

        def flaky_embed(batch):
            fail_second[0] += 1
            if fail_second[0] == 2:
                err = RuntimeError('temporary 502')
                err.status_code = 502
                raise err
            return [[1.0, 0.0, 0.0, 0.0] for _ in batch]

        qa = Knowledge(store, provider=provider, parser=_line_parse, embed=flaky_embed, embedding_id='model-A')
        text = '\n'.join(f'第{i}条客舱锂电池检查细则' for i in range(70))  # 3 batches: 32, 32, 6
        qa.submit('doc-part', 'v1', provider.publish(text, name='manual.txt'))
        assert qa.once() is True

        with store.engine.connect() as conn:
            ver_row = conn.execute(
                select(versions.c.status, versions.c.embedding_id)
                .where(versions.c.document_id == 'doc-part', versions.c.version == 1)
            ).one()
        assert ver_row.status == 'completed'
        assert ver_row.embedding_id is None
        assert store.embedding_backlog('model-A') == [('doc-part', 1, None)]

        # Direct set_embeddings with partial vectors must return False and NOT stamp embedding_id!
        assert store.set_embeddings('doc-part', 1, None, 'model-A', [(0, [1.0, 0.0, 0.0, 0.0])]) is False
        assert store.set_embeddings('doc-part', 1, None, 'model-A', [(i, None) for i in range(70)]) is False

        # Healthy backfill embeds ALL 70 chunks and stamps model-A.
        qa_ok = Knowledge(
            store, provider=provider, parser=_line_parse,
            embed=lambda batch: [[1.0, 0.0, 0.0, 0.0] for _ in batch],
            embedding_id='model-A',
        )
        assert qa_ok.backfill_one_embedding() is True
        assert store.embedding_backlog('model-A') == []

        # Model switch model-A -> model-B with 1 failed batch must NOT stamp model-B or corrupt model-A!
        fail_switch = [0]

        def flaky_switch_embed(batch):
            fail_switch[0] += 1
            if fail_switch[0] == 2:
                err = RuntimeError('temporary 503')
                err.status_code = 503
                raise err
            return [[0.0, 1.0, 0.0, 0.0] for _ in batch]

        qa_switch = Knowledge(store, provider=provider, parser=_line_parse, embed=flaky_switch_embed, embedding_id='model-B')
        assert qa_switch.backfill_one_embedding() is False
        with store.engine.connect() as conn:
            cur_emb = conn.scalar(
                select(versions.c.embedding_id)
                .where(versions.c.document_id == 'doc-part', versions.c.version == 1)
            )
        assert cur_emb == 'model-A'

        # 2. P2-3: allow_partial=True aborts immediately on non-retryable 401/403/404 without running remaining batches.
        auth_calls = [0]

        def auth_fail_embed(batch):
            auth_calls[0] += 1
            err = RuntimeError('unauthorized')
            err.status_code = 401
            raise err

        qa_auth = Knowledge(store, provider=provider, parser=_line_parse, embed=auth_fail_embed, embedding_id='model-C', lease_seconds=10)
        with pytest.raises(RuntimeError):
            qa_auth._vectors([f't{i}' for i in range(100)], keep=lambda: None, allow_partial=True)
        assert auth_calls[0] == 1  # Sequential short-lease aborted on batch 1 of 4!

        auth_calls[0] = 0
        qa_auth_par = Knowledge(store, provider=provider, parser=_line_parse, embed=auth_fail_embed, embedding_id='model-C')
        with pytest.raises(RuntimeError):
            qa_auth_par._vectors([f't{i}' for i in range(32 * 16)], allow_partial=True)
        assert auth_calls[0] <= 4  # Parallel pool (max_workers=4) aborted remaining 12 batches!

        # 3. P2-1: set_embeddings dynamic ~1.5 MB byte batching splits high-dim vectors into multiple UPDATE statements.
        high_dim = 4096
        unit = [1.0] + [0.0] * (high_dim - 1)
        qa_hi = Knowledge(store, provider=provider, parser=_line_parse)
        qa_hi.submit('doc-hi', 'v1', provider.publish('\n'.join(f'高维片段{i}' for i in range(110)), name='hi.txt'))
        assert qa_hi.once() is True
        upd_sqls: list[str] = []

        def cap_upd(conn, cursor, statement, parameters, context, executemany):
            if statement.lower().startswith('update qa_index_chunks'):
                upd_sqls.append(statement)

        event.listen(store.engine, 'before_cursor_execute', cap_upd)
        try:
            assert store.set_embeddings('doc-hi', 1, None, 'emb-4096', [(i, unit) for i in range(110)]) is True
        finally:
            event.remove(store.engine, 'before_cursor_execute', cap_upd)
        # 110 rows * 16384B = 1.8 MB > 1.5 MB budget -> split into >= 2 UPDATE statements (not 1 giant batch)!
        assert len(upd_sqls) >= 2

        # P2-1: _invalidate_version_cache and close() prune idle _load_locks.
        store._version_load_lock(('lex', 'doc-hi', 1))
        assert ('lex', 'doc-hi', 1) in store._load_locks
        store._invalidate_version_cache('doc-hi', 1)
        assert ('lex', 'doc-hi', 1) not in store._load_locks
    finally:
        store.close()
    assert len(store._load_locks) == 0


# ── P1-6: 4 lexical recall edge cases ───────────────────────────────────────


def test_p1_6_lexical_recall_four_edge_cases(tmp_path):
    # 1. Fallback subword takes MAX score per parent (not first hit).
    rows = [
        {
            'document_id': 'doc-both', 'version': 1, 'position': 0,
            'quote': '检查手提式设备以及客舱灭火瓶压力表。',
            'locator': {'format': 'txt', 'start_line': 1, 'end_line': 1},
            'body': {'file_name': 'a.txt', 'file_url': 'https://files.test/a'},
            'terms': ' 手提 灭火瓶 ',
        },
        {
            'document_id': 'doc-low-only', 'version': 1, 'position': 0,
            'quote': '检查手提行李放置位置。',
            'locator': {'format': 'txt', 'start_line': 1, 'end_line': 1},
            'body': {'file_name': 'b.txt', 'file_url': 'https://files.test/b'},
            'terms': ' 手提 ',
        },
    ]
    # '手提' has high DF (df=90/100 -> low IDF) and appears FIRST; '灭火瓶' has low DF (df=1/100 -> high IDF).
    active_terms = [('手提', 90), ('灭火瓶', 1)]
    parents = {'手提': '手提式灭火瓶', '灭火瓶': '手提式灭火瓶'}
    weights = {'手提': 0.25, '灭火瓶': 0.25}
    ranked = _bm25_rank(rows, 100, 10000, active_terms, term_weights=weights, fallback_parents=parents)
    assert ranked[0]['document_id'] == 'doc-both'

    # Compare against identical quote containing ONLY '灭火瓶' vs BOTH '手提'+'灭火瓶': both get high IDF score.
    rows_cmp = [
        {
            'document_id': 'doc-only-low', 'version': 1, 'position': 0,
            'quote': '手提行李检查。',
            'locator': {'format': 'txt', 'start_line': 1, 'end_line': 1},
            'body': {'file_name': 'x.txt', 'file_url': 'https://files.test/x'},
            'terms': ' 手提 ',
        },
        {
            'document_id': 'doc-both-same-len', 'version': 1, 'position': 0,
            'quote': '手提灭火瓶。',
            'locator': {'format': 'txt', 'start_line': 1, 'end_line': 1},
            'body': {'file_name': 'y.txt', 'file_url': 'https://files.test/y'},
            'terms': ' 手提 灭火瓶 ',
        },
    ]
    ranked2 = _bm25_rank(rows_cmp, 100, 10000, active_terms, term_weights=weights, fallback_parents=parents)
    assert ranked2[0]['document_id'] == 'doc-both-same-len'

    # 2. _quote_cjk_token_stats counts adjacent single-char 2-grams emitted by _emit_cjk_exact_tokens.
    # Find a synthetic 2-char pair tokenized as two single chars by jieba default mode.
    oov_pair = '鹍鹏'
    exact_counts, _ = _quote_cjk_token_stats(f'民航{oov_pair}测试{oov_pair}复核')
    assert exact_counts.get(oov_pair, 0) == 2

    # 3. sync_item rename updates versions.display_name and refreshes L1 _lex_cache title boost!
    store = IndexStore(f'sqlite:///{(tmp_path / "p16_rename.db").as_posix()}', initialize=True)
    try:
        for did, fname in (('d-keep', '普通说明.txt'), ('d-rename', '旧标题.txt')):
            assert store.sync_item({
                'document_id': did, 'operation': 'create', 'version': 'v1',
                'file_name': fname, 'file_url': f'https://files.test/{did}.txt', 'category': '手册',
            })['result'] == 'ok'
            assert store.sync_item({'document_id': did, 'operation': 'enable', 'version': 'v2'})['result'] == 'ok'
            claim = store.claim(60)
            rec = _record({'quote': '执行应急撤离检查核对步骤。', 'locator': {'format': 'txt', 'start_line': 1, 'end_line': 1}}, 'txt', file_name=fname)
            assert store.finish(claim, records=[rec], actual_format='txt') is True

        # Rename d-rename to include '应急撤离' so title boost elevates it above d-keep!
        assert store.sync_item({
            'document_id': 'd-rename', 'operation': 'update', 'version': 'v3',
            'file_name': '应急撤离专册.txt', 'file_url': 'https://files.test/d-rename.txt', 'category': '手册',
        })['result'] == 'ok'
        assert ('d-rename', 1) not in store._lex_cache
        hits = store.lexical([('d-keep', 1), ('d-rename', 1)], ['应急撤离'], 2, query_text='应急撤离')
        assert hits[0]['document_id'] == 'd-rename'
    finally:
        store.close()

    # 4. Comma before "当...时应" must NOT split away the subject ("锂电池").
    assert _split_sub_queries('锂电池冒烟起火，当火势失控时应如何处置？') == ['锂电池冒烟起火，当火势失控时应如何处置？']

    # Sub-query RRF floor with depth=4 and 4 sub-queries must not starve sub-query #3/#4 (floor=1).
    sub_lists = [
        [{'document_id': f'd{q}', 'version': 1, 'position': p} for p in range(3)]
        for q in range(4)
    ]
    merged = qa_knowledge._fused(sub_lists, 4, weights=[1.2, 1.0, 1.0, 1.0], floor_per_list=1)
    assert {k[0] for k in merged} == {'d0', 'd1', 'd2', 'd3'}


# ── P1-7 & P1-8: _ground_quote security, FAQ spin, round-2 merge, _terms ────


def test_p1_7_ground_quote_blocks_numeric_decimal_negation_and_ellipsis_bypasses():
    # 1. Punctuation-stripped bypass blocked for numbers & clauses & sentence-bridged negation drop.
    with pytest.raises(qa_turns._TurnFailure):
        qa_turns._ground_quote('随身行李最大重量为 1.5 kg。', '最大重量为15kg')
    with pytest.raises(qa_turns._TurnFailure):
        qa_turns._ground_quote('参见本手册第 3.2.1 条规定执行。', '第321条规定')
    with pytest.raises(qa_turns._TurnFailure):
        qa_turns._ground_quote('禁止携带。可以托运。', '携带可以托运')

    # 2. Decimal truncation bypass blocked in _match_unit_anchor.
    with pytest.raises(qa_turns._TurnFailure):
        qa_turns._ground_quote('单件行李最大重量为 1.5kg。', '5kg')
    with pytest.raises(qa_turns._TurnFailure):
        qa_turns._ground_quote('氧浓度误差小于 0.2%。', '2%')
    assert qa_turns._ground_quote('单件行李最大重量为 1.5kg。', '1.5kg') == '1.5kg'

    # 3. Ellipsis span > 300 chars rejected.
    wide_orig = '严禁违规操作，' + ('普通中间说明条款内容。' * 35) + '在满足条件后允许使用。'
    with pytest.raises(qa_turns._TurnFailure):
        qa_turns._ground_quote(wide_orig, '严禁违规操作...允许使用')

    # 4. _cn_to_int year digits & space replacement in _extract_negations.
    assert qa_turns._cn_to_int('二〇二六') == 2026
    assert '2026' in qa_turns._extract_numbers('本手册于二〇二六年正式生效')
    assert '6' not in qa_turns._extract_numbers('本手册于二〇二六年正式生效')
    # Benign compound removal uses space so flanking chars cannot glue into a false negation ('严'+'不同'+'禁').
    assert qa_turns._extract_negations('严不同禁') == set()


def test_p1_8_faq_wait_no_busy_spin_round2_keeps_new_evidence_and_terms_intact(tmp_path):
    # 1. _terms preserves aviation compounds without chopping on 从/把/向/之/等/目的地.
    assert '从严' in qa_turns._terms('从严原则是什么')
    assert '等级' in qa_turns._terms('风险等级怎么划分')
    assert '目的' in qa_turns._terms('目的地机场如何确认')
    assert '风向' in qa_turns._terms('起飞风向和航向如何判断')
    assert '航向' in qa_turns._terms('起飞风向和航向如何判断')
    assert '把手' in qa_turns._terms('舱门把手卡阻怎么处置')

    # 2. Follower waiting on inflight FAQ embedding returns None immediately when remaining_seconds()==0 (zero spin).
    store = TurnStore(f'sqlite:///{(tmp_path / "p18.db").as_posix()}', initialize=True)
    try:
        stub_kb = SimpleNamespace(embed=object(), _vectors=lambda texts: [[1.0, 0.0] for _ in texts], embedding_id='e1')
        turns = Turns(store, knowledge=stub_kb, model=None)
        use_np = qa_turns.np is not None
        key = ('"etag-1"', 'e1', use_np)
        turns._faq_vec_inflight[key] = Event()  # Simulates slow leader never setting event
        faqs = [{'faq_id': 'f1', 'version': 'v1', 'question': '怎么检查氧气瓶', 'answer': '核对绿区'}]
        t0 = monotonic()
        with qa_turns._turn_deadline(0.0):
            res = turns._faq_cosine_scores('"etag-1"', '氧气瓶', faqs)
        assert res is None
        assert monotonic() - t0 < 0.2

        # 3. Round-2 search merge keeps `new` chunks even when round-1 had 16 chunks!
        round1_ev = [
            {
                'chunk_id': f'doc/v1/{i}',
                'document_id': 'doc',
                'version': 'v1',
                'file_name': '手册.txt',
                'preview_url': 'https://files.example.test/m.txt',
                'quote': f'第一轮普通条款第{i}条内容说明。',
                'locator': {'format': 'txt', 'start_line': i, 'end_line': i},
            }
            for i in range(1, 17)
        ]
        round2_ev = [
            {
                'chunk_id': 'doc/v1/99',
                'document_id': 'doc',
                'version': 'v1',
                'file_name': '手册.txt',
                'preview_url': 'https://files.example.test/m.txt',
                'quote': '第二轮关键补查证据：超过160Wh严禁携带。',
                'locator': {'format': 'txt', 'start_line': 99, 'end_line': 99},
            }
        ]
        search_calls = [0]

        class _TwoRoundKB:
            def snapshot(self):
                return [['doc', 1, '手册.txt']]

            def search(self, scope, query):
                search_calls[0] += 1
                return round1_ev if search_calls[0] == 1 else round2_ev

        seen_evidence_ids: list[list[str]] = []

        def two_round_model(op, payload, schema):
            assert op == 'answer'
            seen_evidence_ids.append([e['chunk_id'] for e in payload['evidence']])
            if len(seen_evidence_ids) == 1:
                return schema(
                    paragraphs=[{
                        'text': '第一轮说明。',
                        'citations': [{'chunk_id': 'doc/v1/1', 'quote': '第一轮普通条款第1条内容说明。'}],
                    }],
                    uncovered=['超过160Wh的锂电池携带限制'],
                    search_query='160Wh 锂电池 携带限制',
                )
            return schema(
                paragraphs=[{
                    'text': '超过160Wh严禁携带。',
                    'citations': [{'chunk_id': 'doc/v1/99', 'quote': '第二轮关键补查证据：超过160Wh严禁携带。'}],
                }],
                uncovered=[],
            )

        store.ensure_fresh_faq_ready()
        turns2 = Turns(store, knowledge=_TwoRoundKB(), model=two_round_model)
        turns2.submit({
            'session_id': '11111111-1111-4111-8111-111111111111',
            'request_id': 'r2-keep-new',
            'question': '超过160Wh锂电池能否携带？',
        })
        assert turns2.once() is True
        assert len(seen_evidence_ids) == 2
        assert 'doc/v1/99' in seen_evidence_ids[1]
        assert 'doc/v1/1' in seen_evidence_ids[1]
        assert len(seen_evidence_ids[1]) == 16
    finally:
        store.close()


# ── P2-4 & P2-5 & P1-11: qa_worker lease/stop, db_reader sessions, bash quote


def test_p2_4_qa_worker_turn_lease_tightened_no_inflight_and_index_checks_stop(tmp_path, monkeypatch):
    # 1. Unused _discard_future removed.
    assert not hasattr(qa_worker, '_discard_future')

    # 2. _index respects stop.is_set() and releases lease cleanly without calling parser/finish.
    store = IndexStore(f'sqlite:///{(tmp_path / "p24.db").as_posix()}', initialize=True)
    provider = _MemProvider()
    try:
        qa = Knowledge(store, provider=provider, parser=lambda *a: (_ for _ in ()).throw(AssertionError('must not parse')))
        qa.submit('doc-stop', 'v1', provider.publish('测试停止', name='s.txt'))
        claim = store.claim(60)
        assert claim is not None
        stop = Event()
        stop.set()
        qa_worker._process_index_claim(qa, claim, stop=stop)
        # Claim was not completed/failed, still reclaimable.
        with store.engine.connect() as conn:
            st = conn.scalar(select(versions.c.status).where(versions.c.document_id == 'doc-stop', versions.c.version == 1))
        assert st == 'processing'
    finally:
        store.close()

    # 3. main() tightens Turns lease_seconds to min(qa_lease_seconds, max(30, qa_turn_timeout_seconds // 2)).
    db_url = f'sqlite:///{(tmp_path / "p24_lease.db").as_posix()}'
    cfg = Settings(
        _env_file=None,
        qa_database_url=db_url,
        qa_provider_base_url='http://business.example.test:8081',
        qa_provider_token='synthetic-provider',
        qa_file_origin='http://files.example.test:8080',
        model_backend='openai',
        model_base_url='https://api.example.test/v1',
        model_name='m1',
        qa_lease_seconds=180,
        qa_turn_timeout_seconds=90,
    )
    ts, is_ = qa_worker._stores(cfg)
    ts.initialize()
    is_.initialize()
    ts.close()
    is_.close()

    captured: list[Turns] = []
    monkeypatch.setattr(qa_worker, 'Settings', lambda: cfg)
    monkeypatch.setattr(qa_worker, 'configure_logging', lambda *a, **k: None)
    monkeypatch.setattr(qa_worker, 'create_structured_model', lambda s: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(qa_worker.signal, 'signal', lambda *a: None)
    monkeypatch.setattr(qa_worker, 'serve', lambda stop, *, turns, knowledge, poll_seconds, turn_threads: captured.append(turns))
    monkeypatch.setattr(sys, 'argv', ['qa_worker'])
    qa_worker.main()
    assert len(captured) == 1
    assert captured[0].lease_seconds == 45  # min(180, max(30, 90 // 2)) == 45


def test_p2_5_db_reader_list_qa_sessions_not_crowded_out_by_chatty_session(tmp_path):
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from tools.test_console.db_reader import DatabaseReader  # noqa: PLC0415

    db_url = f'sqlite:///{(tmp_path / "p25_sess.db").as_posix()}'
    store = TurnStore(db_url, initialize=True)
    try:
        store.ensure_fresh_faq_ready()
        sid_quiet = '11111111-1111-4111-8111-111111111111'
        sid_chatty = '22222222-2222-4222-8222-222222222222'
        # Create quiet session with 1 turn, then chatty session with 15 turns (15 > 2 * 5).
        store.submit(sid_quiet, 'q-1', '静默会话问题', {'scope': []}, 60, lambda r: ('done', {'status': 'failed'}))
        claim = store.claim(30, lambda r: ('done', {'status': 'failed'}))
        store.finish(claim, [('done', {'request_id': 'q-1', 'status': 'supported', 'answer': 'ok', 'sources': [], 'uncovered': []})])

        for i in range(1, 16):
            rid = f'c-{i:02d}'
            store.submit(sid_chatty, rid, f'高频会话第{i}轮', {'scope': []}, 60, lambda r: ('done', {'status': 'failed'}))
            c = store.claim(30, lambda r: ('done', {'status': 'failed'}))
            store.finish(c, [('done', {'request_id': rid, 'status': 'supported', 'answer': 'ok', 'sources': [], 'uncovered': []})])

        reader = DatabaseReader(db_url)
        try:
            res = reader.list_qa_sessions(limit=2)
            assert res['connected'] is True
            sids = [item['session_id'] for item in res['items']]
            assert sids == [sid_chatty, sid_quiet]
        finally:
            reader.close()
    finally:
        store.close()


def test_p1_11_pack_offline_dotenv_quote_preserves_dollar_in_credentials():
    pack_text = (REPO_ROOT / 'deploy' / 'intranet' / 'pack_offline.sh').read_text(encoding='utf-8')
    assert 'DATABASE_URL=${QUOTED_DATABASE_URL}' in pack_text
    assert 'SERVICE_TOKEN=${QUOTED_SERVICE_TOKEN}' in pack_text
    assert 'HIAGENT_API_KEY=${QUOTED_HIAGENT_API_KEY}' in pack_text

    bash_bin = shutil.which('bash')
    if not bash_bin:
        pytest.skip('bash not available')
    script = (
        'dotenv_quote() { local val="${1:-}"; printf "\'%s\'" "${val//\'/\'\\\\\'\'}"; }\n'
        'SECRET=\'P@ss$WORD$123\'\n'
        'LINE="HIAGENT_API_KEY=$(dotenv_quote "$SECRET")"\n'
        'eval "$LINE"\n'
        'printf \'%s\' "$HIAGENT_API_KEY"\n'
    ).encode('utf-8')
    proc = subprocess.run([bash_bin], input=script, capture_output=True, check=True)
    assert proc.stdout.decode('utf-8') == 'P@ss$WORD$123'
