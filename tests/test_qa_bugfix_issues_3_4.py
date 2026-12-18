"""Synthetic regression tests for GitLab Issue #3 (20261215_13) and Issue #4 (20261216_14)."""

from __future__ import annotations

from hashlib import sha256

import pytest

from preflight_ai.modules.qa import turns as qa_turns
from preflight_ai.modules.qa.knowledge import Knowledge
from preflight_ai.modules.qa.turns import Turns
from preflight_ai.platform.qa_docreader import DocReader
from preflight_ai.platform.qa_index_store import IndexStore
from preflight_ai.platform.qa_turn_store import TurnStore
from test_qa_turns import EVIDENCE, SESSION, Knowledge as StubKnowledge, ask, snapshot


class _MemProvider:
    def __init__(self):
        self.files: dict[str, bytes] = {}

    def publish(self, text_body: str, *, name: str = 'manual.txt') -> dict:
        data = text_body.encode('utf-8')
        digest = sha256(data).hexdigest()
        url = f'https://files.example.test/{digest}/{name}'
        self.files[url] = data
        return {'file_name': name, 'file_url': url, 'sha256': digest}

    def file(self, url: str) -> bytes:
        return self.files[url]

    def document_status(self, payload: dict) -> None:
        pass


_SYNTH_MEETING_FAQ = {
    'faq_id': 'faq-meeting-ops',
    'version': 'v3',
    'category': '系统操作',
    'question': '航前协作页面&quot;一键入会&quot;如何操作？主会议结束后还能补充发言吗？',
    'answer': (
        '点击&quot;一键入会&quot;后，系统启动本场录音与实时转写，按协作确认&rarr;党员身份&rarr;特情预警步骤开展协作。'
        '注意：步骤浏览不等同于 SOP 语音校验通过。'
        '主会议结束后若存在遗漏事项，按钮变为&quot;补充会议&quot;，补充会议时效为 1 小时，超过 1 小时未补充自动生成会议纪要。'
    ),
    'keywords': ['一键入会', '补充会议', '录音', '实时转写', 'SOP 校验', '1 小时'],
}

_SYNTH_OFFLINE_FAQ = {
    'faq_id': 'faq-offline-qa',
    'version': 'v1',
    'category': '系统操作',
    'question': '离线状态下还能使用 AI 问答助手吗？',
    'answer': (
        '快捷问答点击预设问题可离线使用。关闭弹窗不会中断正在执行的问题，重开后可查看已有处理状态与结果。'
    ),
    'keywords': ['离线', '快捷问答', '本地同步'],
}


def test_issue3_html_escaped_faq_matches_plain_quote_exact_and_synonym_candidates(tmp_path):
    dsn = f'sqlite:///{(tmp_path / "issue3_html.db").as_posix()}'
    store = TurnStore(dsn, initialize=True)
    try:
        turns = Turns(store, knowledge=StubKnowledge(scope=[['d', 1, 'm.txt']], evidence=[EVIDENCE]), model=lambda *a: pytest.fail('should hit exact FAQ'))
        turns.refresh_faq(snapshot(_SYNTH_MEETING_FAQ, _SYNTH_OFFLINE_FAQ))

        # Exact match must normalize HTML entity &quot; to plain double quote.
        turns.submit(ask('exact-html', '航前协作页面"一键入会"如何操作？主会议结束后还能补充发言吗？'))
        assert turns.once() is True
        done = turns.events(SESSION, 'exact-html')[-1][1]
        assert done['status'] == 'faq_answered'
        assert done['sources'] == [{'type': 'faq', 'faq_id': 'faq-meeting-ops', 'version': 'v3'}]

        # Synonym-bridged colloquial query without Embedding must still surface offline FAQ candidate.
        cands_offline = turns._faq_candidates(
            {'question': '没网的时候还能查吗？', 'history': []},
            store.current_faq(),
            store.faq_head()[0],
        )
        assert any(c['faq_id'] == 'faq-offline-qa' for c in cands_offline)
    finally:
        store.close()


def test_issue3_faq_subquestion_and_asr_use_enabled_faq_body_as_grounded_evidence(tmp_path):
    dsn = f'sqlite:///{(tmp_path / "issue3_subq.db").as_posix()}'
    store = TurnStore(dsn, initialize=True)
    try:
        unrelated_doc = {
            'chunk_id': 'manual/v1/1',
            'document_id': 'manual',
            'version': 'v1',
            'file_name': '通用客舱手册.txt',
            'preview_url': 'https://files.example.test/manual.txt',
            'quote': '客舱乘务员应按要求检查应急设备铅封完好。',
            'locator': {'format': 'txt', 'start_line': 1, 'end_line': 1, 'section': '设备检查'},
        }
        seen_answer_evidence: list[list[dict]] = []

        def model(operation, payload, schema):
            if operation == 'faq_match':
                # Whole-question synonym check correctly rejects sub-questions.
                return schema(faq_id=None)
            assert operation == 'answer'
            seen_answer_evidence.append(payload['evidence'])
            faq_ev = next(e for e in payload['evidence'] if e['chunk_id'].startswith('faq:faq-meeting-ops/'))
            assert '补充会议时效为 1 小时' in faq_ev['quote']
            assert '&quot;' not in faq_ev['quote']
            return schema(
                paragraphs=[{
                    'text': '补充会议时效为 1 小时，超过 1 小时未补充将自动生成会议纪要。',
                    'citations': [{
                        'chunk_id': faq_ev['chunk_id'],
                        'quote': '补充会议时效为 1 小时，超过 1 小时未补充自动生成会议纪要。',
                    }],
                }],
                uncovered=[],
            )

        turns = Turns(store, knowledge=StubKnowledge(scope=[['manual', 1, '通用客舱手册.txt']], evidence=[unrelated_doc]), model=model)
        turns.refresh_faq(snapshot(_SYNTH_MEETING_FAQ, _SYNTH_OFFLINE_FAQ))

        turns.submit(ask('subq-1', '主会议结束后补充会议的有效期是 1 小时吗？'))
        assert turns.once() is True
        done = turns.events(SESSION, 'subq-1')[-1][1]
        assert done['status'] == 'supported'
        assert done['sources'] == [{'type': 'faq', 'faq_id': 'faq-meeting-ops', 'version': 'v3'}]
        assert '1 小时' in done['answer']
        assert seen_answer_evidence

        # Single acronym query 'asr' must also retrieve the FAQ body via synonym '实时转写'.
        asr_seen: list[list[str]] = []

        def asr_model(operation, payload, schema):
            if operation == 'faq_match':
                return schema(faq_id=None)
            if operation == 'rewrite':
                return schema(query='ASR 实时转写 录音')
            assert operation == 'answer'
            asr_seen.append([e['chunk_id'] for e in payload['evidence']])
            faq_ev = next(e for e in payload['evidence'] if e['chunk_id'].startswith('faq:faq-meeting-ops/'))
            return schema(
                paragraphs=[{
                    'text': '点击“一键入会”后系统启动本场录音与实时转写。',
                    'citations': [{
                        'chunk_id': faq_ev['chunk_id'],
                        'quote': '点击"一键入会"后，系统启动本场录音与实时转写',
                    }],
                }],
                uncovered=[],
            )

        turns_asr = Turns(store, knowledge=StubKnowledge(scope=[['manual', 1, '通用客舱手册.txt']], evidence=[unrelated_doc]), model=asr_model)
        turns_asr.submit(ask('subq-asr', 'asr'))
        assert turns_asr.once() is True
        done_asr = turns_asr.events(SESSION, 'subq-asr')[-1][1]
        assert done_asr['status'] == 'supported'
        assert done_asr['sources'] == [{'type': 'faq', 'faq_id': 'faq-meeting-ops', 'version': 'v3'}]
        assert any(cid.startswith('faq:faq-meeting-ops/') for cid in asr_seen[0])
    finally:
        store.close()


def test_issue3_zero_overlap_colloquial_subquestion_falls_back_to_small_faq_pool(tmp_path):
    dsn = f'sqlite:///{(tmp_path / "issue3_zero_overlap.db").as_posix()}'
    store = TurnStore(dsn, initialize=True)
    try:
        unrelated_doc = {
            'chunk_id': 'manual/v1/1',
            'document_id': 'manual',
            'version': 'v1',
            'file_name': '通用客舱手册.txt',
            'preview_url': 'https://files.example.test/manual.txt',
            'quote': '起飞前检查客舱灯光亮度并做好广播准备。',
            'locator': {'format': 'txt', 'start_line': 1, 'end_line': 1, 'section': '常规服务'},
        }
        answer_rounds: list[list[str]] = []

        def model(operation, payload, schema):
            if operation == 'faq_match':
                return schema(faq_id=None)
            if operation == 'rewrite':
                return schema(query='关闭 页面 窗口 刚才 问题 保留')
            assert operation == 'answer'
            cids = [e['chunk_id'] for e in payload['evidence']]
            answer_rounds.append(cids)
            faq_ev = next((e for e in payload['evidence'] if e['chunk_id'].startswith('faq:faq-offline-qa/')), None)
            if faq_ev is None:
                # Round 1 only saw unrelated manual chunk -> cannot answer, even without emitting search_query.
                return schema(paragraphs=[], uncovered=[])
            return schema(
                paragraphs=[{
                    'text': '关闭弹窗不会中断正在执行的问题，重开后可查看已有处理状态与结果。',
                    'citations': [{
                        'chunk_id': faq_ev['chunk_id'],
                        'quote': '关闭弹窗不会中断正在执行的问题，重开后可查看已有处理状态与结果。',
                    }],
                }],
                uncovered=[],
            )

        turns = Turns(store, knowledge=StubKnowledge(scope=[['manual', 1, '通用客舱手册.txt']], evidence=[unrelated_doc]), model=model)
        turns.refresh_faq(snapshot(_SYNTH_MEETING_FAQ, _SYNTH_OFFLINE_FAQ))

        # Zero lexical overlap with FAQ keywords/question ('关掉界面再进来，之前发的会丢吗？')
        turns.submit(ask('zero-overlap-1', '关掉界面再进来，之前发的会丢吗？'))
        assert turns.once() is True
        done = turns.events(SESSION, 'zero-overlap-1')[-1][1]
        assert done['status'] == 'supported'
        assert done['sources'] == [{'type': 'faq', 'faq_id': 'faq-offline-qa', 'version': 'v1'}]
        assert any(cid.startswith('faq:faq-offline-qa/') for cids in answer_rounds for cid in cids)
    finally:
        store.close()


def test_issue3_faq_evidence_grounding_rejects_hallucinated_quote_and_skips_ambiguous_faq(tmp_path):
    dsn = f'sqlite:///{(tmp_path / "issue3_guard.db").as_posix()}'
    store = TurnStore(dsn, initialize=True)
    try:
        # 1. Hallucinated quote against FAQ evidence must still trigger SOURCE_VALIDATION_FAILED.
        def bad_quote_model(operation, payload, schema):
            if operation == 'faq_match':
                return schema(faq_id=None)
            assert operation == 'answer'
            faq_ev = next(e for e in payload['evidence'] if e['chunk_id'].startswith('faq:faq-meeting-ops/'))
            return schema(
                paragraphs=[{
                    'text': '补充会议时效为 5 小时。',
                    'citations': [{'chunk_id': faq_ev['chunk_id'], 'quote': '补充会议时效为 5 小时'}],
                }],
                uncovered=[],
            )

        turns = Turns(store, knowledge=StubKnowledge(scope=[['m', 1, 'm.txt']], evidence=[EVIDENCE]), model=bad_quote_model, model_retries=0)
        turns.refresh_faq(snapshot(_SYNTH_MEETING_FAQ))
        turns.submit(ask('bad-faq-quote', '补充会议有效期多久？'))
        assert turns.once() is True
        done = turns.events(SESSION, 'bad-faq-quote')[-1][1]
        assert done['status'] == 'failed'
        assert done['error']['code'] == 'SOURCE_VALIDATION_FAILED'

        # 2. Duplicate normalized question FAQs are ambiguous and must NOT leak into FAQ evidence fallback.
        dup_faq = dict(_SYNTH_MEETING_FAQ, faq_id='faq-meeting-ops-dup', answer='完全不同的答案。')
        turns.refresh_faq(snapshot(_SYNTH_MEETING_FAQ, dup_faq, etag='"dup-v2"'))
        assert qa_turns._search_faq_evidence('补充会议有效期多久？', store.current_faq()) == []
    finally:
        store.close()


def test_issue4_num_unit_query_ranks_true_1hour_clauses_top2_and_filters_false_cooccurrence(tmp_path):
    dsn = f'sqlite:///{(tmp_path / "issue4_1h.db").as_posix()}'
    store = IndexStore(dsn, initialize=True)
    provider = _MemProvider()
    try:
        qa = Knowledge(store, provider=provider, parser=DocReader(chunk_max_chars=260, chunk_overlap_chars=0))
        crew_manual = '\n\n'.join([
            '3.1.3.4 飞行值勤期限制\n（1）按照最低数量配备客舱乘务员时，其值勤期不得超过 14 小时。',
            '3.1.3.3 累积飞行时间限制\n（1）任何连续 7 个日历日，飞行值勤期不超过 70 小时。',
            '3.1.3.4 值勤期延长\n（1）发生意外运行情况时，实际值勤期最多不得超过规定限制的 2 小时。',
            '3.4.1.2 颠簸预报更新\n（1）世界区域预报中心每 6 小时发布一次最新航路颠簸预报数据。',
            '4.9.2 酒精饮料限制\n（1）客舱乘务员在执勤前 8 小时内严禁饮用含酒精饮料，执勤前 12 小时控制饮酒。',
            '5.12.3.2 水上求生技能\n（1）无救生衣踩水维持 2 小时，穿救生衣保护姿势可坚持 4 小时。',
            '4.9.4.5 机组餐食管理\n飞行中，操纵飞机的两名飞行员禁止同时进餐，如果给机长和副驾驶配用同种餐食，要求机长和副驾驶间隔 1 小时进餐。',
        ])
        collab_doc = '\n\n'.join([
            '2.1 一键入会\n点击一键入会后，系统启动本场录音与实时转写。',
            '2.4 补充会议\n主会议结束后若存在遗漏事项，按钮变为补充会议。补充会议时效为 1 小时；超过 1 小时未补充，则隐藏补充会议按钮并自动生成会议纪要。',
        ])
        qa.submit('crew-manual', 'v1', provider.publish(crew_manual, name='客舱乘务员手册.txt'))
        qa.submit('collab-doc', 'v1', provider.publish(collab_doc, name='航前协作知识问答库文档.txt'))
        assert qa.once() is True
        assert qa.once() is True
        scope = qa.snapshot()

        # Verify BOTH Cold L2 postings AND Warm L1 cache produce identical Top-2 true '1小时' clauses!
        for mode in ('L2_cold', 'L1_warm'):
            if mode == 'L2_cold':
                with store._cache_lock:
                    store._lex_cache.clear()
                    store._lex_cache_chunks = 0
            else:
                store.warm_active_lexical_cache()
            hits = qa.search(scope, '1小时')
            top2_quotes = [h['quote'] for h in hits[:2]]
            assert len(hits) >= 2, f'{mode}: expected at least 2 hits, got {len(hits)}'
            assert any('间隔 1 小时进餐' in q for q in top2_quotes), f'{mode}: top2={top2_quotes}'
            assert any('补充会议时效为 1 小时' in q for q in top2_quotes), f'{mode}: top2={top2_quotes}'
            # False co-occurrences like '（1）... 14 小时' or '（1）... 70 小时' must NOT pollute results!
            all_quotes = '\n'.join(h['quote'] for h in hits)
            assert '14 小时' not in all_quotes, f'{mode}: false co-occurrence 14小时 leaked into {all_quotes}'
            assert '70 小时' not in all_quotes, f'{mode}: false co-occurrence 70小时 leaked into {all_quotes}'
    finally:
        store.close()


def test_issue4_answer_prompt_guides_standalone_short_query_against_unrelated_history_bias():
    prompt = qa_turns.PROMPTS['answer']
    assert '简短关键词' in prompt or '不含指代词' in prompt
    assert '无关历史' in prompt or '不要受较早' in prompt
