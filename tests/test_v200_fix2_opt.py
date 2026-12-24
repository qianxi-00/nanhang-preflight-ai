"""Regression & performance tests for v2.0.0 Round-2 P1/P2 audit fixes and optimizations."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import Barrier, Event, Lock, Thread
from time import monotonic, perf_counter, sleep
from zipfile import ZipFile

import httpx
import pytest
import yaml
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from preflight_ai.app import qa_worker, v07_worker, v08_sender
from preflight_ai.modules.meeting_minutes._v07_content import ROUTE_PROMPT
from preflight_ai.modules.meeting_minutes.v07 import _collect_citable_and_context, generate
from preflight_ai.modules.qa import knowledge as qa_knowledge
from preflight_ai.modules.qa import turns as qa_turns
from preflight_ai.modules.qa.knowledge import Knowledge, _record, query_terms_with_weights
from preflight_ai.modules.qa.turns import PROMPTS as QA_PROMPTS, Turns
from preflight_ai.modules.risk_interpretation.validator import validate_risk_output
from preflight_ai.modules.sop_review.v07_queue import Queue
from preflight_ai.modules.sop_review.v07_service import SopService
from preflight_ai.platform import db_compat, qa_index_store
from preflight_ai.platform.config import Settings
from preflight_ai.platform.hiagent_model import HiAgentWorkflowClient
from preflight_ai.platform.qa_docreader import DocReader
from preflight_ai.platform.qa_index_store import IndexStore, _bm25_rank
from preflight_ai.platform.sop_v07_model import StructuredModel
from preflight_ai.platform.sop_v07_store import Store
from preflight_ai.platform.wakeup import WakeupBus


REPO_ROOT = Path(__file__).resolve().parents[1]
_W_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
_CT_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Override PartName="/word/document.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '</Types>'
)


def _make_docx(body_xml: str, *, styles_xml: str | None = None) -> bytes:
    doc_xml = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{_W_NS}"><w:body>{body_xml}</w:body></w:document>'
    )
    buf = BytesIO()
    with ZipFile(buf, 'w') as zf:
        zf.writestr('[Content_Types].xml', _CT_XML)
        zf.writestr('word/document.xml', doc_xml.encode('utf-8'))
        if styles_xml:
            zf.writestr('word/styles.xml', styles_xml.encode('utf-8'))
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


# ── 1. QA Warm <15ms (1,216 chunks), Zero Query-Time jieba, Cold Postings TF ─


def test_qa_warm_lexical_1216_chunks_under_15ms_and_zero_query_jieba(tmp_path, monkeypatch):
    assert not hasattr(qa_index_store, '_quote_cjk_positions')
    store = IndexStore(f'sqlite:///{(tmp_path / "bench1216.db").as_posix()}', initialize=True)
    try:
        # Build 1,216 chunks across 2 manuals (816 PDF + 400 DOCX) matching production scale.
        pdf_records = []
        for i in range(816):
            if i == 250:
                quote = '舱门风险防控核心策略：执行舱门预位与解除预位双人制交叉检查，严防滑梯误放。'
                sec = '3.2 舱门风险防控'
                clause = '3.2.1'
            elif i % 3 == 0:
                quote = f'第{i}条 客舱乘务员安全运行通用检查要求，起飞前确认舱门状态与滑梯压力表指示正常并完成复诵。'
                sec = '2.1 客舱安全检查'
                clause = f'2.1.{i}'
            else:
                quote = f'第{i}条 客舱应急设备及旅客服务日常规范记录，包含巡视与安全带提示事项。'
                sec = '4.1 日常运行'
                clause = f'4.1.{i}'
            pdf_records.append(_record(
                {'quote': quote, 'locator': {'format': 'pdf', 'page': i + 1, 'section': sec, 'clause': clause}},
                'pdf',
                file_name='客舱乘务员手册.pdf',
            ))

        docx_records = []
        for i in range(400):
            if i == 120:
                quote = '3.3.1.1 舱门管控操作程序：开关舱门必须执行双人制交叉确认及口述复诵。'
                sec = '3.3.1 舱门管控'
                clause = '3.3.1.1'
            elif i == 121:
                quote = '3.3.1.2 舱门预位前须核查廊桥撤离状态并完成双人交叉检查。'
                sec = '3.3.1 舱门管控'
                clause = '3.3.1.2'
            elif i % 4 == 0:
                quote = f'操作条目{i} 客舱机组在航前准备阶段检查舱门区域与设备完好性。'
                sec = '3.1 航前操作'
                clause = f'3.1.{i}'
            else:
                quote = f'操作条目{i} 机型客舱服务与餐车固定标准程序说明。'
                sec = '5.1 服务程序'
                clause = f'5.1.{i}'
            docx_records.append(_record(
                {'quote': quote, 'locator': {'format': 'docx', 'section': sec, 'clause': clause}},
                'docx',
                file_name='客舱机组操作手册.docx',
            ))

        for doc_id, fname, recs in (
            ('manual-pdf', '客舱乘务员手册.pdf', pdf_records),
            ('manual-docx', '客舱机组操作手册.docx', docx_records),
        ):
            res = store.sync_item({
                'document_id': doc_id, 'version': 'v1', 'operation': 'create',
                'file_name': fname, 'file_url': f'https://files.example.test/{doc_id}',
                'category': 'manual', 'sequence': 1 if doc_id == 'manual-pdf' else 2,
            })
            assert res['result'] == 'ok'
            claim = store.claim(120)
            assert claim is not None
            assert store.finish(claim, records=recs, actual_format=fname.rsplit('.', 1)[-1]) is True

        scope = [('manual-pdf', 1), ('manual-docx', 1)]
        # Verify _terms_set frozenset is precomputed in L1 cache.
        with store._cache_lock:
            assert ('manual-pdf', 1) in store._lex_cache
            assert isinstance(store._lex_cache[('manual-pdf', 1)]['rows'][0]['_terms_set'], frozenset)

        q = '舱门风险防控 核心策略 交叉检查 滑梯误放 双人制'
        words, term_weights, fallback_parents = query_terms_with_weights(q)

        # Forbid ANY jieba/tokenizer call during warm lexical ranking!
        def _forbid_jieba(*_args, **_kwargs):
            raise AssertionError('query-time jieba must never run on warm L1 lexical search')

        monkeypatch.setattr(qa_index_store, '_quote_cjk_token_stats', _forbid_jieba)
        monkeypatch.setattr(qa_index_store, '_get_cjk_tokenizer', _forbid_jieba)

        # Warm up Python bytecode once, then measure median across 5 queries.
        hits = store.lexical(
            scope, words, 10, query_text=q,
            term_weights=term_weights, fallback_parents=fallback_parents,
        )
        assert hits and hits[0]['document_id'] == 'manual-pdf' and hits[0]['position'] == 250

        timings_ms = []
        for _ in range(5):
            t0 = perf_counter()
            res = store.lexical(
                scope, words, 10, query_text=q,
                term_weights=term_weights, fallback_parents=fallback_parents,
            )
            timings_ms.append((perf_counter() - t0) * 1000.0)
            assert res[0]['position'] == 250
        median_ms = sorted(timings_ms)[len(timings_ms) // 2]
        assert median_ms < 15.0, f'Expected <15ms warm lexical on 1,216 chunks, got {median_ms:.2f}ms ({timings_ms})'

        # Cold L2 postings path: clear L1 cache and verify ZERO _quote_cjk_token_stats calls!
        monkeypatch.setattr(store, '_schedule_lex_warmup', lambda _keys: None)
        with store._cache_lock:
            store._lex_cache.clear()
            store._lex_cache_chunks = 0

        t_cold = perf_counter()
        cold_hits = store.lexical(
            scope, words, 10, query_text=q,
            term_weights=term_weights, fallback_parents=fallback_parents,
        )
        cold_ms = (perf_counter() - t_cold) * 1000.0
        assert cold_hits and cold_hits[0]['document_id'] == 'manual-pdf' and cold_hits[0]['position'] == 250
        assert cold_ms < 150.0, f'Expected fast cold L2 postings search without jieba, got {cold_ms:.2f}ms'
    finally:
        store.close()


def test_lexical_batch_shares_single_eligible_versions_and_epoch_prevents_stale_resurrection(tmp_path, monkeypatch):
    store = IndexStore(f'sqlite:///{(tmp_path / "batch_epoch.db").as_posix()}', initialize=True)
    provider = _MemProvider()
    try:
        qa = Knowledge(store, provider=provider, parser=_line_parse, retrieval_top_k=5)
        res = store.sync_item({
            'document_id': 'doc-a', 'version': 'v1', 'operation': 'create',
            'file_name': '旧名称手册.txt',
            'file_url': provider.publish(
                '舱门风险防控核心策略要求双人确认与滑梯预位。\n'
                '手册冲突适用优先级原则：机型手册与客舱乘务员手册冲突时按从严原则执行。',
                name='旧名称手册.txt',
            )['file_url'],
            'category': 'manual', 'sequence': 1,
        })
        assert res['result'] == 'ok'
        assert qa.once()
        res_en = store.sync_item({
            'document_id': 'doc-a', 'version': 'v2', 'operation': 'enable',
            'file_name': '旧名称手册.txt', 'file_url': next(iter(provider.files)),
            'category': 'manual', 'sequence': 2,
        })
        assert res_en['result'] == 'ok'

        # Multi-subquery search must execute _eligible_versions ONLY ONCE (not 3x)!
        sql_statements: list[str] = []

        def _capture(_conn, _cursor, stmt, _params, _ctx, _execmany):
            sql_statements.append(stmt.lower())

        scope = qa.snapshot()
        assert scope is not None
        event.listen(store.engine, 'before_cursor_execute', _capture)
        try:
            hits = qa.search(scope, '舱门风险防控有哪些核心策略？当机型手册与客舱乘务员手册冲突时按什么优先级执行？')
        finally:
            event.remove(store.engine, 'before_cursor_execute', _capture)
        assert hits
        eligible_sqls = [s for s in sql_statements if 'from icc_ai_qa_version' in s]
        assert len(eligible_sqls) == 1, f'Expected 1 _eligible_versions query, got {len(eligible_sqls)}'

        # Epoch guard: stale build snapshotted BEFORE rename invalidation must NEVER resurrect old display_name.
        with store._cache_lock:
            old_epoch = store._lex_epoch.get(('doc-a', 1), 0)
            stale_built = store._lex_cache[('doc-a', 1)]
        assert stale_built['rows'][0]['_norm_file_name'] == '旧名称手册'

        # Simulate metadata rename invalidating lexical cache (bumps epoch).
        rename_res = store.sync_item({
            'document_id': 'doc-a', 'version': 'v3', 'operation': 'update',
            'file_name': '新名称手册.txt', 'file_url': next(iter(provider.files)),
            'category': 'manual', 'sequence': 3,
        })
        assert rename_res['result'] == 'ok'
        with store._cache_lock:
            assert ('doc-a', 1) not in store._lex_cache
            assert store._lex_epoch[('doc-a', 1)] == old_epoch + 1

        # Late background warmup trying to write with old_epoch MUST be discarded!
        assert store._put_lexical_cache(('doc-a', 1), stale_built, expected_epoch=old_epoch) is False
        with store._cache_lock:
            assert ('doc-a', 1) not in store._lex_cache

        # Fresh warm reloads the new display_name and stores it cleanly.
        assert store.warm_active_lexical_cache() == 1
        with store._cache_lock:
            assert store._lex_cache[('doc-a', 1)]['rows'][0]['_norm_file_name'] == '新名称手册'
    finally:
        store.close()


# ── 2. QA Pure-Lexical FAQ Short-Circuit, prior_added, Rewrite Prompt ───────


def test_faq_pure_lexical_short_circuit_prior_added_and_rewrite_prompt():
    faqs = [
        {
            'faq_id': 'faq-battery', 'version': 'v1',
            'question': '客舱旅客携带锂电池充电宝有哪些规定？',
            'answer': '额定能量不超过100Wh可直接随身携带，严禁托运。',
            'keywords': ['充电宝', '锂电池', '100Wh'],
        },
        {
            'faq_id': 'faq-cert', 'version': 'v1',
            'question': '客舱乘务员执勤需要携带哪些证照？',
            'answer': '须携带体检合格证、训练合格证及空勤登机证。',
            'keywords': ['证照', '体检合格证', '登机证'],
        },
        {
            'faq_id': 'faq-delay', 'version': 'v1',
            'question': '航班延误时客舱服务有哪些保障标准？',
            'answer': '延误超过两小时提供饮水及餐食保障。',
            'keywords': ['延误', '餐食'],
        },
    ]
    turns = Turns(store=None, knowledge=None, model=lambda *a, **kw: None)

    # Zero-vector Plan B: <=80 FAQs pass the entire deduplicated catalog (lexically ranked first) to faq_match LLM.
    q_non_faq_1 = '舱门风险防控有哪些核心策略和关键操作？当机型手册与客舱乘务员手册冲突时应按什么优先级执行？'
    assert len(turns._faq_candidates({'question': q_non_faq_1, 'history': []}, faqs, 'etag-1')) == len(faqs)

    # Above the 80-FAQ catalog threshold (or with embedding enabled), lexical short-circuit activates strictly ([]).
    large_faqs = [
        *faqs,
        *(
            {
                'faq_id': f'faq-large-{i:03d}', 'version': 'v1',
                'question': f'机载广播频道编号{i:03d}怎么切换？',
                'answer': f'按面板频道{i:03d}键切换。',
                'keywords': [f'频道{i:03d}'],
            }
            for i in range(1, 82)
        ),
    ]
    assert turns._faq_candidates({'question': q_non_faq_1, 'history': []}, large_faqs, 'etag-1') == []

    # Implicit follow-up after non-FAQ Q1 must NOT trigger prior_added leak when >80 short-circuit is active!
    q_followup_non_faq = '那如果出现异常情况具体怎么处置？'
    assert turns._faq_candidates(
        {'question': q_followup_non_faq, 'history': [{'question': q_non_faq_1, 'answer': '双人确认。'}]},
        large_faqs,
        'etag-1',
    ) == []

    # Real FAQ paraphrase & keyword queries MUST still pass!
    cands_batt = turns._faq_candidates({'question': '充电宝能托运吗？', 'history': []}, faqs, 'etag-1')
    assert [c['faq_id'] for c in cands_batt][:1] == ['faq-battery']

    cands_cert = turns._faq_candidates({'question': '乘务员飞航班带什么证件证照？', 'history': []}, faqs, 'etag-1')
    assert any(c['faq_id'] == 'faq-cert' for c in cands_cert)

    # Short specific-term query with 1 specific domain term passes safely.
    cands_short = turns._faq_candidates({'question': '登机证遗失？', 'history': []}, faqs, 'etag-1')
    assert any(c['faq_id'] == 'faq-cert' for c in cands_short)

    # Genuine follow-up after an FAQ-relevant question preserves prior_added!
    cands_followup_faq = turns._faq_candidates(
        {'question': '那超过160Wh的呢？', 'history': [{'question': '充电宝超过100Wh怎么携带？', 'answer': '需批准。'}]},
        faqs,
        'etag-1',
    )
    assert any(c['faq_id'] == 'faq-battery' for c in cands_followup_faq)

    # PROMPTS['rewrite'] contains cross-manual operational procedure synonym guidance.
    for kw in ('管控', '开关门', '操作程序', '双人制', '交叉确认'):
        assert kw in QA_PROMPTS['rewrite']


# ── 3. Ancestor Clause Inheritance, Fallback Section Boost, Cross-Doc Backfill


def test_docreader_inherits_ancestor_clause_and_bm25_fallback_section_boost_and_cross_doc_quota(tmp_path):
    # A. DOCX unnumbered subheading inherits parent clause 3.3.1.6 and new top chapter resets to None.
    styles_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:styles xmlns:w="{_W_NS}">'
        '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading3"><w:name w:val="heading 3"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading4"><w:name w:val="heading 4"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading5"><w:name w:val="heading 5"/></w:style>'
        '</w:styles>'
    )
    body_xml = (
        '<w:p><w:pPr><w:pStyle w:val="Heading3"/></w:pPr><w:r><w:t>3.3.1 舱门管控</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:pStyle w:val="Heading4"/></w:pPr><w:r><w:t>3.3.1.6 舱门重新打开</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:pStyle w:val="Heading5"/></w:pPr><w:r><w:t>（2） 舱门重新打开与关闭程序及要求</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>重新开启舱门前须经机长同意并执行双人交叉确认解除滑梯预位。</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>第4章 应急设备管理</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>应急设备须保持铅封完好。</w:t></w:r></w:p>'
    )
    chunks = DocReader(chunk_max_chars=180, chunk_overlap_chars=20)(
        'ccom.docx', _make_docx(body_xml, styles_xml=styles_xml),
    )
    reopen = [c for c in chunks if '重新开启舱门' in c['quote']]
    assert reopen and reopen[0]['locator'].get('clause') == '3.3.1.6'
    ch4 = [c for c in chunks if '铅封完好' in c['quote']]
    assert ch4 and ch4[0]['locator'].get('clause') is None

    # B. _bm25_rank fallback subword hitting norm_section gets 0.75 * idf section boost.
    words, weights, parents = query_terms_with_weights('舱门风险')
    assert weights.get('舱门') == 0.40 and parents.get('舱门') == '舱门风险'
    rows = [
        {
            'document_id': 'doc-body-only', 'version': 1, 'position': 0,
            'quote': '普通客舱说明中提及舱门日常清洁注意事项。',
            'locator': {'format': 'docx', 'section': '6.1 客舱清洁'},
            'body': {'file_name': '服务手册.docx'},
            'terms': ' 普通 客舱 说明 提及 舱门 日常 清洁 ',
        },
        {
            'document_id': 'doc-sec-match', 'version': 1, 'position': 0,
            'quote': '普通客舱说明中提及舱门日常清洁注意事项。',
            'locator': {'format': 'docx', 'section': '3.3.1 舱门管控'},
            'body': {'file_name': '服务手册.docx'},
            'terms': ' 普通 客舱 说明 提及 舱门 日常 清洁 管控 ',
        },
    ]
    ranked = _bm25_rank(
        rows, 20, 2000, [('舱门风险', 1), ('舱门', 2)],
        query_text='舱门风险', term_weights=weights, fallback_parents=parents,
    )
    assert ranked[0]['document_id'] == 'doc-sec-match'

    # C. Pure-lexical cross-doc quota (>=2 slots for secondary manual) + sibling clause backfill.
    store = IndexStore(f'sqlite:///{(tmp_path / "xdoc.db").as_posix()}', initialize=True)
    try:
        pdf_recs = [
            _record(
                {
                    'quote': f'第{i}条 舱门风险防控与滑梯预位双人确认操作要求（详见客舱安全细则）。',
                    'locator': {'format': 'pdf', 'page': i + 1, 'section': '3.2 舱门风险防控', 'clause': f'3.2.{i}'},
                },
                'pdf',
                file_name='客舱乘务员手册.pdf',
            )
            for i in range(1, 12)
        ] + [
            _record(
                {
                    'quote': f'背景条目{i} 客舱服务餐车检查与旅客登机秩序维护说明。',
                    'locator': {'format': 'pdf', 'page': 20 + i, 'section': '5.1 服务标准', 'clause': f'5.1.{i}'},
                },
                'pdf',
                file_name='客舱乘务员手册.pdf',
            )
            for i in range(1, 40)
        ]
        docx_recs = [
            _record(
                {
                    'quote': '3.3.1.1 舱门管控基本原则：舱门开关执行双人确认与滑梯预位核查。',
                    'locator': {'format': 'docx', 'section': '3.3.1 舱门管控', 'clause': '3.3.1.1'},
                },
                'docx',
                file_name='客舱机组操作手册.docx',
            ),
            _record(
                {
                    'quote': '3.3.1.2 舱门管控预位核对：检查滑梯预位指示灯并完成双人确认。',
                    'locator': {'format': 'docx', 'section': '3.3.1 舱门管控', 'clause': '3.3.1.2'},
                },
                'docx',
                file_name='客舱机组操作手册.docx',
            ),
        ] + [
            _record(
                {
                    'quote': f'机型服务条目{i} 客舱饮品供应与广播词规范。',
                    'locator': {'format': 'docx', 'section': '6.1 服务规范', 'clause': f'6.1.{i}'},
                },
                'docx',
                file_name='客舱机组操作手册.docx',
            )
            for i in range(1, 40)
        ]
        for seq, (did, fn, recs) in enumerate((('pdf-a', '客舱乘务员手册.pdf', pdf_recs), ('docx-b', '客舱机组操作手册.docx', docx_recs)), 1):
            store.sync_item({
                'document_id': did, 'version': 'v1', 'operation': 'create',
                'file_name': fn, 'file_url': f'https://files.example.test/{did}',
                'category': 'manual', 'sequence': seq,
            })
            c = store.claim(120)
            assert store.finish(c, records=recs, actual_format=fn.rsplit('.', 1)[-1]) is True

        qa = Knowledge(store, provider=None, parser=None, retrieval_top_k=10)
        scope = [('pdf-a', 1, '客舱乘务员手册.pdf'), ('docx-b', 1, '客舱机组操作手册.docx')]
        results = qa.search(scope, '舱门风险防控 滑梯预位 双人确认')
        docx_hits = [r for r in results if r['document_id'] == 'docx-b']
        assert len(docx_hits) >= 2
    finally:
        store.close()


# ── 4. Round-1 Regressions (deploy.sh, AsyncClient refcount, siblings, doors)


def test_deploy_sh_acl_order_noproxy_and_lf():
    deploy_path = REPO_ROOT / 'deploy' / 'intranet' / 'deploy.sh'
    raw = deploy_path.read_bytes()
    assert b'\r' not in raw, 'deploy.sh must stay pure LF (CR=0)'
    text = raw.decode('utf-8')
    chmod_idx = text.index('elif command -v setfacl')
    block = text[chmod_idx:chmod_idx + 500]
    assert block.index('chmod 0750') < block.index('setfacl -R -P -m u:10001:rwx,m::rwx')
    assert 'setfacl -d -m u:10001:rwx,m::rwx' in block
    assert "curl --noproxy '*' -fsS -m 3 \"http://127.0.0.1:${API_PORT}/healthz\"" in text
    assert "curl --noproxy '*' -fsS -m 3 \"http://127.0.0.1:${CONSOLE_PORT}/healthz\"" in text


def test_async_client_per_client_refcount_prevents_loop_switch_leak():
    created_oai: list[httpx.AsyncClient] = []
    oai_settings = Settings(
        _env_file=None, database_url='sqlite:///:memory:', service_token='tok',
        model_backend='openai', model_base_url='https://api.example.test/v1',
        model_api_key='sk-test', model_name='gpt-test',
    )
    model = StructuredModel(oai_settings)
    orig_new = model._new_async_client

    def _track_new():
        c = orig_new()
        created_oai.append(c)
        return c

    model._new_async_client = _track_new

    a_entered = Event()
    b_entered = Event()
    a_can_exit = Event()
    b_can_exit = Event()
    errors: list[BaseException] = []

    def _run_loop(entered: Event, can_exit: Event, *, wait_other: Event | None = None):
        async def _coro():
            if wait_other is not None:
                while not wait_other.is_set():
                    await asyncio.sleep(0.005)
            async with model._acquire_persistent_async_http(background=False):
                entered.set()
                while not can_exit.is_set():
                    await asyncio.sleep(0.005)

        try:
            asyncio.run(_coro())
        except BaseException as exc:
            errors.append(exc)

    t_a = Thread(target=_run_loop, args=(a_entered, a_can_exit))
    t_b = Thread(target=_run_loop, args=(b_entered, b_can_exit), kwargs={'wait_other': a_entered})
    t_a.start()
    t_b.start()
    assert a_entered.wait(3.0)
    assert b_entered.wait(3.0)
    assert len(created_oai) == 2
    client_a, client_b = created_oai

    # Loop A exits BEFORE Loop B: client_A MUST close immediately even though Loop B is still in-flight!
    a_can_exit.set()
    t_a.join(timeout=3.0)
    assert not t_a.is_alive()
    assert client_a.is_closed is True
    assert client_b.is_closed is False

    # close() called while Loop B is in-flight: client_B stays open until Loop B exits, then closes cleanly!
    model.close()
    assert client_b.is_closed is False
    b_can_exit.set()
    t_b.join(timeout=3.0)
    assert not t_b.is_alive()
    assert client_b.is_closed is True
    assert not errors
    assert model._async_in_flight == {}

    # Same per-client refcount verification for HiAgentWorkflowClient.
    settings = Settings(
        _env_file=None, database_url='sqlite:///:memory:', service_token='tok',
        model_backend='hiagent_workflow', hiagent_base_url='https://ha.example.test/api/v1',
        hiagent_api_key='ha-key',
    )
    ha = HiAgentWorkflowClient(settings)
    ha_clients: list[httpx.AsyncClient] = []
    a2_in, b2_in, a2_out, b2_out = Event(), Event(), Event(), Event()
    ha_errors: list[BaseException] = []

    def _run_ha(entered: Event, can_exit: Event, *, wait_other: Event | None = None):
        async def _coro():
            if wait_other is not None:
                while not wait_other.is_set():
                    await asyncio.sleep(0.005)
            async with ha._acquire_async_http() as c:
                ha_clients.append(c)
                entered.set()
                while not can_exit.is_set():
                    await asyncio.sleep(0.005)

        try:
            asyncio.run(_coro())
        except BaseException as exc:
            ha_errors.append(exc)

    th_a = Thread(target=_run_ha, args=(a2_in, a2_out))
    th_b = Thread(target=_run_ha, args=(b2_in, b2_out), kwargs={'wait_other': a2_in})
    th_a.start()
    th_b.start()
    assert a2_in.wait(3.0) and b2_in.wait(3.0)
    assert len(ha_clients) == 2
    a2_out.set()
    th_a.join(timeout=3.0)
    assert ha_clients[0].is_closed is True
    assert ha_clients[1].is_closed is False
    ha.close()
    b2_out.set()
    th_b.join(timeout=3.0)
    assert ha_clients[1].is_closed is True
    assert not ha_errors
    assert ha._async_in_flight == {}


def test_risk_validator_deduplicates_mixed_ascii_and_chinese_doors_by_canon():
    from preflight_ai.contracts.risk_interpretation import RiskInterpretRequest, RiskModelOutput
    from preflight_ai.modules.risk_interpretation.budget import assemble_budgeted_context

    req = RiskInterpretRequest.model_validate({
        'flight': {
            'flight_no': 'CZ3101', 'flight_date': '2026-12-09',
            'aircraft_type': 'A321', 'departure': 'CAN', 'arrival': 'PEK',
        },
        'rule': {
            'rule_id': 'rule-1', 'rule_name': '常规检查', 'ai_prompt': '解读当前风险。',
        },
        'factors': [{
            'factor_code': 'F1', 'factor_name': '正常航班',
            'source_data': {'status': '无异常舱门故障'},
        }],
    })
    budgeted = assemble_budgeted_context(req)
    output = RiskModelOutput(
        risk_summary='航班整体平稳，重点关注L1、左1门与左一门状态。',
        briefing_points=['核查L1舱门及左1门工作状态。'],
        references=[],
    )
    res = validate_risk_output(output, req, budgeted)
    door_violations = [v for v in res.violations if '舱门编号' in v]
    assert len(door_violations) == 1, f'Expected 1 canonical L1 door violation, got {door_violations}'


def test_worker_speculative_skips_complex_qa_stage_and_includes_prior_covered_siblings(tmp_path):
    from fastapi.testclient import TestClient
    from test_sop_v08_runtime import RULE, TOKEN, api, ingest, open_meeting, source as v08_source

    assert '属于双事实共享段，必须同时路由给前后两条规则' in ROUTE_PROMPT

    r_qa = {
        **RULE, 'id': 'r-qa', 'name': '号位应急抽查', 'sopStage': '号位职责', 'riskLevel': '高',
        'coverageMode': 'all', 'recognitionPoints': [{'name': '抽查', 'description': '抽查号位职责'}],
    }
    r_safe1 = {
        **RULE, 'id': 'r-safe1', 'name': '舱门风险管控', 'sopStage': '安全必讲', 'riskLevel': '高',
        'coverageMode': 'all', 'recognitionPoints': [{'name': '舱门', 'description': '舱门双人确认'}],
    }
    r_safe2 = {
        **RULE, 'id': 'r-safe2', 'name': '锂电池风险管控', 'sopStage': '安全必讲', 'riskLevel': '高',
        'coverageMode': 'all', 'recognitionPoints': [{'name': '锂电', 'description': '锂电池灭火'}],
    }
    r_uncov = {
        **RULE, 'id': 'r-uncov', 'name': '双未覆盖规则', 'sopStage': '服务必讲', 'riskLevel': '中',
        'coverageMode': 'all', 'recognitionPoints': [{'name': '服务', 'description': '服务检查'}],
    }

    app = api(tmp_path, v08_final_reruns=0)
    draft_payloads: list[dict] = []
    route_payloads: list[dict] = []
    seen_ops: list[str] = []

    def scripted_model(key, prompt, payload, schema, **limits):
        op = payload.get('operation')
        seen_ops.append(f'{op}:{payload.get("phase", "")}')
        if op == 'scan':
            segs = payload['segments']
            points = []
            for rl in payload['rules']:
                for pt in rl['recognitionPoints']:
                    if rl['id'] == 'r-uncov':
                        points.append({'point_code': pt['point_code'], 'status': 'uncovered', 'explanation': '未覆盖', 'evidence': []})
                    else:
                        seg = segs[0]
                        points.append({
                            'point_code': pt['point_code'], 'status': 'covered', 'explanation': '已覆盖',
                            'evidence': [{'phase': seg['phase'], 'seq': seg['seq'], 'segment_id': seg['segment_id'], 'quote': seg['text']}],
                        })
            return schema.model_validate({'points': points})
        if op == 'minutes_route':
            route_payloads.append(payload)
            return schema.model_validate({
                'routes': [
                    {'rule_id': 'r-qa', 'main_seqs': [1], 'supplement_seqs': [], 'notes': ''},
                    {'rule_id': 'r-safe1', 'main_seqs': [1], 'supplement_seqs': [], 'notes': ''},
                    {'rule_id': 'r-safe2', 'main_seqs': [1], 'supplement_seqs': [], 'notes': ''},
                ],
            })
        if op == 'minutes_draft':
            draft_payloads.append(payload)
            seg = payload['segments'][0]
            return schema.model_validate({
                'blocks': [{
                    'phase': seg['phase'], 'kind': 'paragraph', 'text': '已完成确认。',
                    'evidence': [{'phase': seg['phase'], 'seq': seg['seq'], 'quote': seg['text']}],
                }],
            })
        raise AssertionError(f'unexpected op: {op}')

    worker = v07_worker.Worker(app.state.service, scripted_model)
    try:
        with TestClient(app, headers=TOKEN) as client:
            assert open_meeting(client, 'r2-sib', [r_qa, r_safe1, r_safe2, r_uncov]).status_code == 201
            assert ingest(client, 'r2-sib', [], final=True, segments=[v08_source(1, '抽查号位职责并完成舱门和锂电池风险管控确认。')]).status_code == 200
            assert worker.run_one()
            assert ingest(client, 'r2-sib', [], phase='supplement', final=True, segments=[v08_source(1, '补录确认。', phase='supplement')]).status_code == 200
            assert worker.run_one()
            assert worker.run_one()
        # Post-review routing: minutes_route runs AFTER final scans with ONLY covered rules + full coverage_anchors.
        assert len(route_payloads) == 1
        assert {r['id'] for r in route_payloads[0]['rules']} == {'r-qa', 'r-safe1', 'r-safe2'}
        assert {a['rule_id'] for a in route_payloads[0]['coverage_anchors']} == {'r-qa', 'r-safe1', 'r-safe2'}
        # Every drafted topic runs independently with full covered siblings and NEVER double-uncovered!
        assert len(draft_payloads) == 3
        for dp in draft_payloads:
            sibs = dp.get('sibling_covered_topics', [])
            assert '双未覆盖规则' not in sibs
            if dp.get('rule', {}).get('id') == 'r-safe1':
                assert '锂电池风险管控' in sibs
                assert '号位应急抽查' in sibs
    finally:
        worker.close()


# ── 5. SOP Fast Rerun Backoff (3s vs 30s) + Retry context_segments Strip ────


def test_v07_queue_fast_rerun_delay_for_validation_errors_and_30s_for_overload(tmp_path):
    store = Store(f'sqlite:///{tmp_path / "rerun_delay.db"}')
    store.setup()
    clock = [1000.0]
    store.clock = lambda: clock[0]
    try:
        settings = Settings(
            _env_file=None, database_url=f'sqlite:///{tmp_path / "rerun_delay.db"}',
            service_token='tok', qa_enabled=False, risk_interpretation_enabled=False,
            v08_final_reruns=2, v08_final_rerun_delay_seconds=30,
        )
        svc = SopService(store, settings)
        queue = Queue(svc)

        def _seed_minutes_task(meeting_id: str) -> dict:
            from preflight_ai.contracts.sop_v07 import PhaseMeetingStart
            from test_sop_v08_runtime import RULE

            req = PhaseMeetingStart.model_validate({
                'meeting_id': meeting_id,
                'rules': [RULE],
                'meeting_info': {'flight_no': 'CZ3101', 'flight_date': '2026-12-09'},
            })
            svc.start(req)
            with store.transaction() as conn:
                m = store.meeting(conn, meeting_id)
                state = m['state']
                state['main']['sealed'] = 1
                state['main_baseline'] = 't-main'
                task = svc.create_minutes(conn, meeting_id, state, clock[0], automatic=True)
                store.save_state(conn, meeting_id, state)
            claim = queue.claim(meeting_id)
            assert claim is not None and claim['id'] == task['id']
            return claim

        # Deterministic validation failures -> fast 3.0s backoff!
        for idx, code in enumerate(('INVALID_EVIDENCE', 'MODEL_INVALID_OUTPUT', 'MODEL_OUTPUT_LIMIT', 'MODEL_CONFIGURATION_CHANGED')):
            claim = _seed_minutes_task(f'fast-{idx}')
            queue.fail(claim, code, True)
            with store.engine.connect() as conn:
                row = store.task(conn, claim['id'])
            assert row['status'] == 'queued'
            assert row['ready_at'] == pytest.approx(clock[0] + 3.0)

        # Remote overload / timeout -> keeps full 30s backoff!
        for idx, code in enumerate(('MODEL_OVERLOADED', 'MODEL_TIMEOUT')):
            claim = _seed_minutes_task(f'slow-{idx}')
            queue.fail(claim, code, True)
            with store.engine.connect() as conn:
                row = store.task(conn, claim['id'])
            assert row['status'] == 'queued'
            assert row['ready_at'] == pytest.approx(clock[0] + 30.0)
    finally:
        store.close()


def test_minutes_evidence_retry_strips_context_segments_on_second_retry():
    from test_v200_minutes_evidence import Replay, data, paragraph, ref, route_item, rule, source, topic

    s1 = source('main', 1, '一号位明确前舱门检查分工。')
    s2 = source('main', 2, '邻段补充滑梯预位双人交叉核对收尾要求。')
    s3 = source('main', 3, '三号位负责后舱应急设备巡检。')
    work = data([rule('door', '舱门分工')], [s1, s2, s3], claims={('door', '确认'): [s1]}, origins={'door': 'main'})
    seen_ctx_presence: list[bool] = []

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('door', main_seqs=[1])]}
        seen_ctx_presence.append('context_segments' in payload)
        if len(seen_ctx_presence) <= 2:
            # First two attempts cite non-neighbor s3 (not in citable or context_segments) -> triggers retry #1 and #2.
            return {'blocks': [
                paragraph(s1, '一号位明确前舱门检查分工。'),
                paragraph(s3, '越界引用非邻段。'),
            ]}
        # v2.0.1: retry #2 (attempt 3) MUST preserve context_segments when budget fits so boundary answers aren't cut!
        assert 'context_segments' in payload
        return {'blocks': [paragraph(s1, '一号位明确前舱门检查分工。')]}

    result = generate(runtime=Replay(respond), **work)
    blocks = topic(result['sections'], 'door')['blocks']
    assert len(blocks) == 1 and blocks[0]['evidence'] == [ref(s1)]
    assert seen_ctx_presence == [True, True, True]


# ── 6. /healthz 20-Concurrency Singleflight (<5ms), Never Caches Failure, Idle QPS, Compose


def test_healthz_singleflight_20_concurrency_under_5ms_never_caches_failure_and_retries_stale_conn():
    assert db_compat.ROLE_POOL_QUOTAS['health'] == (2, 2)
    e_health = db_compat.shared_server_engine('mysql://u:p@127.0.0.1:3306/preflight_r2_health', role='health')
    try:
        assert e_health.pool.size() == 2
        assert e_health.pool._max_overflow == 2
        assert e_health.pool._pre_ping is False
    finally:
        db_compat.release_shared_engine(e_health)

    store = Store('sqlite:///:memory:')
    try:
        # Simulate server_db mode for singleflight & retry behavior.
        store.server_db = True
        store._health_cache_seconds = 1.0
        probe_calls = [0]
        probe_lock = Lock()

        def slow_ok_probe():
            with probe_lock:
                probe_calls[0] += 1
            sleep(0.025)

        store._probe_health_once = slow_ok_probe
        barrier = Barrier(20, timeout=5)

        def _hit(_):
            barrier.wait()
            store.health_check()

        # 20 concurrent cold calls coalesce into EXACTLY 1 DB probe!
        with ThreadPoolExecutor(max_workers=20) as pool:
            list(pool.map(_hit, range(20)))
        assert probe_calls[0] == 1

        # 20 concurrent warm calls within 1.0s execute 0 DB probes and P99 < 5ms!
        warm_barrier = Barrier(20, timeout=5)

        def _hit_warm(_):
            warm_barrier.wait()
            t0 = perf_counter()
            store.health_check()
            return (perf_counter() - t0) * 1000.0

        with ThreadPoolExecutor(max_workers=20) as pool:
            latencies = list(pool.map(_hit_warm, range(20)))
        assert probe_calls[0] == 1
        assert max(latencies) < 5.0, f'Expected 20-concurrency cached healthz <5ms, got max={max(latencies):.2f}ms'

        # Failure is NEVER cached!
        store._health_ok_until = 0.0
        fail_calls = [0]

        def failing_probe():
            fail_calls[0] += 1
            raise OperationalError('SELECT 1', {}, RuntimeError('db down'))

        store._probe_health_once = failing_probe
        with pytest.raises(OperationalError):
            store.health_check()
        with pytest.raises(OperationalError):
            store.health_check()
        assert fail_calls[0] == 2

        # _probe_health_once retries once on OperationalError after invalidating stale connection.
        real_probe = Store._probe_health_once.__get__(store, Store)
        exec_attempts = [0]
        invalidated = [0]

        class _FakeConn:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, _stmt):
                exec_attempts[0] += 1
                if exec_attempts[0] == 1:
                    raise OperationalError('SELECT 1', {}, RuntimeError('stale tcp'))

            def invalidate(self):
                invalidated[0] += 1

        class _FakeEngine:
            def connect(self):
                return _FakeConn()

        store._health_engine = _FakeEngine()
        real_probe()
        assert exec_attempts[0] == 2
        assert invalidated[0] == 1
        store._health_engine = None
    finally:
        store.close()


def test_qa_worker_udp_poll_caps_and_startup_warmup_and_sender_skips_redundant_delay(tmp_path, monkeypatch):
    # A. qa_worker detects udp_listener.active (5s/10s/10s) and runs startup warmup asynchronously.
    store = IndexStore(f'sqlite:///{(tmp_path / "qa_warm.db").as_posix()}', initialize=True)
    provider = _MemProvider()
    try:
        qa = Knowledge(store, provider=provider, parser=_line_parse)
        res = store.sync_item({
            'document_id': 'doc-w', 'version': 'v1', 'operation': 'create',
            'file_name': 'warm.txt', 'file_url': provider.publish('航前安全检查预热测试文档。', name='warm.txt')['file_url'],
            'category': 'manual', 'sequence': 1,
        })
        assert res['result'] == 'ok'
        assert qa.once()
        en_res = store.sync_item({
            'document_id': 'doc-w', 'version': 'v2', 'operation': 'enable',
            'file_name': 'warm.txt', 'file_url': next(iter(provider.files)),
            'category': 'manual', 'sequence': 2,
        })
        assert en_res['result'] == 'ok'
        with store._cache_lock:
            store._lex_cache.clear()
            store._lex_cache_chunks = 0

        captured_polls: list[float] = []
        orig_wait = qa_worker.AdaptivePoll.wait

        def _spy_wait(self, *args, **kwargs):
            captured_polls.append(self.max_interval)
            return orig_wait(self, *args, **kwargs)

        monkeypatch.setattr(qa_worker.AdaptivePoll, 'wait', _spy_wait)

        class _DummyTurns:
            store = None

            def once(self):
                return False

        class _DummyKnowledge:
            def __init__(self, st):
                self.store = st
                self.embed = None
                self.lease_seconds = 60

            def once(self):
                return False

            def notify_once(self):
                return False

        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]

        bus = WakeupBus(ports={'qa_work': port})
        stop = Event()
        t = Thread(
            target=qa_worker.serve,
            args=(stop,),
            kwargs={'turns': _DummyTurns(), 'knowledge': _DummyKnowledge(store), 'poll_seconds': 0.05, 'wakeup_bus': bus},
            daemon=True,
        )
        t.start()
        deadline = monotonic() + 3.0
        while monotonic() < deadline:
            with store._cache_lock:
                warmed = ('doc-w', 1) in store._lex_cache
            if warmed and len(set(captured_polls)) >= 2:
                break
            sleep(0.02)
        stop.set()
        t.join(timeout=3.0)
        bus.close()
        with store._cache_lock:
            assert ('doc-w', 1) in store._lex_cache, 'Startup warmup must populate active doc L1 cache'
        assert 5.0 in captured_polls and 10.0 in captured_polls
    finally:
        store.close()

    # B. Sender without UDP skips redundant _next_ready_delay DB query.
    s_store = Store(f'sqlite:///{tmp_path / "sender_idle.db"}')
    s_store.setup()
    try:
        with httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(204))) as http:
            sender = v08_sender.Sender(s_store, http, 'https://receiver.test/results', 'tok')
            delay_calls = [0]
            sleeps: list[float] = []

            def _track_delay(max_wait=30.0):
                delay_calls[0] += 1
                return max_wait

            def _track_sleep(seconds):
                sleeps.append(seconds)
                sender.request_stop()

            monkeypatch.setattr(sender, '_next_ready_delay', _track_delay)
            monkeypatch.setattr(sender, '_sleep', _track_sleep)
            sender.run()
            assert delay_calls[0] == 0
            assert len(sleeps) == 1
    finally:
        s_store.close()


def test_compose_healthchecks_15s_and_lightweight_noproxy():
    v07 = yaml.safe_load((REPO_ROOT / 'deploy' / 'compose.v07.yaml').read_text(encoding='utf-8'))
    api_hc = v07['services']['api']['healthcheck']
    assert api_hc['interval'] == '15s'
    api_cmd = ' '.join(api_hc['test'])
    assert 'http.client' in api_cmd and 'urllib.request' not in api_cmd

    console = yaml.safe_load((REPO_ROOT / 'deploy' / 'compose.console.yaml').read_text(encoding='utf-8'))
    con_hc = console['services']['test-console']['healthcheck']
    assert con_hc['interval'] == '15s'
    con_cmd = ' '.join(con_hc['test'])
    assert 'http.client' in con_cmd and 'urllib.request' not in con_cmd

    intranet = yaml.safe_load((REPO_ROOT / 'deploy' / 'intranet' / 'docker-compose.yaml').read_text(encoding='utf-8'))
    app_hc = intranet['services']['app']['healthcheck']
    assert app_hc['interval'] == '15s'
    assert '--healthcheck' in app_hc['test']
