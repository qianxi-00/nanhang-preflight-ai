"""Comprehensive v2.0.0 Stage 2B tests: 600-char parser, Contextual Retrieval, BM25+, MySQL batching, SiliconFlow rerank."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
import json
import logging
from threading import Barrier
from time import sleep
from zipfile import ZipFile

import httpx
import pymupdf
import pytest
from sqlalchemy import event, select

from preflight_ai.modules.qa import knowledge as qa_knowledge
from preflight_ai.modules.qa import turns as qa_turns
from preflight_ai.modules.qa.knowledge import (
    Knowledge,
    _MAX_CHUNKS,
    _RERANK_CANDIDATES,
    _fused,
    _record,
    _split_sub_queries,
    _terms,
    contextual_text,
    query_terms_with_weights,
)
from preflight_ai.platform import qa_docreader, qa_index_store
from preflight_ai.platform.qa_docreader import DocReader
from preflight_ai.platform.qa_embedding import EmbeddingClient
from preflight_ai.platform.qa_index_store import IndexStore, _bm25_rank, chunks as chunk_table
from preflight_ai.platform.qa_rerank import Reranker, RerankError
from preflight_ai.platform.wakeup import TOPIC_QA_WORK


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


# ── 1. Dead Code Removal & Default 600-Char Config ──────────────────────────


def test_docreader_dead_code_removed_and_600_char_defaults():
    for dead_name in (
        '_MAX_CHARS', '_OVERLAP', '_SEMANTIC_MIN', '_SEMANTIC_TARGET',
        '_SEMANTIC_MAX', '_SEMANTIC_OVERLAP', '_unit_contains_line',
        '_read_remote', 'ReadRequest', 'ReadResponse',
    ):
        assert not hasattr(qa_docreader, dead_name), f'dead symbol {dead_name} must be removed'

    reader = DocReader()
    assert (reader.chunk_max_chars, reader.chunk_overlap_chars) == (600, 80)
    assert _MAX_CHUNKS == 16384
    assert _RERANK_CANDIDATES == 36
    assert not hasattr(qa_index_store, '_formal_source')
    assert not hasattr(qa_index_store, '_pg_tsquery_expr')
    assert not hasattr(qa_index_store, 'WORKBENCH_FILE_ORIGIN')


# ── 2. DOCX Deep Fixes: styles.xml, numbering.xml, vMerge & gridSpan ────────


def test_docx_styles_wps_numeric_ids_and_numbering_auto_restore():
    styles_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:styles xmlns:w="{_W_NS}">'
        f'  <w:style w:type="paragraph" w:styleId="1">'
        f'    <w:name w:val="heading 1"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr>'
        f'  </w:style>'
        f'  <w:style w:type="paragraph" w:styleId="2">'
        f'    <w:name w:val="heading 2"/><w:pPr><w:outlineLvl w:val="1"/></w:pPr>'
        f'  </w:style>'
        f'  <w:style w:type="paragraph" w:styleId="3">'
        f'    <w:basedOn w:val="2"/><w:pPr><w:outlineLvl w:val="2"/></w:pPr>'
        f'  </w:style>'
        f'</w:styles>'
    )
    numbering_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:numbering xmlns:w="{_W_NS}">'
        f'  <w:abstractNum w:abstractNumId="10">'
        f'    <w:lvl w:ilvl="0"><w:start w:val="3"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1"/></w:lvl>'
        f'    <w:lvl w:ilvl="1"><w:start w:val="2"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2"/></w:lvl>'
        f'    <w:lvl w:ilvl="2"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2.%3"/></w:lvl>'
        f'  </w:abstractNum>'
        f'  <w:abstractNum w:abstractNumId="20">'
        f'    <w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="(%1)"/></w:lvl>'
        f'    <w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="lowerLetter"/><w:lvlText w:val="%2)"/></w:lvl>'
        f'  </w:abstractNum>'
        f'  <w:num w:numId="1"><w:abstractNumId w:val="10"/></w:num>'
        f'  <w:num w:numId="2"><w:abstractNumId w:val="20"/></w:num>'
        f'</w:numbering>'
    )
    body = (
        '<w:p><w:pPr><w:pStyle w:val="1"/><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>'
        '  <w:r><w:t>安全管控</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:pStyle w:val="2"/><w:numPr><w:ilvl w:val="1"/><w:numId w:val="1"/></w:numPr></w:pPr>'
        '  <w:r><w:t>舱门防误放</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:pStyle w:val="3"/><w:numPr><w:ilvl w:val="2"/><w:numId w:val="1"/></w:numPr></w:pPr>'
        '  <w:r><w:t>双人确认流程</w:t></w:r></w:p>'
        # Two unpunctuated numbered list items must NOT merge together and must carry (1), (2), a) prefixes.
        '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="2"/></w:numPr></w:pPr>'
        '  <w:r><w:t>开关舱门前执行双人交叉核对确保滑梯处于正确预位状态</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="2"/></w:numPr></w:pPr>'
        '  <w:r><w:t>确认机外廊桥或客梯车对接稳固且舱门视窗无异常障碍</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:numPr><w:ilvl w:val="1"/><w:numId w:val="2"/></w:numPr></w:pPr>'
        '  <w:r><w:t>异常卡阻立即停止操作并向机长报告</w:t></w:r></w:p>'
    )
    docx_bytes = _make_docx(body, extra_xml={'word/styles.xml': styles_xml, 'word/numbering.xml': numbering_xml})
    chunks = DocReader()('wps_manual.docx', docx_bytes)
    assert len(chunks) >= 1
    combined = '\n'.join(c['quote'] for c in chunks)
    assert '3 安全管控' in combined
    assert '3.2 舱门防误放' in combined
    assert '3.2.1 双人确认流程' in combined
    assert '(1) 开关舱门前执行双人交叉核对' in combined
    assert '(2) 确认机外廊桥或客梯车对接稳固' in combined
    assert 'a) 异常卡阻立即停止操作并向机长报告' in combined
    # List items stayed on separate lines (not merged into one run-on sentence).
    assert '(1) 开关舱门前执行双人交叉核对确保滑梯处于正确预位状态\n(2) 确认机外廊桥' in combined
    # Full 3-level section path & restored clause number preserved in locator.
    assert chunks[0]['locator']['section'] == '3 安全管控 / 3.2 舱门防误放 / 3.2.1 双人确认流程'
    assert chunks[0]['locator']['clause'] == '3.2.1'


def test_docx_vmerge_fills_category_downward_across_600_char_table_splits_and_handles_gridspan():
    rows = [
        '<w:tr>'
        '  <w:tc><w:p><w:r><w:t>应急类别</w:t></w:r></w:p></w:tc>'
        '  <w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr><w:p><w:r><w:t>处置细则与要求</w:t></w:r></w:p></w:tc>'
        '</w:tr>'
    ]
    for i in range(1, 13):
        vmerge_tag = '<w:vMerge w:val="restart"/>' if i == 1 else '<w:vMerge/>'
        cat_text = '锂电池失火处置' if i == 1 else ''
        rows.append(
            '<w:tr>'
            f'  <w:tc><w:tcPr>{vmerge_tag}</w:tcPr><w:p><w:r><w:t>{cat_text}</w:t></w:r></w:p></w:tc>'
            f'  <w:tc><w:p><w:r><w:t>阶段{i:02d}</w:t></w:r></w:p></w:tc>'
            f'  <w:tc><w:p><w:r><w:t>立即使用海伦灭火瓶扑灭明火并持续浇水降温防止第{i:02d}步复燃扩散。</w:t></w:r></w:p></w:tc>'
            '</w:tr>'
        )
    body = f'<w:p><w:r><w:t>3.3 锂电池应急处置</w:t></w:r></w:p><w:tbl>{"".join(rows)}</w:tbl>'
    chunks = DocReader(chunk_max_chars=450, chunk_overlap_chars=60)('vmerge.docx', _make_docx(body))
    table_chunks = [c for c in chunks if '| --- |' in c['quote']]
    assert len(table_chunks) >= 2
    for chunk in table_chunks:
        assert len(chunk['quote']) <= 450
        # Every split table chunk retains the vertically merged column-0 category label!
        assert '锂电池失火处置' in chunk['quote']
        for line in chunk['quote'].splitlines():
            if line.startswith('|') and '---' not in line and '应急类别' not in line:
                assert '| 锂电池失火处置 |' in line
                assert line.endswith('|')


def test_oversized_table_row_splits_without_broken_half_pipes():
    long_detail = '；'.join(f'步骤{j:02d}确认客舱设备状态并向乘务长报告核对结果' for j in range(1, 20)) + '。'
    md = (
        '# 3.4 应急核对表\n'
        '| 编号 | 类别 | 具体操作步骤 |\n'
        '| --- | --- | --- |\n'
        f'| A01 | 失火处置 | {long_detail} |\n'
    )
    chunks = DocReader(chunk_max_chars=260, chunk_overlap_chars=40)('long_row.md', md.encode('utf-8'))
    assert len(chunks) >= 2
    for chunk in chunks:
        assert len(chunk['quote']) <= 260
        for line in chunk['quote'].splitlines():
            if line.startswith('|'):
                # Balanced pipe delimiters and exact 3 columns on every row!
                assert line.endswith('|'), f'broken half-pipe row: {line!r}'
                assert line.count('|') == 4, f'unexpected column count: {line!r}'
        assert '| A01 | 失火处置 |' in chunk['quote']


# ── 3. PDF Deep Fixes: y1 gap, 2-col, margin header tables, cross-page table ─


def test_pdf_y1_gap_stitching_margin_table_dedup_and_extended_page_nums():
    doc = pymupdf.open()
    try:
        for page_idx in range(1, 5):
            page = doc.new_page(width=595, height=842)
            # Draw bordered header table in top 12% margin with changing page number (must be filtered!).
            xs = [50, 260, 540]
            ys = [20, 48, 76]
            for y in ys:
                page.draw_line((xs[0], y), (xs[-1], y))
            for x in xs:
                page.draw_line((x, ys[0]), (x, ys[-1]))
            page.insert_text((60, 38), '中国南方航空客舱运行手册', fontname='china-s', fontsize=9)
            page.insert_text((270, 38), f'页码：3-{page_idx}', fontname='china-s', fontsize=9)
            page.insert_text((60, 66), '手册编号：CSN-CCOM', fontname='china-s', fontsize=9)
            page.insert_text((270, 66), f'有效版本：R{page_idx}', fontname='china-s', fontsize=9)

            # Odd/even alternating footer + extended page number formats in bottom 12% margin.
            alt_footer = '偶数页运行控制受控文本' if page_idx % 2 == 0 else '奇数页客舱安全受控文本'
            page.insert_text((60, 775), alt_footer, fontname='china-s', fontsize=9)
            page_num_formats = ['3-12', '3.2-4', 'P.12', 'Page 4 of 10']
            page.insert_text((460, 795), page_num_formats[page_idx - 1], fontname='china-s', fontsize=9)

            # Body: multi-line wrapped paragraph (small y1 gap -> MUST merge) + separate paragraph far below (large gap -> NO merge).
            page.insert_text((80, 140), f'3.2.{page_idx} 舱门风险控制要点', fontname='china-s', fontsize=11)
            page.insert_text((80, 170), '客舱乘务员在执行滑梯预位和解除预位操作时必须严格落', fontname='china-s', fontsize=11)
            page.insert_text((80, 188), '实双人交叉核对制度并大声复诵确认指令。', fontname='china-s', fontsize=11)
            # Large vertical gap (~90pt) after a non-terminal short title-like phrase must NOT stitch across the gap.
            page.insert_text((80, 290), f'补充核查条目第{page_idx}号记录如下', fontname='china-s', fontsize=11)
            page.insert_text((80, 380), '严禁在未确认机外安全前擅自转动舱门操作手柄。', fontname='china-s', fontsize=11)
        pdf_bytes = doc.tobytes()
    finally:
        doc.close()

    chunks = DocReader()('header_table.pdf', pdf_bytes)
    assert len(chunks) == 4
    combined = '\n'.join(c['quote'] for c in chunks)
    # Bordered header table and alternating footers and page numbers must ALL be absent (and never leak as prose).
    for noise in (
        '中国南方航空客舱运行手册', 'CSN-CCOM', '偶数页运行控制受控文本',
        '奇数页客舱安全受控文本', '3-12', '3.2-4', 'P.12', 'Page 4 of 10',
    ):
        assert noise not in combined
    # Wrapped lines stitched smoothly across y1 gap.
    assert '必须严格落实双人交叉核对制度并大声复诵确认指令。' in combined
    # Large 90pt vertical gap was NOT merged into one run-on line.
    assert '记录如下严禁' not in combined


def test_pdf_cross_page_continuation_table_inherits_header_and_two_column_order():
    doc = pymupdf.open()
    try:
        # Page 1: table at bottom of page with header row.
        p1 = doc.new_page(width=595, height=842)
        p1.insert_text((70, 520), '3.5 应急设备配备清单', fontname='china-s', fontsize=11)
        xs = [70, 170, 520]
        ys1 = [560, 595, 640, 685]
        for y in ys1:
            p1.draw_line((xs[0], y), (xs[-1], y))
        for x in xs:
            p1.draw_line((x, ys1[0]), (x, ys1[-1]))
        p1_rows = [
            ('设备名称', '航前检查要求'),
            ('1 海伦灭火瓶', '检查铅封完好且压力表指针位于绿色正常区域。'),
            ('2 防烟面罩', '检查真空包装完好且湿度指示点未变色。'),
        ]
        for r, (c1, c2) in enumerate(p1_rows):
            p1.insert_text((80, ys1[r] + 22), c1, fontname='china-s', fontsize=10)
            p1.insert_text((180, ys1[r] + 22), c2, fontname='china-s', fontsize=10)

        # Page 2: headerless continuation table at top of page (row 0 is a data row!).
        p2 = doc.new_page(width=595, height=842)
        ys2 = [110, 155, 200]
        for y in ys2:
            p2.draw_line((xs[0], y), (xs[-1], y))
        for x in xs:
            p2.draw_line((x, ys2[0]), (x, ys2[-1]))
        p2_rows = [
            ('3 便携式氧气瓶', '检查压力表不低于1500PSI且面罩连接管无破损。'),
            ('4 应急手电筒', '检查红色LED指示灯每10秒闪烁一次正常。'),
        ]
        for r, (c1, c2) in enumerate(p2_rows):
            p2.insert_text((80, ys2[r] + 22), c1, fontname='china-s', fontsize=10)
            p2.insert_text((180, ys2[r] + 22), c2, fontname='china-s', fontsize=10)

        # Page 3: two-column prose layout (left column should precede right column).
        p3 = doc.new_page(width=595, height=842)
        p3.insert_text((50, 140), '左栏第一段内容说明航前协作准备流程。', fontname='china-s', fontsize=10)
        p3.insert_text((50, 260), '左栏第二段内容说明客舱应急设备检查。', fontname='china-s', fontsize=10)
        p3.insert_text((50, 380), '左栏第三段内容说明旅客登机安全监控。', fontname='china-s', fontsize=10)
        p3.insert_text((330, 140), '右栏第一段内容说明起飞前滑梯预位核对。', fontname='china-s', fontsize=10)
        p3.insert_text((330, 260), '右栏第二段内容说明巡航阶段客舱巡视。', fontname='china-s', fontsize=10)
        p3.insert_text((330, 380), '右栏第三段内容说明落地后解除预位确认。', fontname='china-s', fontsize=10)

        pdf_bytes = doc.tobytes()
    finally:
        doc.close()

    chunks = DocReader()('cont_and_2col.pdf', pdf_bytes)
    p2_chunks = [c for c in chunks if c['locator']['page'] == 2]
    assert p2_chunks
    p2_text = '\n'.join(c['quote'] for c in p2_chunks)
    # Page 2 continuation table inherited Page 1's header row instead of making "3 便携式氧气瓶" the header!
    assert '| 设备名称 | 航前检查要求 |' in p2_text
    assert '| 3 便携式氧气瓶 | 检查压力表不低于1500PSI且面罩连接管无破损。 |' in p2_text
    assert '| 4 应急手电筒 | 检查红色LED指示灯每10秒闪烁一次正常。 |' in p2_text

    p3_chunks = [c for c in chunks if c['locator']['page'] == 3]
    p3_text = '\n'.join(c['quote'] for c in p3_chunks)
    assert p3_text.index('左栏第三段') < p3_text.index('右栏第一段')


# ── 4. Civil-Aviation Headings, Clauses, MD/TXT Continuity & Prose Overlap ───


def test_aviation_heading_regexes_no_section_wipe_all_clauses_and_txt_md_continuity():
    # DOCX: CCAR-121 3-digit clause numbers, no-space / punctuation headings, appendix, and bare single-number list.
    body = (
        '<w:p><w:r><w:t>第121章 运行规则总纲</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>121.391、客舱乘务员配备，含特殊机型要求</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>121.391.1危险源识别与评估要点</w:t></w:r></w:p>'
        # Unstyled bare single-number line must NOT wipe out section_stack!
        '<w:p><w:r><w:t>1 检查舱门滑梯压力表读数并核对有效日期。</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>121.391.2 乘务员应核对证件完整性。</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>121.391.3 乘务长应汇总确认检查结果。</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>附录A 应急设备速查</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>一、手提式灭火瓶检查要求</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>检查压力表指针位于绿区且安全销完好无损。</w:t></w:r></w:p>'
    )
    chunks = DocReader()('ccar121.docx', _make_docx(body))
    assert chunks[0]['locator']['section'] == '第121章 运行规则总纲 / 121.391 客舱乘务员配备，含特殊机型要求 / 121.391.1 危险源识别与评估要点'
    # All clause numbers preserved (121.391.2 NOT dropped by range collapse!).
    all_clauses = ','.join(c['locator'].get('clause', '') for c in chunks)
    assert '121.391.1' in all_clauses
    assert '121.391.2' in all_clauses
    assert '121.391.3' in all_clauses
    appendix_chunk = next(c for c in chunks if '手提式灭火瓶' in c['quote'])
    assert '附录A 应急设备速查' in appendix_chunk['locator']['section']
    assert '一、手提式灭火瓶检查要求' in appendix_chunk['locator']['section']

    # TXT recognizes aviation chapter/clause hierarchy while keeping exact 1-based line numbers.
    txt = (
        '第3章 风险管控\n'
        '3.2 舱门风险\n'
        '3.2.1 操作规范内容：开关舱门必须双人确认。\n'
        '3.2.2 异常处置内容：发现卡阻立即停止操作。\n'
    )
    txt_chunks = DocReader()('rules.txt', txt.encode('utf-8'))
    assert any(c['locator'].get('section') == '第3章 风险管控 / 3.2 舱门风险' for c in txt_chunks)
    txt_clauses = ','.join(c['locator'].get('clause', '') for c in txt_chunks)
    assert '3.2.1' in txt_clauses and '3.2.2' in txt_clauses
    assert txt_chunks[-1]['locator']['end_line'] == 4

    # MD preserves full heading stack AND extracts clause from headings/body.
    md = '# 第3章 风险管控\n## 3.2 舱门风险\n### 3.2.1 操作规范\n开关舱门须执行双人确认。\n'
    md_chunks = DocReader()('rules.md', md.encode('utf-8'))
    assert md_chunks[-1]['locator']['section'] == '第3章 风险管控 / 3.2 舱门风险 / 3.2.1 操作规范'
    assert md_chunks[-1]['locator']['clause'] == '3.2.1'

    # Non-list multi-paragraph prose split at 600 chars preserves 1-sentence tail overlap or parent anchor.
    paras = [f'第{i:02d}段说明航前客舱安全检查的具体核对细节，乘务员必须按规定逐项确认应急设备与安全带状态。' for i in range(1, 18)]
    prose_body = '<w:p><w:r><w:t>3.6 航前检查散文说明</w:t></w:r></w:p>' + ''.join(
        f'<w:p><w:r><w:t>{p}</w:t></w:r></w:p>' for p in paras
    )
    prose_chunks = DocReader(chunk_max_chars=360, chunk_overlap_chars=80)('prose.docx', _make_docx(prose_body))
    assert len(prose_chunks) >= 3
    for i in range(1, len(prose_chunks)):
        prev_last_line = prose_chunks[i - 1]['quote'].splitlines()[-1]
        cur_first_line = prose_chunks[i]['quote'].splitlines()[0]
        assert cur_first_line == prev_last_line or cur_first_line == '3.6 航前检查散文说明'


# ── 5. Contextual Retrieval, Anti-5x Subword, Exact TF, Coordination, Q2 ───


def test_contextual_text_and_clean_tokenization_without_5x_subword_or_garbage_2grams():
    assert contextual_text('正文内容', file_name='客舱乘务员手册.pdf', section='3.2 舱门风险', clause='3.2.1') == (
        '[文档: 客舱乘务员手册.pdf | 章节: 3.2 舱门风险 | 条款: 3.2.1]\n正文内容'
    )
    assert contextual_text('正文内容') == '正文内容'

    # Indexing: filename included, multi-level clause parent prefixes indexed, alnum split, NO cross-word garbage 2-grams!
    rec = _record(
        {
            'quote': '客舱乘务员应核对不超过100Wh的锂电池，遵循CCAR-121-R7执行。',
            'locator': {'format': 'pdf', 'page': 5, 'section': '3.2 危险品管理', 'clause': '3.2.1.4'},
        },
        'pdf',
        file_name='客舱机组操作手册.pdf',
    )
    assert rec['quote'].startswith('客舱乘务员')  # Pure quote untouched!
    indexed = set(rec['terms'].split())
    assert {'客舱乘务员', '锂电池', '100wh', '100', 'wh', 'ccar-121-r7', 'ccar121', 'ccar', '121', 'r7'} <= indexed
    assert {'3.2.1.4', '3.2.1', '3.2'} <= indexed
    # Filename/section tokens are separated into `hdr:` namespace (weight 0.3) instead of polluting body postings.
    assert 'hdr:客舱机组操作手册' in indexed
    assert '客舱机组操作手册' not in indexed
    # CJK bigrams live strictly under `bg:` prefix; bare cross-word garbage 2-grams stay absent!
    assert '员应' not in indexed
    assert '应核' not in indexed

    # Query tokenization: primary concept '客舱乘务员' gets weight 1.0; domain words like 规定/要求 are downweighted; hard stopwords stripped.
    words, weights, parents = query_terms_with_weights('客舱乘务员的具体规定和要求有哪些？')
    assert '客舱乘务员' in words
    assert weights['客舱乘务员'] == 1.0
    assert '客舱乘务员' not in parents
    for stop in ('具体', '哪些'):
        assert stop not in words
    for soft in ('规定', '要求'):
        assert soft in words and weights[soft] <= 0.30
    for sub in ('客舱', '乘务员'):
        if sub in words:
            assert weights[sub] == 0.40
            assert parents[sub] == '客舱乘务员'
    # Plain _terms(..., query=True) produces exact primary concepts without 5x subword spam.
    q_terms = list(_terms('客舱乘务员防烟面罩怎么使用？', query=True))
    assert '客舱乘务员' in q_terms and '防烟面罩' in q_terms
    assert '务员' not in q_terms and '烟面' not in q_terms


def test_bm25_exact_tf_anti_5x_stacking_coordination_proximity_and_title_boost():
    # 1. Exact TF: '安全' must NOT count occurrences of '安全带'.
    # 2. Coordination factor: covering 3 distinct concepts (1x each) outranks repeating 1 concept 8x.
    # 3. Anti-5x stacking: '客舱乘务员' scores ONCE (not 5x via subwords).
    rows = [
        {
            'document_id': 'doc-spam', 'version': 1, 'position': 0,
            'quote': ' '.join(['安全带'] * 10) + ' ' + ' '.join(['客舱乘务员'] * 8),
            'locator': {'format': 'txt', 'start_line': 1, 'end_line': 1},
            'body': {'file_name': '通用公告.txt', 'file_url': 'https://files.test/a'},
            'terms': ' 安全带 客舱乘务员 客舱 乘务员 安全 ',
        },
        {
            'document_id': 'doc-coord', 'version': 1, 'position': 0,
            'quote': '客舱乘务员在应急撤离前须检查防烟面罩并确保客舱安全。',
            'locator': {'format': 'txt', 'start_line': 1, 'end_line': 1, 'section': '应急撤离'},
            'body': {'file_name': '客舱乘务员手册.txt', 'file_url': 'https://files.test/b'},
            'terms': ' 客舱乘务员 客舱 乘务员 应急撤离 防烟面罩 安全 客舱乘务员手册 ',
        },
    ]
    q = '客舱乘务员 应急撤离 防烟面罩 安全'
    words, weights, parents = query_terms_with_weights(q)
    active_terms = [(w, 1 if w in ('应急撤离', '防烟面罩') else 2) for w in words if w in ('客舱乘务员', '客舱', '乘务员', '应急撤离', '防烟面罩', '安全')]
    ranked = _bm25_rank(
        rows, 20, 4000, active_terms,
        query_text=q, term_weights=weights, fallback_parents=parents,
    )
    assert ranked[0]['document_id'] == 'doc-coord'


def test_multi_subquery_split_recovers_benchmark_q2_conflict_priority(tmp_path):
    q2 = '舱门风险防控有哪些核心策略和关键操作？当机型手册或客舱乘务员手册要求出现冲突时应按什么优先级执行？'
    sub_qs = _split_sub_queries(q2)
    assert len(sub_qs) == 3  # [original, sub1, sub2]
    assert '舱门风险防控' in sub_qs[1]
    assert '冲突' in sub_qs[2] and '优先级' in sub_qs[2]

    # Single simple question does NOT split.
    assert _split_sub_queries('防烟面罩怎么使用？') == ['防烟面罩怎么使用？']

    # Conjunction split without multiple question marks also splits cleanly.
    conj_q = '客舱乘务员执勤需要携带哪些证照，另外当证件遗失时应如何向公司报告？'
    assert len(_split_sub_queries(conj_q)) == 3

    # Build a synthetic corpus mimicking 69's two manuals: 15 heavy "舱门风险防控" chunks + 1 "冲突优先级" chunk.
    store = IndexStore(f'sqlite:///{(tmp_path / "q2.db").as_posix()}', initialize=True)
    provider = _MemProvider()
    try:
        qa = Knowledge(store, provider=provider, parser=_line_parse, retrieval_top_k=10)
        door_lines = [
            f'3.2.{i} 舱门风险防控核心策略第{i}条：开关舱门风险防控须落实双人确认与滑梯预位关键操作检查。'
            for i in range(1, 16)
        ]
        conflict_line = '1.3.2 手册冲突适用优先级原则：当机型手册与客舱乘务员手册要求出现冲突时，应遵循从严原则按更高安全标准优先执行。'
        qa.submit('ccom', 'v1', provider.publish('\n'.join(door_lines + [conflict_line]), name='客舱机组操作手册.txt'))
        assert qa.once()
        scope = qa.snapshot()

        hits = qa.search(scope, q2)
        assert len(hits) == 10
        quotes = [h['quote'] for h in hits]
        assert any('舱门风险防控核心策略' in q for q in quotes)
        assert any('手册冲突适用优先级原则' in q and '从严原则' in q for q in quotes)
    finally:
        store.close()


# ── 6. L1 Cold-Start Warm-up, L2 Clause Force-Include, Batch CASE WHEN ─────


def test_l1_cold_start_warmup_l2_clause_force_include_and_batch_set_embeddings(tmp_path):
    store = IndexStore(f'sqlite:///{(tmp_path / "mysql_opt.db").as_posix()}', initialize=True)
    provider = _MemProvider()
    try:
        qa = Knowledge(store, provider=provider, parser=_line_parse)
        # 260 chunks -> tests >2 batches of 128 in set_embeddings() (128 + 128 + 4 = 3 UPDATE statements!).
        lines = [f'普通客舱安全检查事项第{i:03d}项。' for i in range(259)]
        lines.append('3.9.8 特殊条款编号精确命中测试内容。')
        qa.submit('big', 'v1', provider.publish('\n'.join(lines), name='big.txt'))
        assert qa.once()
        scope = [('big', 1)]

        # Simulate MySQL process restart (cold L1 cache).
        with store._cache_lock:
            store._lex_cache.clear()
            store._lex_cache_chunks = 0
        assert ('big', 1) not in store._lex_cache

        # Query #1 hits L2 postings and schedules async background L1 warm-up (non-blocking on request path).
        hits1 = store.lexical(scope, ['特殊条款', '3.9.8'], 5, query_text='3.9.8 特殊条款', clause_refs=('3.9.8',))
        assert hits1 and hits1[0]['position'] == 259
        assert store.wait_lexical_warmup(timeout=5.0) is True
        assert ('big', 1) in store._lex_cache
        # P0-4: L1 cache entries must NOT retain bulky _cjk_positions dictionaries.
        assert all('_cjk_positions' not in row for row in store._lex_cache[('big', 1)]['rows'])

        # Query #2 hits warm L1 with ZERO SQL queries against icc_ai_qa_chunk or icc_ai_qa_posting!
        warm_sql: list[str] = []

        def cap_warm(conn, cursor, statement, parameters, context, executemany):
            warm_sql.append(statement.lower())

        event.listen(store.engine, 'before_cursor_execute', cap_warm)
        try:
            hits2 = store.lexical(scope, ['特殊条款', '3.9.8'], 5, query_text='3.9.8 特殊条款', clause_refs=('3.9.8',))
        finally:
            event.remove(store.engine, 'before_cursor_execute', cap_warm)
        assert hits2 == hits1
        assert all('icc_ai_qa_chunk' not in s and 'icc_ai_qa_posting' not in s for s in warm_sql)

        # Batch CASE WHEN set_embeddings(): 260 rows must issue 3 chunk UPDATE statements (NOT 260!).
        vectors = [(i, [1.0, 0.0, float(i % 7), 0.5]) for i in range(260)]
        update_sqls: list[str] = []

        def cap_upd(conn, cursor, statement, parameters, context, executemany):
            low = statement.lower()
            if low.startswith('update icc_ai_qa_chunk'):
                update_sqls.append(statement)

        event.listen(store.engine, 'before_cursor_execute', cap_upd)
        try:
            assert store.set_embeddings('big', 1, None, 'emb-batch', vectors) is True
        finally:
            event.remove(store.engine, 'before_cursor_execute', cap_upd)

        assert len(update_sqls) == 3  # ceil(260 / 128) == 3!
        assert all('CASE' in sql.upper() for sql in update_sqls)

        # Verify all 260 float32 blobs persisted cleanly and vector_search singleflight loads DB once under concurrency.
        with store.engine.connect() as conn:
            blob_count = conn.execute(
                select(chunk_table.c.embedding_blob)
                .where(chunk_table.c.document_id == 'big', chunk_table.c.version == 1)
            ).scalars().all()
        assert len(blob_count) == 260
        assert all(isinstance(b, bytes) and len(b) == 16 for b in blob_count)

        # Singleflight vector_search concurrency check: 4 cold threads trigger only 1 icc_ai_qa_chunk SELECT!
        vec_chunk_selects: list[str] = []

        def cap_vec(conn, cursor, statement, parameters, context, executemany):
            low = statement.lower()
            if 'from icc_ai_qa_chunk' in low:
                vec_chunk_selects.append(low)

        barrier = Barrier(4, timeout=5)

        def run_vec(_):
            barrier.wait()
            return store.vector_search(scope, 'emb-batch', [1.0, 0.0, 0.0, 0.5], 5)

        event.listen(store.engine, 'before_cursor_execute', cap_vec)
        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                all_res = list(pool.map(run_vec, range(4)))
        finally:
            event.remove(store.engine, 'before_cursor_execute', cap_vec)
        assert all(len(r) == 5 for r in all_res)
        assert len(vec_chunk_selects) == 1
    finally:
        store.close()


def test_index_store_notifies_wakeup_on_submit_and_sync(tmp_path, monkeypatch):
    wakes: list[tuple[str, str]] = []
    monkeypatch.setattr(qa_index_store, 'notify_wakeup', lambda topic, payload='': wakes.append((topic, payload)) or True)
    store = IndexStore(f'sqlite:///{(tmp_path / "wake.db").as_posix()}', initialize=True)
    try:
        store.submit('d1', 1, {'file_name': 'a.txt', 'file_url': 'https://files.test/a.txt'})
        assert (TOPIC_QA_WORK, 'index') in wakes
        wakes.clear()
        res = store.sync_item({
            'document_id': 'd2', 'operation': 'create', 'version': 'v1',
            'file_name': 'b.txt', 'file_url': 'https://files.test/b.txt', 'category': '手册',
        })
        assert res['result'] == 'ok'
        assert (TOPIC_QA_WORK, 'index') in wakes
    finally:
        store.close()


# ── 7. Parallel Query Embed, embed_query, Context Deadline & Partial Batch ──


def test_parallel_embed_query_context_propagation_and_partial_batch_degradation(tmp_path, caplog):
    store = IndexStore(f'sqlite:///{(tmp_path / "emb.db").as_posix()}', initialize=True)
    provider = _MemProvider()
    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode('utf-8'))
        seen_payloads.append(body)
        return httpx.Response(200, json={
            'data': [{'index': i, 'embedding': [1.0, 0.0, 0.0, 0.0]} for i in range(len(body['input']))],
        })

    client = EmbeddingClient(
        'https://api.siliconflow.cn/v1',
        'Qwen/Qwen3-Embedding-4B',
        'sk-secret-never-log',
        dimensions=4,
        transport=httpx.MockTransport(handler),
    )
    try:
        qa = Knowledge(store, provider=provider, parser=_line_parse, embed=client, embedding_id='qwen3-4b-4d')
        qa.submit('doc', 'v1', provider.publish('锂电池失火处置\n舱门滑梯预位检查', name='安全手册.txt'))
        assert qa.once()
        # Index embedding received Contextual Retrieval text without Qwen3 query instruction.
        assert seen_payloads[0]['input'][0].startswith('[文档: 安全手册.txt]\n锂电池失火处置')
        assert not seen_payloads[0]['input'][0].startswith('Instruct: ')

        # Search invokes embed_query (which adds Qwen3 Instruct prefix!) and passes remaining_fn.
        seen_payloads.clear()
        with qa_turns._turn_deadline(15.0):
            hits = qa.search(qa.snapshot(), '锂电池失火怎么办')
        assert hits
        assert len(seen_payloads) == 1
        assert seen_payloads[0]['input'][0].startswith('Instruct: ')

        # _vectors() propagates turn deadline contextvar across worker threads AND degrades gracefully on 1 failed batch.
        observed_deadlines: list[float | None] = []
        call_num = [0]

        class _FlakyEmbed:
            def __call__(self, batch):
                observed_deadlines.append(qa_turns.remaining_seconds())
                call_num[0] += 1
                if call_num[0] == 2:
                    err = RuntimeError('simulated batch 2 failure with secret-token-xyz')
                    err.status_code = 502
                    raise err
                return [[1.0, 0.0] for _ in batch]

        qa_partial = Knowledge(store, provider=provider, parser=_line_parse, embed=_FlakyEmbed(), embedding_id='partial')
        texts = [f'chunk {i}' for i in range(70)]  # 3 batches: 32, 32, 6
        with caplog.at_level(logging.WARNING, logger=qa_knowledge.log.name):
            with qa_turns._turn_deadline(20.0):
                vecs = qa_partial._vectors(texts, allow_partial=True)
        assert len(vecs) == 70
        assert all(rem is not None and 0 < rem <= 20.0 for rem in observed_deadlines)
        # 2 succeeded batches preserved (non-None), 1 failed batch degraded to None.
        assert sum(v is not None for v in vecs) in (38, 64)
        assert any('qa_embed_batch_failed' in rec.message and 'status=502' in rec.message for rec in caplog.records)
        assert all('secret-token-xyz' not in rec.message for rec in caplog.records)
    finally:
        client.close()
        store.close()


# ── 8. SiliconFlow Reranker, Pool 36, Noise Floor & Fair RRF Tie-Breaking ───


def test_siliconflow_reranker_url_dedup_instruction_partial_return_and_noise_floor(tmp_path, caplog):
    seen_requests: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode('utf-8'))
        seen_requests.append((str(request.url), body))
        # Partial return: omit index 1 to test SiliconFlow partial-result tolerance (padded with 0.0).
        return httpx.Response(200, json={
            'results': [
                {'index': 2, 'relevance_score': 0.91},
                {'index': 0, 'relevance_score': 0.002},  # Below noise floor!
            ],
        })

    # Base URL already ends with '/rerank' -> must NOT double-append '/rerank/rerank'!
    rr = Reranker(
        'https://api.siliconflow.cn/v1/rerank',
        'Qwen/Qwen3-Reranker-4B',
        'sk-rerank-secret',
        timeout=5.0,
        instruction='Retrieve civil aviation cabin safety procedures.',
        transport=httpx.MockTransport(handler),
    )
    try:
        scores = rr('舱门预位', ['噪声片段', '未返回片段', '核心舱门预位规范'])
        assert scores == [0.002, 0.0, 0.91]
        assert len(seen_requests) == 1
        req_url, req_body = seen_requests[0]
        assert req_url == 'https://api.siliconflow.cn/v1/rerank'
        assert req_body['instruction'] == 'Retrieve civil aviation cabin safety procedures.'

        # Verify Knowledge._reranked filters out noise-floor hits (0.002 and 0.0) while keeping the 0.91 hit!
        store = IndexStore(f'sqlite:///{(tmp_path / "rr_noise.db").as_posix()}', initialize=True)
        provider = _MemProvider()
        try:
            qa = Knowledge(store, provider=provider, parser=_line_parse, rerank=rr)
            qa.submit('m', 'v1', provider.publish('舱门预位一\n舱门预位二\n舱门预位三', name='操作手册.txt'))
            assert qa.once()
            hits = qa.search(qa.snapshot(), '舱门预位')
            assert len(hits) == 1
            assert hits[0]['quote'] == '舱门预位三'
            # Reranker received Contextual Retrieval headers, while returned evidence keeps pure quote!
            assert seen_requests[-1][1]['documents'][0].startswith('[文档: 操作手册.txt]\n')
        finally:
            store.close()
    finally:
        rr.close()

    # Failure logging is sanitized (includes status & error type, zero secrets).
    bad_rr = Reranker(
        'https://api.siliconflow.cn/v1',
        'Qwen/Qwen3-Reranker-4B',
        'sk-super-secret-key',
        timeout=5.0,
        max_retries=0,
        transport=httpx.MockTransport(lambda req: httpx.Response(401, json={'error': 'invalid key'})),
    )
    try:
        with caplog.at_level(logging.WARNING, logger='preflight_ai.platform.qa_rerank'):
            with pytest.raises(RerankError):
                bad_rr('敏感问题', ['敏感文档'])
        assert any('qa_rerank_failed' in r.message and 'status=401' in r.message for r in caplog.records)
        assert all('sk-super-secret-key' not in r.message and '敏感' not in r.message for r in caplog.records)
    finally:
        bad_rr.close()


def test_weighted_rrf_does_not_break_ties_alphabetically_by_document_id():
    # 'z-manual' is rank 1 on route 0; 'a-manual' is rank 1 on route 1 (identical RRF score).
    # Route 0 (primary lexical) rank 1 must beat route 1 rank 1 regardless of 'a' < 'z'!
    route0 = [{'document_id': 'z-manual', 'version': 1, 'position': 0}]
    route1 = [{'document_id': 'a-manual', 'version': 1, 'position': 0}]
    fused = _fused([route0, route1], depth=2)
    assert fused == [('z-manual', 1, 0), ('a-manual', 1, 0)]


def test_index_store_shared_engine_by_role_and_external_engine_ownership():
    s1 = IndexStore('mysql://u:p@127.0.0.1:3306/preflight', role='qa_worker')
    s2 = IndexStore('mysql://u:p@127.0.0.1:3306/preflight', role='qa_worker')
    s3 = IndexStore('mysql://u:p@127.0.0.1:3306/preflight', role='api')
    try:
        assert s1.engine is s2.engine
        assert s1.engine is not s3.engine
        # External engine passed via `engine=` must NOT be disposed on close().
        disposed = []

        class _BorrowedEngine:
            dialect = s1.engine.dialect

            def dispose(self):
                disposed.append(True)

        borrowed = IndexStore('', engine=_BorrowedEngine())
        borrowed.close()
        assert disposed == []
    finally:
        s1.close()
        s2.close()
        s3.close()
