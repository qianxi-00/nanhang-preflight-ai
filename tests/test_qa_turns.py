import pytest
from sqlalchemy import Text, cast, select

from preflight_ai.modules.qa import turns as qa_turns
from preflight_ai.modules.qa.turns import TurnError, Turns
from preflight_ai.platform import qa_turn_store
from preflight_ai.platform.qa_turn_store import TurnStore


SESSION = 'c2dabdf0-42fb-4e77-8edf-31100da5d800'
OTHER_SESSION = '4132527d-5ae2-4508-9bd2-7604f656a381'
FAQ = {
    'faq_id': 'faq-demo', 'version': 'v3', 'question': '在哪里查看演示手册？',
    'answer': ' 请在资料页打开演示手册。\n\n第二段。\n', 'keywords': ['演示手册'],
}


class Knowledge:
    def __init__(self, scope=None, evidence=()):
        self.scope = scope
        self.evidence = list(evidence)

    def snapshot(self):
        return self.scope

    def search(self, scope, query):
        assert scope == self.scope
        return self.evidence


class Provider:
    def __init__(self, response):
        self.response = response
        self.etags = []

    def faq(self, etag):
        self.etags.append(etag)
        return self.response


def no_model(*_):
    pytest.fail('unexpected model invocation')


def snapshot(*faqs, etag='"faq-demo-v1"'):
    return Provider((etag, {'faqs': list(faqs)}))


@pytest.fixture
def service(tmp_path):
    dsn = f'sqlite:///{tmp_path.as_posix()}/qa.sqlite'
    store = TurnStore(dsn, initialize=True)
    try:
        yield dsn, store, Turns(store, knowledge=Knowledge(), model=no_model)
    finally:
        store.close()


def test_suggestions_use_only_last_valid_committed_faq_snapshot(service):
    dsn, _, turns = service
    with pytest.raises(TurnError) as missing:
        turns.suggest('演示手册')
    assert (missing.value.status, missing.value.code) == (503, 'SERVICE_UNAVAILABLE')
    provider = snapshot(FAQ)
    turns.refresh_faq(provider)
    assert provider.etags == [None]

    with pytest.raises(TurnError):
        turns.refresh_faq(snapshot(FAQ, etag='W/"weak"'))
    with pytest.raises(TurnError):
        turns.refresh_faq(snapshot(FAQ, FAQ, etag='"invalid"'))

    other_store = TurnStore(dsn)
    try:
        other = Turns(other_store, knowledge=Knowledge(), model=no_model)
        unchanged = Provider(None)
        other.refresh_faq(unchanged)
        assert unchanged.etags == ['"faq-demo-v1"']
        assert other.suggest('手册在哪里') == {'items': [
            {'faq_id': 'faq-demo', 'version': 'v3', 'question': FAQ['question']},
        ]}
        assert other.suggest('发动机') == {'items': []}
        other.refresh_faq(snapshot(etag='"empty"'))
        assert turns.suggest('演示手册') == {'items': []}
    finally:
        other_store.close()


def ask(request_id='ask-01', question=FAQ['question'], session_id=SESSION):
    return {'session_id': session_id, 'request_id': request_id, 'question': question}


def test_turn_json_keeps_chinese_compact_and_rejects_unpaired_surrogates(service):
    _, store, turns = service
    chinese = ask('chinese', '中文问题？')
    turns.submit(chinese)
    surrogate = ask('surrogate', '孤立\ud800字符', OTHER_SESSION)
    with pytest.raises(TurnError) as invalid:
        turns.submit(surrogate)

    with store.engine.connect() as conn:
        stored_chinese = conn.scalar(select(cast(qa_turn_store.turns.c.question, Text)).where(
            qa_turn_store.turns.c.request_id == 'chinese'))

    assert invalid.value.code == 'INVALID_REQUEST'
    assert '中文问题？' in stored_chinese
    assert r'\u4e2d' not in stored_chinese
    assert store.recorded_question(OTHER_SESSION, 'surrogate') is None


def test_exact_faq_turn_replays_original_answer_after_worker_and_snapshot_change(service):
    dsn, _, turns = service
    turns.refresh_faq(snapshot(FAQ))
    first = ask(question='  在哪里查看演示手册?  ')
    turns.submit(first)
    turns.submit(first)
    assert turns.events(SESSION, 'ask-01') == [('progress', {'stage': 'faq_match'})]
    with pytest.raises(TurnError) as busy:
        turns.submit(ask('ask-02'))
    assert (busy.value.status, busy.value.code) == (409, 'CONVERSATION_BUSY')
    with pytest.raises(TurnError) as conflict:
        turns.submit(ask(question=FAQ['question']))
    assert (conflict.value.status, conflict.value.code) == (409, 'REQUEST_ID_CONFLICT')

    worker_store = TurnStore(dsn)
    try:
        worker = Turns(worker_store, knowledge=Knowledge(), model=no_model)
        assert worker.once() is True
        assert worker.once() is False
        worker.refresh_faq(snapshot(etag='"empty"'))
    finally:
        worker_store.close()

    turns.submit(first)
    assert turns.events(SESSION, 'ask-01') == [
        ('progress', {'stage': 'faq_match'}),
        ('delta', {'text': FAQ['answer']}),
        ('done', {
            'request_id': 'ask-01', 'status': 'faq_answered', 'answer': FAQ['answer'],
            'sources': [{'type': 'faq', 'faq_id': 'faq-demo', 'version': 'v3'}], 'uncovered': [],
        }),
    ]


EVIDENCE = {
    'chunk_id': 'chunk-01', 'document_id': 'doc-demo', 'version': 'v1',
    'file_name': '演示手册.pdf', 'preview_url': 'https://files.example.com/qa/v1.pdf?signature=synthetic-test',
    'quote': '进入演示\n记录页即可查看。其余是其他内容。',
    'locator': {'format': 'pdf', 'page': 2, 'section': '演示记录'},
}


@pytest.mark.parametrize('chunk_id, quote, expected', [
    ('chunk-01', '进入演示记录页即可查看。', 'partially_supported'),
    ('chunk-other', '进入演示记录页即可查看。', 'SOURCE_VALIDATION_FAILED'),
    ('chunk-01', '虚构的原文。', 'SOURCE_VALIDATION_FAILED'),
])
def test_document_answer_is_published_only_if_all_actual_references_are_valid(service, chunk_id, quote, expected):
    _, store, turns = service
    turns.refresh_faq(snapshot())

    def model(operation, payload, schema):
        assert operation == 'answer'
        assert payload['question'] == '怎么查看演示记录，能导出吗？'
        assert payload['evidence'] == [{
            'chunk_id': EVIDENCE['chunk_id'],
            'quote': f"[文档: {EVIDENCE['file_name']} | 章节: {EVIDENCE['locator']['section']}]\n{EVIDENCE['quote']}",
        }]
        assert turns.events(SESSION, 'ask-01')[-1] == ('progress', {'stage': 'answer_generation'})
        return schema(paragraphs=[{
            'text': '进入演示记录页即可查看。',
            'citations': [{'chunk_id': 'chunk-01', 'quote': '进入演示记录页即可查看。'}],
        }, {
            'text': '打开后可查看相关记录。', 'citations': [{'chunk_id': chunk_id, 'quote': quote}],
        }], uncovered=['演示记录能否导出'])

    turns = Turns(store, knowledge=Knowledge(['v1'], [EVIDENCE]), model=model)
    turns.submit(ask(question='怎么查看演示记录，能导出吗？'))
    assert turns.once()
    events = turns.events(SESSION, 'ask-01')
    assert events[:3] == [
        ('progress', {'stage': 'faq_match'}), ('progress', {'stage': 'document_search'}),
        ('progress', {'stage': 'answer_generation'}),
    ]
    if expected == 'partially_supported':
        assert events[-1] == ('done', {
            'request_id': 'ask-01', 'status': expected, 'uncovered': ['演示记录能否导出'],
            'answer': '进入演示记录页即可查看。[1]\n\n打开后可查看相关记录。[1]\n\n资料未覆盖：演示记录能否导出。',
            'sources': [{
                'type': 'document', 'document_id': 'doc-demo', 'version': 'v1', 'title': '演示手册.pdf',
                'format': 'pdf', 'page': 2, 'section': '演示记录', 'quote': EVIDENCE['quote'],
                'preview_url': EVIDENCE['preview_url'],
            }],
        })
        assert ''.join(payload['text'] for event, payload in events if event == 'delta') == events[-1][1]['answer']
    else:
        assert len(events) == 4
        assert events[-1][1]['status'] == 'failed'
        assert events[-1][1]['error']['code'] == expected
        assert events[-1][1]['sources'] == []


@pytest.mark.parametrize('points, status, uncovered, suffix', [
    (['演示记录能否导出？', ' 能否打印。 ', '；', ''], 'partially_supported', ['演示记录能否导出', '能否打印'],
     '\n\n资料未覆盖：演示记录能否导出；能否打印。'),
    (['。', '  '], 'supported', [], ''),
])
def test_uncovered_points_are_listed_without_their_own_end_punctuation(service, points, status, uncovered, suffix):
    _, store, turns = service
    turns.refresh_faq(snapshot())

    def model(operation, payload, schema):
        assert operation == 'answer'
        return schema(paragraphs=[{
            'text': '进入演示记录页即可查看。',
            'citations': [{'chunk_id': 'chunk-01', 'quote': '进入演示记录页即可查看。'}],
        }], uncovered=points)

    turns = Turns(store, knowledge=Knowledge(['v1'], [EVIDENCE]), model=model)
    turns.submit(ask(question='演示记录能导出和打印吗？'))
    assert turns.once()
    done = turns.events(SESSION, 'ask-01')[-1][1]
    assert (done['status'], done['uncovered']) == (status, uncovered)
    assert done['answer'] == '进入演示记录页即可查看。[1]' + suffix


def test_expired_worker_cannot_change_events_and_replacement_reuses_pinned_scope(service, monkeypatch):
    dsn, store, original = service
    now = [1000.0]
    monkeypatch.setattr(qa_turn_store, 'time', lambda: now[0])
    original.refresh_faq(snapshot())
    new_store = TurnStore(dsn)
    calls = []

    class PublishedKnowledge(Knowledge):
        def snapshot(self):
            pytest.fail('recovery must reuse the first worker’s scope')

        def search(self, scope, query):
            calls.append(scope)
            return [EVIDENCE]

    def replacement_model(operation, payload, schema):
        assert operation == 'answer'
        return schema(paragraphs=[{
            'text': '接管完成。',
            'citations': [{'chunk_id': 'chunk-01', 'quote': '进入演示记录页即可查看。'}],
        }], uncovered=[])

    def expired_model(operation, payload, schema):
        assert operation == 'answer'
        now[0] += 121
        new_worker = Turns(new_store, knowledge=PublishedKnowledge(), model=replacement_model)
        assert new_worker.once()
        assert not new_worker.once()
        raise RuntimeError('old worker failed after replacement completed')

    original = Turns(store, knowledge=Knowledge({'doc-demo': 'v1'}, [EVIDENCE]), model=expired_model,
                     lease_seconds=120, turn_timeout_seconds=600)
    try:
        original.submit(ask(question='演示记录在哪里？'))
        assert original.once()
        events = original.events(SESSION, 'ask-01')
        assert [event for event, _ in events] == ['progress', 'progress', 'progress', 'delta', 'done']
        assert events[-1][1]['answer'] == '接管完成。[1]'
        assert calls == [{'doc-demo': 'v1'}]
    finally:
        new_store.close()


def test_queued_turn_keeps_faq_and_index_as_of_submission(service):
    _, store, turns = service
    turns.refresh_faq(snapshot(FAQ))
    turns.submit(ask())
    turns.refresh_faq(snapshot(dict(FAQ, answer='更新后的答案。', version='v4'), etag='"v4"'))
    assert turns.once()
    assert turns.events(SESSION, 'ask-01')[-1][1]['answer'] == FAQ['answer']

    class SwappableKnowledge(Knowledge):
        def search(self, scope, query):
            assert scope == {'doc-demo': 'v1'}
            return [EVIDENCE]

    def model(operation, payload, schema):
        if operation == 'faq_match':
            return schema(faq_id=None)
        assert operation == 'answer'
        return schema(paragraphs=[{
            'text': '可以查看。',
            'citations': [{'chunk_id': 'chunk-01', 'quote': '进入演示记录页即可查看。'}],
        }], uncovered=[])

    database = SwappableKnowledge({'doc-demo': 'v1'})
    turns = Turns(store, knowledge=database, model=model)
    followup = ask('ask-02', '资料如何显示？')
    turns.submit(followup)
    database.scope = {'doc-demo': 'v2'}
    turns.submit(followup)
    assert turns.once()
    assert turns.events(SESSION, 'ask-02')[-1][1]['sources'][0]['version'] == 'v1'


def test_deadline_finalizes_pending_turn_for_stream_and_allows_new_request(service, monkeypatch):
    _, store, _ = service
    now = [1000.0]
    monkeypatch.setattr(qa_turn_store, 'time', lambda: now[0])
    turns = Turns(store, knowledge=Knowledge(), model=no_model, turn_timeout_seconds=2)
    turns.submit(ask())
    now[0] += 2
    events = turns.events(SESSION, 'ask-01')
    assert [name for name, _ in events] == ['progress', 'done']
    assert events[-1][1] == {
        'request_id': 'ask-01', 'status': 'failed', 'answer': '知识问答暂不可用，请稍后重试。',
        'sources': [], 'uncovered': [], 'error': {'code': 'TURN_TIMEOUT', 'message': '问答处理超时，请稍后重试。'},
    }
    turns.submit(ask('ask-02'))
    assert turns.once()
    assert turns.events(SESSION, 'ask-02')[-1][1]['error']['code'] == 'KNOWLEDGE_NOT_READY'
    turns.submit(ask())
    assert turns.events(SESSION, 'ask-01') == events


def test_followup_history_is_successful_same_session_only_and_supplement_uses_pinned_scope(service):
    _, store, initial = service
    initial.model = lambda op, payload, schema: schema(faq_id=None) if op == 'faq_match' else no_model(op, payload, schema)
    initial.refresh_faq(snapshot(FAQ))
    for body in (ask(), ask('ask-02', '无关问题'), ask(session_id=OTHER_SESSION)):
        initial.submit(body)
        assert initial.once()
    assert initial.events(SESSION, 'ask-02')[-1][1]['error']['code'] == 'KNOWLEDGE_NOT_READY'

    second = dict(EVIDENCE, chunk_id='chunk-02', document_id='doc-export', version='v8',
                  file_name='导出.md', locator={'format': 'md', 'start_line': 4, 'end_line': 5},
                  quote='演示记录支持导出。')
    calls = []

    class KnowledgeWithUpdate:
        def snapshot(self):
            return {'doc-demo': 'v1', 'doc-export': 'v8'}

        def search(self, scope, query):
            assert scope == {'doc-demo': 'v1', 'doc-export': 'v8'}
            calls.append(query)
            if len(calls) == 1:
                self.snapshot = lambda: {'doc-demo': 'v2'}
                return [EVIDENCE]
            return [second, EVIDENCE]

    def model(operation, payload, schema):
        assert payload['history'] == [{'question': FAQ['question'], 'answer': FAQ['answer']}]
        if operation == 'faq_match':
            return schema(faq_id=None)
        if operation == 'rewrite':
            return schema(query='演示记录如何查看及导出')
        assert operation == 'answer'
        doc_evidence = [item for item in payload['evidence'] if not item['chunk_id'].startswith('faq:')]
        if len(doc_evidence) == 1:
            return schema(paragraphs=[], uncovered=[], search_query='演示记录支持导出')
        assert doc_evidence == [
            {'chunk_id': item['chunk_id'], 'quote': qa_turns._contextual_quote(item)} for item in (EVIDENCE, second)
        ]
        return schema(paragraphs=[{
            'text': '可以导出演示记录。', 'citations': [{'chunk_id': 'chunk-02', 'quote': second['quote']}],
        }, {
            'text': '可进入记录页查看。', 'citations': [{'chunk_id': 'chunk-01', 'quote': '进入演示记录页即可查看。'}],
        }], uncovered=[], search_query='不应进行第三次检索')

    turns = Turns(store, knowledge=KnowledgeWithUpdate(), model=model)
    turns.submit(ask('ask-03', '这个能导出吗？'))
    assert turns.once()
    assert calls == ['演示记录如何查看及导出', '演示记录支持导出']
    final = turns.events(SESSION, 'ask-03')[-1][1]
    assert final['status'] == 'supported'
    assert final['answer'] == '可以导出演示记录。[1]\n\n可进入记录页查看。[2]'
    assert [(source['document_id'], source['version']) for source in final['sources']] == [
        ('doc-export', 'v8'), ('doc-demo', 'v1'),
    ]
    assert (final['sources'][0]['start_line'], final['sources'][0]['end_line']) == (4, 5)


@pytest.mark.parametrize('branch, expected', [
    ('ambiguous_faq', 'unsupported'),
    ('faq_failure', 'FAQ_MATCH_FAILED'),
    ('retrieval_failure', 'RETRIEVAL_FAILED'),
    ('generation_failure', 'GENERATION_FAILED'),
])
def test_document_miss_and_dependency_failures_preserve_their_contract(service, branch, expected):
    _, store, initial = service
    faqs = [FAQ, dict(FAQ, faq_id='duplicate-question', answer='另一份答案。')] if branch == 'ambiguous_faq' else [FAQ]
    initial.refresh_faq(snapshot(*faqs))
    question = FAQ['question'] if branch == 'ambiguous_faq' else '演示手册从哪里打开？'

    class BranchKnowledge(Knowledge):
        def search(self, scope, query):
            if branch == 'retrieval_failure':
                raise RuntimeError('embedding gateway error')
            return super().search(scope, query)

    def model(operation, payload, schema):
        if operation == 'faq_match':
            assert branch != 'ambiguous_faq'
            if branch == 'faq_failure':
                raise RuntimeError('matcher gateway error')
            return schema(faq_id=None)
        if operation == 'rewrite':
            assert branch == 'ambiguous_faq'
            return schema(query='演示手册位置')
        assert operation == 'answer' and branch == 'generation_failure'
        return {'uncovered': [], 'paragraphs': [{'text': 'invalid malformed paragraph'}]}

    knowledge = BranchKnowledge(['v1'], [] if branch == 'ambiguous_faq' else [EVIDENCE])
    turns = Turns(store, knowledge=knowledge, model=model)
    turns.submit(ask(question=question))
    assert turns.once()
    events = turns.events(SESSION, 'ask-01')
    assert all(event != 'delta' for event, _ in events)
    terminal = events[-1][1]
    assert terminal['sources'] == terminal['uncovered'] == []
    if expected == 'unsupported':
        assert terminal['status'] == 'unsupported'
        assert terminal['answer'] == '不好意思，无法回复您的问题'
        assert 'error' not in terminal
    else:
        assert terminal['status'] == 'failed'
        assert terminal['error']['code'] == expected


@pytest.mark.parametrize(('cited_quote', 'expected_status', 'expected_quote'), [
    (
        '1. 客舱乘务员执勤时须随身携带有效的体检合格证和训练合格证',
        'supported',
        '1、客舱乘务员执勤时，须随身携带有效的《体检合格证》和《训练合格证》。',
    ),
    (
        '客舱乘务员执勤时……须随身携带有效的体检合格证和训练合格证',
        'supported',
        '客舱乘务员执勤时，须随身携带有效的《体检合格证》和《训练合格证》。',
    ),
    (
        '1、客舱乘务员执勤时，须随身携带有效体检合格证及训练合格证',
        'supported',
        '1、客舱乘务员执勤时，须随身携带有效的《体检合格证》和《训练合格证》。',
    ),
    (
        '客舱乘务员执勤时……须随身携带有效的体检合格证和训练合格证，不得遗漏',
        'failed',
        None,
    ),
    (
        '1、客舱乘务员执勤时，须随身携带有效的5本体检合格证和训练合格证',
        'failed',
        None,
    ),
    (
        '2、证件遗失或过期时，应3日内向乘务部报告并按规定补办',
        'failed',
        None,
    ),
    (
        '乘务员必须在航班起飞前三小时完成体能跑步测试。',
        'failed',
        None,
    ),
])
def test_citation_grounding_tolerates_minor_punctuation_but_rejects_unrelated_quotes(
    service, cited_quote, expected_status, expected_quote,
):
    _, store, turns = service
    turns.refresh_faq(snapshot())
    manual_chunk = {
        'chunk_id': 'manual/v1/1',
        'document_id': 'manual',
        'version': 'v1',
        'file_name': '客舱乘务员手册.docx',
        'preview_url': 'https://files.example.com/qa/manual.docx',
        'quote': (
            '1、客舱乘务员执勤时，须随身携带有效的《体检合格证》和《训练合格证》。\n'
            '2、证件遗失或过期时，应及时向乘务部报告并按规定补办。'
        ),
        'locator': {'format': 'docx', 'section': '执勤资质', 'clause': '2.1.1.3'},
    }

    def model(operation, payload, schema):
        assert operation == 'answer'
        return schema(paragraphs=[{
            'text': '客舱乘务员执勤时应随身携带有效证件。',
            'citations': [{'chunk_id': 'manual/v1/1', 'quote': cited_quote}],
        }], uncovered=[])

    turns = Turns(store, knowledge=Knowledge(['v1'], [manual_chunk]), model=model)
    turns.submit(ask(question='执勤需要携带哪些证件？'))
    assert turns.once()
    terminal = turns.events(SESSION, 'ask-01')[-1][1]
    assert terminal['status'] == expected_status
    if expected_status == 'supported':
        assert qa_turns._ground_quote(manual_chunk['quote'], cited_quote) == expected_quote
        assert terminal['sources'][0]['quote'] == manual_chunk['quote']
    else:
        assert terminal['error']['code'] == 'SOURCE_VALIDATION_FAILED'
        assert terminal['sources'] == []


def test_chunk_level_source_consolidation_merges_same_chunk_and_still_rejects_hallucinations(service):
    _, store, turns = service
    turns.refresh_faq(snapshot())
    clause_chunk = {
        'chunk_id': 'manual/v1/13',
        'document_id': 'manual',
        'version': 'v1',
        'file_name': '客舱乘务员手册.docx',
        'preview_url': 'https://files.example.com/qa/manual.docx',
        'quote': (
            '2.3.1 预先准备\n'
            'a. 手表：走时准确且可显示时、分、秒；\n'
            'b. 手电筒：公司统一配发且处于良好工作状态；\n'
            'c. 资格证件：训练合格证、空勤登机证及体检合格证。'
        ),
        'locator': {'format': 'docx', 'section': '2.3 客舱安全程序 / 2.3.1 预先准备', 'clause': '2.3.1'},
    }
    bag_chunk = {
        'chunk_id': 'manual/v1/47',
        'document_id': 'manual',
        'version': 'v1',
        'file_name': '客舱乘务员手册.docx',
        'preview_url': 'https://files.example.com/qa/manual.docx',
        'quote': '3.1.5.3 严禁将资料箱、安全装具箱、装有飞行证件资料的行李箱包托运。',
        'locator': {'format': 'docx', 'section': '3 运行规则 / 3.1 运行规则', 'clause': '3.1.5.3'},
    }

    def consolidated_model(operation, payload, schema):
        assert operation == 'answer'
        return schema(paragraphs=[
            {
                'text': '执勤用具包括手表、手电筒，以及相关资格证件。',
                'citations': [
                    {'chunk_id': 'manual/v1/13', 'quote': 'a. 手表：走时准确且可显示时、分、秒；'},
                    {'chunk_id': 'manual/v1/13', 'quote': 'b. 手电筒：公司统一配发且处于良好工作状态；'},
                    {'chunk_id': 'manual/v1/13', 'quote': 'c. 资格证件：训练合格证、空勤登机证及体检合格证。'},
                ],
            },
            {
                'text': '同时仍须确认本人手表、手电筒处于有效状态。',
                'citations': [{'chunk_id': 'manual/v1/13', 'quote': 'b. 手电筒：公司统一配发且处于良好工作状态；'}],
            },
            {
                'text': '飞行箱包禁止托运资料箱与装具箱。',
                'citations': [{'chunk_id': 'manual/v1/47', 'quote': '严禁将资料箱、安全装具箱、装有飞行证件资料的行李箱包托运。'}],
            },
        ], uncovered=[])

    t1 = Turns(store, knowledge=Knowledge(['v1'], [clause_chunk, bag_chunk]), model=consolidated_model)
    t1.submit(ask(question='需要携带哪些证件用具，箱包有什么托运规定？'))
    assert t1.once()
    done = t1.events(SESSION, 'ask-01')[-1][1]
    assert done['status'] == 'supported'
    assert done['answer'] == (
        '执勤用具包括手表、手电筒，以及相关资格证件。[1]\n\n'
        '同时仍须确认本人手表、手电筒处于有效状态。[1]\n\n'
        '飞行箱包禁止托运资料箱与装具箱。[2]'
    )
    assert [s['quote'] for s in done['sources']] == [clause_chunk['quote'], bag_chunk['quote']]

    # If any duplicate-chunk citation contains a fabricated claim, grounding must still fail.
    def hallucinating_model(operation, payload, schema):
        assert operation == 'answer'
        return schema(paragraphs=[{
            'text': '需携带手表、手电筒与 5000 元备用现金。',
            'citations': [
                {'chunk_id': 'manual/v1/13', 'quote': 'a. 手表：走时准确且可显示时、分、秒；'},
                {'chunk_id': 'manual/v1/13', 'quote': '乘务员须额外携带 5000 元现金备用。'},
            ],
        }], uncovered=[])

    t2 = Turns(store, knowledge=Knowledge(['v1'], [clause_chunk]), model=hallucinating_model)
    t2.submit({'session_id': SESSION, 'request_id': 'ask-hallucinate', 'question': '带什么？'})
    assert t2.once()
    fail_done = t2.events(SESSION, 'ask-hallucinate')[-1][1]
    assert fail_done['status'] == 'failed'
    assert fail_done['error']['code'] == 'SOURCE_VALIDATION_FAILED'
    assert fail_done['sources'] == []


def test_citation_grounding_keeps_valid_q1_q2_q3_manual_patterns(service):
    _, store, turns = service
    turns.refresh_faq(snapshot())
    docx_chunk = {
        'chunk_id': 'cabin/v1/1',
        'document_id': 'cabin',
        'version': 'v1',
        'file_name': '客舱乘务员手册.docx',
        'preview_url': 'https://files.example.com/qa/cabin.docx',
        'quote': '2.1.1.3 客舱乘务员在执勤中应携带现行有效证件，严禁擅自涂改证照内容。',
        'locator': {'format': 'docx', 'section': '2 工作标准 / 2.1 资质管理', 'clause': '2.1.1.3'},
    }
    pdf_chunk = {
        'chunk_id': 'safety/v1/3',
        'document_id': 'safety',
        'version': 'v1',
        'file_name': '客舱机组操作手册.pdf',
        'preview_url': 'https://files.example.com/qa/safety.pdf',
        'quote': '3.2.1 开关舱门前必须严格落实双人制确认与交叉核对，不得单人操作或未确认即解除滑梯预位。',
        'locator': {'format': 'pdf', 'page': 3, 'section': '3.2 舱门风险', 'clause': '3.2.1'},
    }

    def model(operation, payload, schema):
        assert operation == 'answer'
        return schema(paragraphs=[
            {
                'text': '执勤期间需携带有效证件且严禁涂改。',
                'citations': [{'chunk_id': 'cabin/v1/1', 'quote': '2.1.1.3 客舱乘务员在执勤中应携带现行有效证件，严禁擅自涂改证照内容'}],
            },
            {
                'text': '开关舱门前须双人确认，不得单人操作或未确认即解除预位。',
                'citations': [{'chunk_id': 'safety/v1/3', 'quote': '3.2.1 开关舱门前必须严格落实双人制确认与交叉核对，不得单人操作'}],
            },
        ], uncovered=['国际航线客舱机组驻外期间的每日餐补标准'])

    turns = Turns(store, knowledge=Knowledge(['v1'], [docx_chunk, pdf_chunk]), model=model)
    turns.submit(ask(question='证件、舱门操作及国际航线驻外餐补标准有哪些要求？'))
    assert turns.once()
    terminal = turns.events(SESSION, 'ask-01')[-1][1]
    assert terminal['status'] == 'partially_supported'
    assert [s['format'] for s in terminal['sources']] == ['docx', 'pdf']
    assert terminal['sources'][1]['page'] == 3
    assert terminal['uncovered'] == ['国际航线客舱机组驻外期间的每日餐补标准']
