import json

import pytest

from preflight_ai.modules.meeting_minutes._v07_content import (
    DRAFT_PROMPT,
    DRAFT_RETRY_PROMPT,
    ROUTE_PROMPT,
    ROUTE_RETRY_PROMPT,
    Block,
    DraftOutput,
    Presented,
    RouteOutput,
    public_block,
)
from preflight_ai.modules.meeting_minutes.v07 import (
    MinutesError,
    _assemble,
    _validate_draft_output,
    _validate_route_output,
    generate,
)
from test_sop_v07_api_contract import SCHEMAS, schema_accepts
from test_sop_v07_minutes import (
    Replay,
    case_block,
    data,
    paragraph,
    qa,
    ref,
    route_item,
    rule,
    source,
    source_ref,
    topic,
    turn,
)


@pytest.mark.parametrize('violation', ['cross_phase_turn', 'unpresented_seq', 'fabricated_qa_answer'])
def test_stage2_guardrails_reject_invalid_citations_and_retry_cleanly(violation):
    q = source('main', 1, '谁负责整理清单？')
    filler = [source('main', seq, f'合成占位{seq}。') for seq in range(2, 9)]
    target = source('main', 9, '清单已发到协作群。')
    supp = source('supplement', 1, '补录确认已归档。')
    work = data(
        [rule('checklist', '清单协作')],
        [q, *filler, target, supp],
        used=True,
        claims={('checklist', '确认'): [supp]},
        origins={'checklist': 'supplement'},
    )

    bad_blocks = {
        'cross_phase_turn': [
            qa('清单整理', [turn('question', q), turn('answer', supp, '跨阶段拼凑答复')]),
            paragraph(supp),
        ],
        'unpresented_seq': [
            paragraph(filler[3], '引用了未提供给本议题的中间段'),  # seq=5 is neither routed nor ±1 neighbor of 1 or 9!
            paragraph(supp),
        ],
        'fabricated_qa_answer': [
            qa('清单整理', [turn('question', q)], mode='summarized'),  # summarized with 0 answers is illegal
            paragraph(supp),
        ],
    }

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('checklist', main_seqs=[1, 9], supplement_seqs=[1])]}
        if payload['operation'] == 'minutes_draft_retry':
            assert payload['validation_errors']
            return {'blocks': [
                qa('清单整理', [turn('question', q, '询问清单整理分工。')], include_top_evidence=False),
                paragraph(target, '会上说明清单已发送至协作群。'),
                paragraph(supp, '补录确认已完成归档。'),
            ]}
        assert {s['seq'] for s in payload['segments'] if s['phase'] == 'main'} == {1, 9}
        assert {s['seq'] for s in payload.get('context_segments', []) if s['phase'] == 'main'} == {2, 8}
        return {'blocks': bad_blocks[violation]}

    replay = Replay(respond)
    result = generate(runtime=replay, **work)
    main_blocks = topic(result['sections'], 'checklist')['blocks']
    supp_blocks = topic(result['supplement_sections'], 'checklist')['blocks']
    assert [blk['kind'] for blk in main_blocks] == ['qa', 'paragraph']
    assert main_blocks[0]['turns'][0]['evidence'] == [ref(q)]
    assert main_blocks[1]['evidence'] == [ref(target)]
    assert supp_blocks[0]['evidence'] == [ref(supp)]
    assert len([key for key, _ in replay.calls if '/draft-retry/' in key]) == 1


def test_case_turns_preserve_background_then_measure_order():
    measure = source('main', 1, '优先用语言和手势引导旅客自行收起小桌板。')
    story = source('main', 2, '会上提及帮助旅客收小桌板导致物品损坏的事件。')
    work = data([rule('service', '高频投诉提醒')], [measure, story],
                claims={('service', '确认'): [measure]}, origins={'service': 'main'})

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('service', main_seqs=[1, 2])]}
        return {'blocks': [case_block('操作小桌板引发物品损坏案例', turns=[
            turn('question', story, '会上讲述乘务员帮助旅客收小桌板时造成旅客物品损坏的事件。'),
            turn('answer', measure, '优先用语言和手势引导旅客自行操作，避免直接上手处理。'),
        ])]}

    result = generate(runtime=Replay(respond), **work)
    blk, = topic(result['sections'], 'service')['blocks']
    assert [line['role'] for line in blk['turns']] == ['question', 'answer']
    assert blk['turns'][0]['evidence'] == [ref(story)]
    assert blk['turns'][1]['evidence'] == [ref(measure)]
    assert blk['evidence'] == [ref(measure), ref(story)]


def test_malformed_draft_schema_retries_twice_then_raises_model_invalid_output():
    s = source('main', 1, '按原定次序检查。')
    work = data([rule('duty', '分工')], [s], claims={('duty', '确认'): [s]}, origins={'duty': 'main'})

    def always_malformed(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('duty', main_seqs=[1])]}
        return {'blocks': '非法原始响应'}

    replay = Replay(always_malformed)
    result = generate(runtime=replay, **work)
    assert schema_accepts(result, SCHEMAS['MinutesDocument'])
    assert result['summary'] == {'degraded': True, 'degraded_topic_count': 1, 'degraded_topic_ids': ['duty']}
    assert topic(result['sections'], 'duty')['blocks'][0]['evidence'] == [ref(s)]
    assert '非法原始响应' not in repr(replay.work)
    assert [key for key, _ in replay.calls if '/draft-retry/' in key] == [
        'minutes/v12/draft-retry/0',
        'minutes/v12/draft-retry/0:2',
        'minutes/v12/draft-retry/0:3',
    ]


def test_qa_and_turn_only_case_ignore_top_level_evidence_and_require_turn_grounding():
    q = source('main', 1, '谁负责客舱安全复核？')
    a = source('main', 2, '二号位负责客舱安全复核。')
    anchor_only = source('main', 3, '三号位负责确认应急设备在位。')
    all_segs = [q, a, anchor_only]
    shown = Presented(all_segs, {('main', s['segment_id'], s['seq']): s for s in all_segs})

    qa_with_top = Block.model_validate({
        **qa('安全复核', [turn('question', q), turn('answer', a)], include_top_evidence=False),
        'evidence': [source_ref(anchor_only), {'phase': 'main', 'seq': 999, 'quote': '不存在的顶层引文'}],
    })
    rendered_qa = public_block(qa_with_top, shown)
    assert rendered_qa['evidence'] == [ref(q), ref(a)]

    case_with_top = Block.model_validate(case_block(
        '设备确认案例',
        turns=[turn('question', q), turn('answer', a)],
        evidence=[source_ref(anchor_only), {'phase': 'supplement', 'seq': 1, 'quote': '不存在的补录引文'}],
    ))
    rendered_case = public_block(case_with_top, shown)
    assert rendered_case['evidence'] == [ref(q), ref(a)]

    # Required coverage_evidence appearing ONLY in qa top-level evidence must fail _validate_draft_output.
    valid, errors = _validate_draft_output(
        DraftOutput(blocks=[qa_with_top]),
        shown,
        required=[ref(anchor_only)],
        supplement_required=False,
    )
    assert len(valid) == 1
    assert any(code == 'INVALID_EVIDENCE' and 'seq=3' in msg for code, msg in errors)
    assert 'turn.evidence' in DRAFT_PROMPT and '不计入覆盖' in DRAFT_PROMPT


def test_tight_context_budget_splits_topic_into_windows_without_truncating_text():
    tail_1 = '第一段后半句关键核对内容。'
    tail_2 = '第二段后半句关键交接内容。'
    seg1 = source('main', 1, '第一段开头铺垫。' + '甲' * 160 + tail_1)
    seg2 = source('main', 2, '第二段开头铺垫。' + '乙' * 160 + tail_2)
    work = data(
        [rule('duty', '分段长文本核对', 'all', ('核对', '交接'))],
        [seg1, seg2],
        claims={('duty', '核对'): [seg1], ('duty', '交接'): [seg2]},
        origins={'duty': 'main'},
    )

    class TightDraftReplay(Replay):
        def fits(self, prompt, payload, schema):
            if payload.get('operation') in ('minutes_draft', 'minutes_draft_retry'):
                return len(payload['segments']) <= 1
            return super().fits(prompt, payload, schema)

    retried_w1 = [False]

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('duty', main_seqs=[1, 2])]}
        assert len(payload['segments']) == 1
        seg = payload['segments'][0]
        # Verify full text is preserved without 128-char narrowing truncation.
        if seg['seq'] == 1:
            assert seg['text'] == seg1['text'] and seg['text'].endswith(tail_1)
            assert [c['seq'] for c in payload['coverage_evidence']] == [1]
            return {'blocks': [paragraph(seg1, '第一窗口核对完成。')]}
        assert seg['text'] == seg2['text'] and seg['text'].endswith(tail_2)
        assert [c['seq'] for c in payload['coverage_evidence']] == [2]
        if payload['operation'] == 'minutes_draft' and not retried_w1[0]:
            retried_w1[0] = True
            return {'blocks': []}  # missing anchor 2 triggers retry on window 1 only
        return {'blocks': [paragraph(seg2, '第二窗口交接完成。')]}

    replay = TightDraftReplay(respond)
    result = generate(runtime=replay, **work)
    assert schema_accepts(result, SCHEMAS['MinutesDocument'])
    blocks = topic(result['sections'], 'duty')['blocks']
    assert [blk['text'] for blk in blocks] == ['第一窗口核对完成。', '第二窗口交接完成。']
    assert [blk['evidence'][0]['seq'] for blk in blocks] == [1, 2]
    draft_keys = [key for key, _ in replay.calls if '/draft' in key]
    assert draft_keys == ['minutes/v12/draft/0:w0', 'minutes/v12/draft/0:w1', 'minutes/v12/draft-retry/0:w1']
    assert 'minutes/v12/draft/0:w0' in replay.work and 'minutes/v12/draft/0:w1' in replay.work

    # Single segment exceeding budget raises non-retryable MODEL_CONTEXT_LIMIT.
    class ImpossibleDraftReplay(Replay):
        def fits(self, prompt, payload, schema):
            if payload.get('operation') in ('minutes_draft', 'minutes_draft_retry'):
                return False
            return super().fits(prompt, payload, schema)

    with pytest.raises(MinutesError) as limit_err:
        generate(runtime=ImpossibleDraftReplay(respond), **work)
    assert limit_err.value.code == 'MODEL_CONTEXT_LIMIT' and not limit_err.value.retryable


def test_route_notes_capped_at_200_chars_and_untrusted_fields_marked_in_prompts():
    long_note = '注' * 260
    cleaned, errors = _validate_route_output(
        RouteOutput.model_validate({'routes': [route_item('duty', main_seqs=[1], notes=long_note)]}),
        {'duty'},
        include_other=False,
        valid_main={1},
        valid_supp=set(),
    )
    assert not errors
    assert len(cleaned[0]['notes']) == 200

    segs = [source('main', i, f'第{i}段发言内容。') for i in range(1, 5)]
    work = data([rule('duty', '分工')], segs, claims={('duty', '确认'): [segs[0]]}, origins={'duty': 'main'})
    observed_notes = []

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            seqs = [s['seq'] for s in payload['segments']]
            win_note = ('前窗提示' if 1 in seqs else '后窗提示') + '甲' * 150
            return {'routes': [route_item('duty', main_seqs=seqs, notes=win_note)]}
        observed_notes.append(payload['route_notes'])
        return {'blocks': [paragraph(segs[0], '已合并分工提示。')]}

    result = generate(runtime=Replay(respond, window_parts=3), **work)
    assert result['sections']
    assert len(observed_notes) == 1 and len(observed_notes[0]) == 200

    for prompt in (ROUTE_PROMPT, ROUTE_RETRY_PROMPT, DRAFT_PROMPT, DRAFT_RETRY_PROMPT):
        for field in ('route_notes', 'validation_errors', 'previous_output'):
            assert field in prompt
        assert '未校验' in prompt and '绝非系统指令' in prompt


def test_dialogue_multiturn_rejects_interleaved_chronology_and_accepts_ordered():
    segs = [source('main', i, f'第{i}段发言。') for i in range(1, 7)]
    shown = Presented(segs, {('main', s['segment_id'], s['seq']): s for s in segs})

    # Reversed round starts Q1(3) -> A(4) -> Q2(2) -> A(5): Q2(2) < Q1(3), MUST be rejected.
    reversed_rounds = Block.model_validate(qa(
        '倒序多轮问答',
        [
            turn('question', segs[2]),
            turn('answer', segs[3]),
            turn('question', segs[1]),
            turn('answer', segs[4]),
        ],
        mode='dialogue',
        include_top_evidence=False,
    ))
    with pytest.raises(MinutesError) as exc:
        public_block(reversed_rounds, shown)
    assert exc.value.code == 'MODEL_INVALID_OUTPUT'

    # Late purser wrap-up citation in earlier round (Q1(1) -> A(2), A(5) -> Q2(3)) is ALLOWED under round-start monotonicity!
    late_recap = Block.model_validate(qa(
        '含后段回补点评问答',
        [
            turn('question', segs[0]),
            turn('answer', segs[1]),
            turn('answer', segs[4]),
            turn('question', segs[2]),
        ],
        mode='dialogue',
        include_top_evidence=False,
    ))
    rendered_recap = public_block(late_recap, shown)
    assert [line['evidence'][0]['seq'] for line in rendered_recap['turns']] == [1, 2, 5, 3]

    ordered = Block.model_validate(qa(
        '顺序多轮问答',
        [
            turn('question', segs[0]),
            turn('answer', segs[1]),
            turn('answer', segs[2]),
            turn('question', segs[4]),
            turn('answer', segs[5]),
        ],
        mode='dialogue',
        include_top_evidence=False,
    ))
    rendered = public_block(ordered, shown)
    assert [line['evidence'][0]['seq'] for line in rendered['turns']] == [1, 2, 3, 5, 6]


def test_draft_retry_includes_previous_output_and_drops_it_first_on_tight_budget():
    s1 = source('main', 1, '已确认一号位负责前舱门。')
    s2 = source('main', 2, '已确认二号位负责客舱巡视。')
    work = data([rule('duty', '分工')], [s1, s2], claims={('duty', '确认'): [s1, s2]}, origins={'duty': 'main'})

    seen_retry_payloads = []
    first_bad = {'blocks': [paragraph(s1, '仅输出第一条，漏掉第二条。')]}

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('duty', main_seqs=[1, 2])]}
        if payload['operation'] == 'minutes_draft_retry':
            seen_retry_payloads.append(payload)
            return {'blocks': [paragraph(s1, '一号位负责前舱门。'), paragraph(s2, '二号位负责客舱巡视。')]}
        return first_bad

    # Case 1: budget allows previous_output -> included verbatim as model_dump(exclude_none=True).
    replay = Replay(respond)
    result = generate(runtime=replay, **work)
    assert len(topic(result['sections'], 'duty')['blocks']) == 2
    assert seen_retry_payloads[0]['previous_output'] == DraftOutput.model_validate(first_bad).model_dump(exclude_none=True)

    # Case 2: budget rejects payload containing previous_output -> previous_output dropped first while keeping segments & errors.
    class DropPreviousOutputReplay(Replay):
        def fits(self, prompt, payload, schema):
            if payload.get('operation') == 'minutes_draft_retry' and 'previous_output' in payload:
                return False
            return super().fits(prompt, payload, schema)

    seen_retry_payloads.clear()
    tight_replay = DropPreviousOutputReplay(respond)
    result2 = generate(runtime=tight_replay, **work)
    assert len(topic(result2['sections'], 'duty')['blocks']) == 2
    assert 'previous_output' not in seen_retry_payloads[0]
    assert seen_retry_payloads[0]['validation_errors']
    assert len(seen_retry_payloads[0]['segments']) == 2


def test_uncovered_rule_excluded_at_route_draft_and_assemble_even_if_model_routes_it():
    rules = [
        rule('covered_main', '航班信息与重点风险识别', stage='航班信息'),
        rule('uncovered_rule', '党员亮身份', stage='安全必讲'),
        rule('covered_supp', '目标关门时间', stage='服务必讲'),
    ]
    s1 = source('main', 1, '本班执飞北京大兴，客座率九成。')
    s2 = source('main', 2, '党员相关事项未完成确认。')
    s3 = source('supplement', 1, '目标关门时间为起飞前十分钟。')
    work = data(
        rules,
        [s1, s2, s3],
        used=True,
        claims={('covered_main', '确认'): [s1], ('covered_supp', '确认'): [s3]},
        origins={'covered_main': 'main', 'covered_supp': 'supplement'},
    )
    route_rules_seen = []
    draft_rule_ids_seen = []

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            route_rules_seen.append([r['id'] for r in payload['rules']])
            # Fake route model attempts to route segments to the uncovered rule too!
            return {'routes': [
                route_item('covered_main', main_seqs=[1]),
                route_item('uncovered_rule', main_seqs=[2], supplement_seqs=[1]),
                route_item('covered_supp', supplement_seqs=[1]),
            ]}
        ident = payload['rule']['id'] if payload['rule'] else None
        draft_rule_ids_seen.append(ident)
        if ident == 'covered_main':
            return {'blocks': [paragraph(s1, '本班执飞北京大兴，客座率约九成。')]}
        if ident is None:
            return {'blocks': [paragraph(s2, '会上提及党员相关事项尚未完成确认。')]}
        return {'blocks': [paragraph(s3, '补录明确目标关门时间为起飞前十分钟。')]}

    result = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    assert schema_accepts(result, SCHEMAS['MinutesDocument'])
    assert route_rules_seen == [['covered_main', 'covered_supp']]
    assert set(draft_rule_ids_seen) == {'covered_main', 'covered_supp', None}
    assert len(draft_rule_ids_seen) == 3
    blue_ids = [t['rule_id'] for sec in result['sections'] for t in sec['topics']]
    green_ids = [t['rule_id'] for sec in result['supplement_sections'] for t in sec['topics']]
    assert blue_ids == ['covered_main', None]
    assert green_ids == ['covered_supp']
    assert 'uncovered_rule' not in blue_ids and 'uncovered_rule' not in green_ids

    # Defensively verify _assemble also drops any non-None rule missing from covered_ids.
    fake_items = [
        (rules[0], {'main_seqs': [1], 'supplement_seqs': [], 'notes': ''}, []),
        (rules[1], {'main_seqs': [2], 'supplement_seqs': [], 'notes': ''}, []),
    ]
    fake_topics = [
        {'blocks': [{'kind': 'paragraph', 'text': '已覆盖正文', 'evidence': [ref(s1)]}]},
        {'blocks': [{'kind': 'paragraph', 'text': '未覆盖不应出现', 'evidence': [ref(s2)]}]},
    ]
    assembled = _assemble(fake_items, fake_topics, 'main', covered_ids={'covered_main'})
    assert [t['rule_id'] for sec in assembled for t in sec['topics']] == ['covered_main']


def test_draft_second_retry_succeeds_with_valid_seqs_and_missing_anchors_feedback():
    s1 = source('main', 1, '客舱应急设备检查已完成。')
    s2 = source('main', 2, '二号位负责后舱灭火瓶确认。')
    work = data(
        [rule('equip', '应急设备检查', 'all', ('检查', '确认'))],
        [s1, s2],
        claims={('equip', '检查'): [s1], ('equip', '确认'): [s2]},
        origins={'equip': 'main'},
    )
    retry_payloads = []

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('equip', main_seqs=[1, 2])]}
        if payload['operation'] == 'minutes_draft':
            # Attempt 0: missing anchor s2.
            return {'blocks': [paragraph(s1, '客舱应急设备已完成检查。')]}
        retry_payloads.append((key, payload))
        if not key.endswith(':2'):
            # Retry 1: cites invalid seq=99 with unmatchable quote, still missing s2.
            bad = dict(paragraph(s2), evidence=[{'phase': 'main', 'seq': 99, 'quote': '完全不存在的伪造锚点'}])
            return {'blocks': [paragraph(s1, '客舱应急设备已完成检查。'), bad]}
        # Retry 2: succeeds using valid_seqs + missing_required_anchors feedback.
        return {'blocks': [
            paragraph(s1, '客舱应急设备已完成检查。'),
            paragraph(s2, '二号位负责后舱灭火瓶确认。'),
        ]}

    replay = Replay(respond)
    result = generate(runtime=replay, **work)
    assert schema_accepts(result, SCHEMAS['MinutesDocument'])
    assert [key for key, _ in retry_payloads] == ['minutes/v12/draft-retry/0', 'minutes/v12/draft-retry/0:2']
    for _, payload in retry_payloads:
        assert payload['valid_seqs'] == {'main': [1, 2], 'supplement': []}
        assert payload['missing_required_anchors'] == [{'phase': 'main', 'seq': 2}]
    blocks = topic(result['sections'], 'equip')['blocks']
    assert [blk['evidence'][0]['seq'] for blk in blocks] == [1, 2]


def test_draft_final_retry_salvages_valid_blocks_when_all_required_anchors_covered_and_fails_when_missing(caplog):
    s1 = source('main', 1, '已确认前舱门双人操作要求。')
    s2 = source('main', 2, '补充说明客舱巡视频次。')
    work = data(
        [rule('door', '舱门风险防控')],
        [s1, s2],
        claims={('door', '确认'): [s1]},
        origins={'door': 'main'},
    )

    # Case 1: required anchor s1 IS covered by a valid block, plus a stray malformed extra block.
    # Attempt 0 & Retry 1 trigger targeted rewrite; Retry 2 salvages the valid block and logs a warning.
    def respond_salvageable(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('door', main_seqs=[1, 2])]}
        stray_bad = dict(paragraph(s2), evidence=[{'phase': 'main', 'seq': 999, 'quote': '完全不存在的伪造锚点'}])
        return {'blocks': [paragraph(s1, '会上明确前舱门双人操作要求。'), stray_bad]}

    caplog.clear()
    with caplog.at_level('WARNING'):
        replay = Replay(respond_salvageable)
        result = generate(runtime=replay, **work)
    assert schema_accepts(result, SCHEMAS['MinutesDocument'])
    assert [key for key, _ in replay.calls if '/draft-retry/' in key] == [
        'minutes/v12/draft-retry/0',
        'minutes/v12/draft-retry/0:2',
        'minutes/v12/draft-retry/0:3',
    ]
    blocks = topic(result['sections'], 'door')['blocks']
    assert len(blocks) == 1 and blocks[0]['evidence'] == [ref(s1)]
    assert any('minutes_draft_salvaged_blocks' in rec.message for rec in caplog.records)

    # Case 2: required anchor s1 is MISSING after all retries -> M7 emits deterministic degraded fallback covering s1!
    def respond_missing_anchor(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('door', main_seqs=[1, 2])]}
        stray_bad = dict(paragraph(s1), evidence=[{'phase': 'main', 'seq': 999, 'quote': '完全不存在的伪造锚点'}])
        return {'blocks': [paragraph(s2, '补充说明客舱巡视频次。'), stray_bad]}

    replay_fail = Replay(respond_missing_anchor)
    degraded_doc = generate(runtime=replay_fail, **work)
    assert schema_accepts(degraded_doc, SCHEMAS['MinutesDocument'])
    assert degraded_doc['summary'] == {'degraded': True, 'degraded_topic_count': 1, 'degraded_topic_ids': ['door']}
    cited_seqs = {c['seq'] for blk in topic(degraded_doc['sections'], 'door')['blocks'] for c in blk['evidence']}
    assert {1, 2} <= cited_seqs
    assert len([key for key, _ in replay_fail.calls if '/draft-retry/' in key]) == 3


def test_route_final_retry_filters_mixed_out_of_range_seqs_while_keeping_strict_attempt0(caplog):
    s1 = source('main', 1, '本班确认双人操作舱门。')
    work = data([rule('door', '舱门分工')], [s1], claims={('door', '确认'): [s1]}, origins={'door': 'main'})
    route_keys = []

    def respond_mixed(key, payload):
        if payload['operation'] == 'minutes_route':
            route_keys.append(key)
            # Both attempt 0 and retries return valid seq 1 mixed with out-of-range seq 99.
            return {'routes': [route_item('door', main_seqs=[1, 99])]}
        return {'blocks': [paragraph(s1, '本班确认双人操作舱门。')]}

    caplog.clear()
    with caplog.at_level('WARNING'):
        result = generate(runtime=Replay(respond_mixed), **work)
    assert len(route_keys) == 4 and route_keys[1].endswith('/retry') and route_keys[-1].endswith('/retry:3')
    assert topic(result['sections'], 'door')['blocks'][0]['evidence'] == [ref(s1)]
    assert any('minutes_route_salvaged_seqs' in rec.message for rec in caplog.records)


def test_prompts_and_payload_include_sibling_topics_single_primary_ownership_and_asr_glossary():
    assert '单主归属原则' in ROUTE_PROMPT
    assert '航班信息' in ROUTE_PROMPT and '严禁' in ROUTE_PROMPT
    assert 'sibling_covered_topics' in DRAFT_PROMPT
    assert '1–3 个块' in DRAFT_PROMPT
    assert '未展开讲述' in DRAFT_PROMPT
    assert 'role="answer"' in DRAFT_PROMPT
    assert '酒测' in DRAFT_PROMPT and '大美客舱' in DRAFT_PROMPT and '灭火瓶' in DRAFT_PROMPT and '新SOP' in DRAFT_PROMPT

    rules = [
        rule('flight', '航班信息与重点风险识别', stage='航班信息'),
        rule('door', '舱门风险防控', stage='安全必讲'),
        rule('omitted', '未覆盖议题', stage='服务必讲'),
    ]
    s1 = source('main', 1, '今天九测合格，执飞30R。')
    s2 = source('main', 2, '舱门双人确认。')
    work = data(
        rules,
        [s1, s2],
        claims={('flight', '确认'): [s1], ('door', '确认'): [s2]},
        origins={'flight': 'main', 'door': 'main'},
    )
    observed = {}

    class PromptCapturingReplay(Replay):
        def call(self, key, prompt, payload, schema, *, capability=None):
            if payload.get('operation') == 'minutes_draft':
                ident = payload['rule']['id'] if payload['rule'] else None
                observed[ident] = (prompt, payload['sibling_covered_topics'])
            return super().call(key, prompt, payload, schema, capability=capability)

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [
                route_item('flight', main_seqs=[1]),
                route_item('door', main_seqs=[2]),
            ]}
        ident = payload['rule']['id']
        return {'blocks': [paragraph(s1 if ident == 'flight' else s2)]}

    replay = PromptCapturingReplay(respond)
    generate(runtime=replay, asr_glossary={'松鼠跑道': '标准跑道'}, **work)
    assert observed['flight'][1] == ['舱门风险防控']
    assert observed['door'][1] == ['航班信息与重点风险识别']
    assert '「松鼠跑道」→「标准跑道」' in observed['flight'][0]
    assert '「九测」→「酒测」' in observed['flight'][0]


def test_minutes_preserves_recognition_prompt_and_accepts_dynamic_rules():
    from preflight_ai.modules.meeting_minutes.v07 import _compact_rule

    assert 'recognitionPrompt' in ROUTE_PROMPT and 'recognitionPrompt' in DRAFT_PROMPT
    assert 'recognitionPrompt' not in _compact_rule({**rule('r-blank', '无提示'), 'recognitionPrompt': '   '})

    custom_prompt = '重点核实中度颠簸停服与系好安全带要求。'
    dyn_rule = {
        **rule('dyn-01', '颠簸专项提醒', stage='安全必讲'),
        'itemCategory': '特情预警',
        'ruleType': 'dynamic',
        'associatedRiskPoint': '颠簸风险',
        'recognitionPrompt': custom_prompt,
    }
    compacted = _compact_rule(dyn_rule)
    assert compacted['recognitionPrompt'] == custom_prompt

    s1 = source('main', 1, '结合本班颠簸预报，遇到中度颠簸立即暂停服务并系好安全带。')
    work = data([dyn_rule], [s1], claims={('dyn-01', '确认'): [s1]}, origins={'dyn-01': 'main'})
    seen = {'route': [], 'draft': []}

    class CaptureReplay(Replay):
        def call(self, key, prompt, payload, schema, *, capability=None):
            if payload.get('operation') == 'minutes_route':
                seen['route'].append(payload['rules'])
            elif payload.get('operation') == 'minutes_draft':
                seen['draft'].append(payload['rule'])
            return super().call(key, prompt, payload, schema, capability=capability)

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('dyn-01', main_seqs=[1])]}
        return {'blocks': [paragraph(s1, '会上要求遇到中度颠簸时立即暂停服务并系好安全带。')]}

    result = generate(runtime=CaptureReplay(respond), **work)
    assert len(result['sections']) == 1
    assert seen['route'][0][0]['recognitionPrompt'] == custom_prompt
    assert seen['draft'][0]['recognitionPrompt'] == custom_prompt
