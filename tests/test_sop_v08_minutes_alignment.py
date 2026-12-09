import pytest

from preflight_ai.modules.meeting_minutes.v07 import MinutesError, generate
from test_sop_v07_api_contract import SCHEMAS, schema_accepts
from test_sop_v07_minutes import (
    Replay,
    case_block,
    coverage,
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


def test_rule_not_in_main_omitted_releases_supplement_only_when_final_coverage_cites_supplement():
    rules = [rule('service', '服务投诉交接')]
    main = source('main', 1, '客舱内今次检查的是备用电池。')
    actual = source('supplement', 1, '本班餐食投诉由二号位跟进。')

    # M1: Rule covered in main_baseline whose final_coverage cites supplement evidence MUST release supplement!
    work_with_supp = data(rules, [main, actual], used=True,
                          claims={('service', '确认'): [actual]}, origins={'service': 'supplement'})
    work_with_supp['main_baseline'] = coverage(rules, 1, scope='main', claims={('service', '确认'): [main]},
                                               origins={'service': 'main'})

    def respond_with_supp(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('service', main_seqs=[1], supplement_seqs=[1])]}
        assert payload['supplement_required'] is True
        assert {(seg['phase'], seg['seq']) for seg in payload['segments']} == {('main', 1), ('supplement', 1)}
        return {'blocks': [
            paragraph(main, '主会围绕备用电池检查情况进行了说明。'),
            paragraph(actual, '补录明确本班餐食投诉由二号位跟进。'),
        ]}

    doc_supp = generate(runtime=Replay(respond_with_supp), align_final_evidence=True, **work_with_supp)
    assert schema_accepts(doc_supp, SCHEMAS['MinutesDocument'])
    assert topic(doc_supp['sections'], 'service')['blocks'][0]['evidence'] == [ref(main)]
    assert topic(doc_supp['supplement_sections'], 'service')['blocks'][0]['evidence'] == [ref(actual)]

    # Rule covered in main_baseline whose final_coverage cites ONLY main evidence NEVER enters supplement_sections!
    work_main_only = data(rules, [main, actual], used=True,
                          claims={('service', '确认'): [main]}, origins={'service': 'main'})
    work_main_only['main_baseline'] = coverage(rules, 1, scope='main', claims={('service', '确认'): [main]},
                                               origins={'service': 'main'})

    def respond_main_only(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('service', main_seqs=[1], supplement_seqs=[1])]}
        assert payload['supplement_required'] is False
        assert [seg['phase'] for seg in payload['segments']] == ['main']
        return {'blocks': [paragraph(main, '主会围绕备用电池检查情况进行了说明。')]}

    document = generate(runtime=Replay(respond_main_only), align_final_evidence=True, **work_main_only)
    assert schema_accepts(document, SCHEMAS['MinutesDocument'])
    assert document['supplement_sections'] == []
    block, = topic(document['sections'], 'service')['blocks']
    assert '餐食投诉' not in block['text']
    assert block['evidence'] == [ref(main)]


def test_main_omitted_rule_corrected_as_main_covered_goes_only_to_blue_sections():
    rules = [rule('door', '舱门风险防控')]
    main = source('main', 1, '开门前先联系并完成确认，双人在位后再操作。')
    supp = source('supplement', 1, '补录再次强调开门前双人确认。')
    work = data(rules, [main, supp], used=True,
                claims={('door', '确认'): [main]}, origins={'door': 'main'})
    # main_baseline omitted 'door', but independent final review corrected it as covered_by='main'!
    assert work['main_baseline']['omitted_rule_ids'] == ['door']

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('door', main_seqs=[1], supplement_seqs=[1])]}
        assert payload['supplement_required'] is False
        assert [seg['phase'] for seg in payload['segments']] == ['main']
        return {'blocks': [paragraph(main, '会上重申舱门双人制，要求开门前先联系确认、双人在位后再操作。')]}

    document = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    assert schema_accepts(document, SCHEMAS['MinutesDocument'])
    assert document['supplement_sections'] == []
    block, = topic(document['sections'], 'door')['blocks']
    assert block['evidence'] == [ref(main)]


def test_main_omitted_rule_covered_by_supplement_goes_to_green_supplement_sections():
    rules = [rule('service', '服务投诉交接')]
    supp = source('supplement', 1, '本班餐食投诉由二号位跟进处理。')
    work = data(rules, [supp], used=True,
                claims={('service', '确认'): [supp]}, origins={'service': 'supplement'})
    assert work['main_baseline']['omitted_rule_ids'] == ['service']

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            # Even if Stage 1 returns empty routes, coverage_anchors automatically route the supplement anchor!
            return {'routes': []}
        assert payload['supplement_required'] is True
        assert [(seg['phase'], seg['seq']) for seg in payload['segments']] == [('supplement', 1)]
        return {'blocks': [paragraph(supp, '补录明确本班餐食投诉由二号位跟进处理。')]}

    document = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    assert schema_accepts(document, SCHEMAS['MinutesDocument'])
    assert document['sections'] == []
    block, = topic(document['supplement_sections'], 'service')['blocks']
    assert block['text'] == '补录明确本班餐食投诉由二号位跟进处理。'
    assert block['evidence'] == [ref(supp)]


def test_uncovered_rule_is_strictly_excluded_from_blue_and_green_sections():
    main = source('main', 1, '到站后请联系地服协助轮椅旅客。')
    work = data([rule('people', '特殊旅客交接')], [main])
    drafted = []

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            # Uncovered rules are never passed into Stage 1 rules.
            assert payload['rules'] == []
            # Even if a fake route model tries to emit the uncovered rule, it is strictly excluded.
            return {'routes': [route_item('people', main_seqs=[1])]}
        drafted.append(payload['rule'])
        return {'blocks': [paragraph(main, '会上提醒到站后联系地服协助轮椅旅客。')]}

    document = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    assert schema_accepts(document, SCHEMAS['MinutesDocument'])
    # Uncovered rule itself is strictly excluded; its main segment reclaims into __other__ (rule_id=None)
    # consistently with pre_route, while supplement_sections stays empty.
    blue_rule_ids = [t['rule_id'] for sec in document['sections'] for t in sec['topics']]
    assert 'people' not in blue_rule_ids
    assert blue_rule_ids == [None]
    assert document['supplement_sections'] == []
    assert drafted == [None]


@pytest.mark.parametrize('recovers_on_retry', [True, False])
def test_missing_required_anchor_triggers_retry_and_never_falls_back_to_literal_excerpt(recovers_on_retry):
    main = source('main', 1, '起飞前请查验移动终端电量。')
    work = data([rule('check', '移动终端查验')], [main],
                claims={('check', '确认'): [main]}, origins={'check': 'main'})

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': []}
        if payload['operation'] == 'minutes_draft_retry':
            assert any('seq=1' in err for err in payload['validation_errors'])
            assert payload['valid_seqs'] == {'main': [1], 'supplement': []}
            assert payload['missing_required_anchors'] == [{'phase': 'main', 'seq': 1}]
            return {'blocks': [paragraph(main, '会上要求起飞前查验移动终端电量。')]} if recovers_on_retry else {'blocks': []}
        return {'blocks': []}

    replay = Replay(respond)
    document = generate(runtime=replay, align_final_evidence=True, **work)
    assert schema_accepts(document, SCHEMAS['MinutesDocument'])
    block, = topic(document['sections'], 'check')['blocks']
    assert '原文摘录：' not in block['text'] and '主会发言摘录' not in block['text']
    assert block['evidence'] == [ref(main)]
    if recovers_on_retry:
        assert block['text'] == '会上要求起飞前查验移动终端电量。'
        assert 'summary' not in document
    else:
        assert document['summary'] == {'degraded': True, 'degraded_topic_count': 1, 'degraded_topic_ids': ['check']}
    assert len([key for key, _ in replay.calls if '/draft-retry/' in key]) == (1 if recovers_on_retry else 3)


def test_supplement_block_rejected_when_supplement_required_is_false():
    main = source('main', 1, '已核对舱门分工。')
    supp = source('supplement', 1, '重复说明舱门分工。')
    work = data([rule('door', '舱门分工')], [main, supp], used=True,
                claims={('door', '确认'): [main]}, origins={'door': 'main'})

    # When only an illegal supplement block is emitted (required main anchor missing), retries exhaust and M7
    # emits a deterministic degraded main paragraph while keeping supplement_sections strictly empty!
    def respond_only_supp(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('door', main_seqs=[1], supplement_seqs=[1])]}
        return {'blocks': [paragraph(supp, '补录重复说明。')]}

    replay = Replay(respond_only_supp)
    degraded_doc = generate(runtime=replay, align_final_evidence=True, **work)
    assert schema_accepts(degraded_doc, SCHEMAS['MinutesDocument'])
    assert degraded_doc['supplement_sections'] == []
    assert topic(degraded_doc['sections'], 'door')['blocks'][0]['evidence'] == [ref(main)]
    assert degraded_doc['summary'] == {'degraded': True, 'degraded_topic_count': 1, 'degraded_topic_ids': ['door']}
    assert len([key for key, _ in replay.calls if '/draft-retry/' in key]) == 3

    # When valid main blocks cover 100% of required anchors alongside a stray supplement block,
    # earlier retries still request clean rewrite, and final retry 3 salvages only the valid main block.
    def respond_mixed(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('door', main_seqs=[1], supplement_seqs=[1])]}
        return {'blocks': [
            paragraph(main, '会上核对舱门分工。'),
            paragraph(supp, '补录重复说明。'),
        ]}

    mixed_replay = Replay(respond_mixed)
    document = generate(runtime=mixed_replay, align_final_evidence=True, **work)
    assert document['supplement_sections'] == []
    assert topic(document['sections'], 'door')['blocks'][0]['evidence'] == [ref(main)]
    assert len([key for key, _ in mixed_replay.calls if '/draft-retry/' in key]) == 3


def test_all_mode_partial_main_plus_supplement_anchors_must_both_be_covered():
    rules = [rule('equip', '装备交接', 'all', ('清单', '交接'))]
    s_main = source('main', 1, '已完成清单核对。')
    s_supp = source('supplement', 1, '补充确认装备已完成交接。')
    work = data(
        rules, [s_main, s_supp], used=True,
        claims={('equip', '清单'): [s_main], ('equip', '交接'): [s_supp]},
        origins={'equip': 'supplement'},
    )

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': []}
        if payload['operation'] == 'minutes_draft_retry':
            return {'blocks': [
                paragraph(s_main, '主会已完成清单核对。'),
                paragraph(s_supp, '补录确认装备已完成交接。'),
            ]}
        # First attempt forgets the main anchor!
        return {'blocks': [paragraph(s_supp, '补录确认装备已完成交接。')]}

    replay = Replay(respond)
    document = generate(runtime=replay, align_final_evidence=True, **work)
    assert schema_accepts(document, SCHEMAS['MinutesDocument'])
    assert topic(document['sections'], 'equip')['blocks'][0]['evidence'] == [ref(s_main)]
    assert topic(document['supplement_sections'], 'equip')['blocks'][0]['evidence'] == [ref(s_supp)]
    assert len([key for key, _ in replay.calls if '/draft-retry/' in key]) == 1


def test_openapi_schema_compliance_across_all_block_kinds():
    rules = [
        rule('review', '抽查提问岗位职责', stage='安全必讲'),
        rule('lithium', '锂电池风险管控', stage='安全必讲'),
        rule('handover', '补讲项', stage='服务必讲'),
    ]
    segs = [
        source('main', 1, '请大家复习今天的安全职责。', speaker='leader'),
        source('main', 2, '组员复述舱门操作分工和应急撤离区域。', speaker='crew-1'),
        source('main', 3, '全航程牢记分工落实安全职责。', speaker='leader'),
        source('main', 4, '充电宝和电子烟发现使用要及时劝阻。'),
        source('main', 5, '某航班电子设备巡航时冒烟，乘务组迅速控制。'),
        source('main', 6, '遇火情成立三人灭火小组并做好报告。'),
        source('main', 7, '散会后请关闭协作室电源。'),
        source('supplement', 1, '补录强调夜航轻声操作。'),
    ]
    work = data(
        rules, segs, used=True,
        claims={
            ('review', '确认'): [segs[1]],
            ('lithium', '确认'): [segs[3]],
            ('handover', '确认'): [segs[7]],
        },
        origins={'review': 'main', 'lithium': 'main', 'handover': 'supplement'},
    )

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [
                route_item('review', main_seqs=[1, 2, 3]),
                route_item('lithium', main_seqs=[4, 5, 6]),
                route_item('handover', supplement_seqs=[1]),
                route_item(None, main_seqs=[7]),
            ]}
        ident = payload['rule']['id'] if payload['rule'] else None
        if ident == 'review':
            return {'blocks': [qa('岗位职责复习', [
                turn('question', segs[0], '共同复习当天的安全职责。'),
                turn('answer', segs[1], '组员分别复述舱门操作分工及应急撤离区域。'),
                turn('question', segs[2], '要求全航程牢记责任区域并按分工落实。'),
            ], mode='dialogue', include_top_evidence=False)]}
        if ident == 'lithium':
            return {'blocks': [
                paragraph(segs[3], '会上围绕充电宝、电子烟开展风险提醒，要求及时劝阻。'),
                case_block('电子设备冒烟案例', turns=[
                    turn('question', segs[4], '某航班巡航阶段旅客电子设备冒烟，乘务组迅速控制。'),
                    turn('answer', segs[5], '发生火情立即成立三人灭火小组并及时报告。'),
                ]),
            ]}
        if ident == 'handover':
            return {'blocks': [paragraph(segs[7], '补录要求夜航期间轻声操作设备。')]}
        return {'blocks': [paragraph(segs[6], '散会后及时关闭协作室电源。')]}

    document = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    assert schema_accepts(document, SCHEMAS['MinutesDocument'])
    assert '原文摘录：' not in str(document)
    assert '主会发言摘录' not in str(document)


def test_pure_supplement_rule_never_leaks_stray_main_routes_into_blue_sections():
    rules = [rule('docs', '证照、手册、登机牌及物品确认')]
    main_seg = source('main', 1, '护照由本人妥善保管，注意携带。')
    supp_seg = source('supplement', 1, '补录核对电子证照有效期、手册及登机牌均确认正常。')
    work = data(
        rules, [main_seg, supp_seg], used=True,
        claims={('docs', '确认'): [supp_seg]}, origins={'docs': 'supplement'},
    )
    assert work['main_baseline']['omitted_rule_ids'] == ['docs']

    seen_drafts = []

    def respond(key, payload):
        if payload['operation'] == 'minutes_route':
            return {'routes': [route_item('docs', main_seqs=[1], supplement_seqs=[1])]}
        seen_drafts.append(payload)
        assert payload['routed_seqs'] == {'main': [], 'supplement': [1]}
        assert [seg['phase'] for seg in payload['segments']] == ['supplement']
        return {'blocks': [paragraph(supp_seg, '补录确认电子证照有效期、手册及登机牌正常。')]}

    document = generate(runtime=Replay(respond), align_final_evidence=True, **work)
    assert schema_accepts(document, SCHEMAS['MinutesDocument'])
    assert document['sections'] == []
    assert topic(document['supplement_sections'], 'docs')['blocks'][0]['evidence'] == [ref(supp_seg)]
    assert len(seen_drafts) == 1
