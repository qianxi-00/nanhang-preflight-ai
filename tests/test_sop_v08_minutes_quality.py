import pytest

from preflight_ai.modules.meeting_minutes.v07 import MinutesError, generate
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
        assert {s['seq'] for s in payload['segments'] if s['phase'] == 'main'} == {1, 2, 8, 9}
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


def test_malformed_draft_schema_retries_once_then_raises_model_invalid_output():
    s = source('main', 1, '按原定次序检查。')
    work = data([rule('duty', '分工')], [s], claims={('duty', '确认'): [s]}, origins={'duty': 'main'})

    def always_malformed(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('duty', main_seqs=[1])]}
        return {'blocks': '非法原始响应'}

    replay = Replay(always_malformed)
    with pytest.raises(MinutesError) as exc:
        generate(runtime=replay, **work)
    assert exc.value.code == 'MODEL_INVALID_OUTPUT' and exc.value.retryable is True
    assert '非法原始响应' not in repr(replay.work)
    assert len([key for key, _ in replay.calls if '/draft-retry/' in key]) == 1
