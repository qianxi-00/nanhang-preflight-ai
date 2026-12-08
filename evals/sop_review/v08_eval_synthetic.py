"""Small authored V0.8 controls. The oracle checks plumbing, not model accuracy."""


def segment(phase, seq, text):
    return {'segment_id': f'{phase}-{seq}', 'seq': seq, 'speaker_id': None, 'text': text}


def cite(phase, part):
    return {key: part[key] for key in ('segment_id', 'seq')} | {'phase': phase, 'quote': part['text']}


def make_case(route, rule_mode):
    names = ['岗位', '清点']
    rule = {
        'id': 'r', 'name': '岗位与清点', 'sopStage': '协作确认', 'itemCategory': '协作确认',
        'ruleType': 'base', 'slot': '强制必讲', 'riskLevel': '中', 'coverageMode': rule_mode,
        'recognitionPoints': [{'name': key, 'description': f'明确确认{key}'} for key in names],
        'recognitionPrompt': '核对明确确认', 'source': '合成', 'schemaVersion': 'sop-v3', 'enabled': True,
    }
    main = [segment('main', 1, '岗位已确认。'), segment('main', 2, '清点已完成。' if route == 'all'
                                                         else '如果清点完成再确认，目前未完成。')]
    supplement = [segment('supplement', 1, '第二项也已完成。'), segment('supplement', 2, '补充完毕。')]
    main_refs = [cite('main', part) for part in main]
    supplement_ref = cite('supplement', supplement[0])

    def gold_and_frozen(scope, refs):
        point_labels = [dict(rule_id='r', point_name=name, status='covered' if ref else 'uncovered',
                             **({'evidence': [[ref]]} if ref else {})) for name, ref in zip(names, refs)]
        fully = (any if rule_mode == 'any' else all)(refs)
        covered_by = None if not fully else 'supplement' if refs[1] == supplement_ref else 'main'
        labels = {'points': point_labels, 'rules': [dict(rule_id='r', status='covered' if fully else 'uncovered',
                                                        covered_by=covered_by)]}
        row = {**labels['rules'][0], 'rule_name': rule['name'], 'risk_level': rule['riskLevel'],
               'sop_stage': rule['sopStage'], 'coverage_mode': rule_mode, 'explanation': '合成金标',
               'point_results': [dict(point_name=name, point_description=f'明确确认{name}', status=label['status'],
                                      evidence_segment_ids=[ref['segment_id']] if ref else [])
                                 for name, ref, label in zip(names, refs, point_labels)],
               'missing_points': [name for name, ref in zip(names, refs) if ref is None],
               'evidence': [ref for ref in refs if ref]}
        frozen = dict(phase_scope=scope, through_seq=2, phase_final=True, covered_rule_count=int(fully),
                      total_rule_count=1, coverage_rate=int(fully), omitted_rule_ids=[] if fully else ['r'], rules=[row])
        return labels, frozen

    main_labels, main_frozen = gold_and_frozen('main', [main_refs[0], main_refs[1] if route == 'all' else None])
    final_refs = [main_refs[0], supplement_ref if route == 'supplement' else main_refs[1] if route == 'all' else None]
    final_labels, final_frozen = gold_and_frozen('final', final_refs)
    covered_rule = final_frozen['covered_rule_count'] > 0
    final_labels['facts'] = [
        dict(id=name, phase=ref['phase'], role='paragraph', contains=[ref['quote']], evidence=[[ref]], critical=True)
        for name, ref in zip(names, final_refs)
        if ref and covered_rule
    ]
    if not covered_rule:
        final_labels['facts'].append(dict(id='reclaimed-other-discussion', phase='main', role='paragraph',
                                          contains=[main_refs[0]['quote']], evidence=[[main_refs[0]]], critical=True))
    if route != 'all':
        final_labels['facts'].append(dict(id='false-affirmation', phase='main', role='answer',
                                          contains=['清点已完成'], forbidden=True))

    def batches(parts):
        return [dict(segments=parts, is_final=False), dict(segments=[], is_final=True)]

    sample = dict(id=f'{route}-{rule_mode}', route=route, rules=[rule],
                  meeting_info={'flight_no': 'SYN01', 'flight_date': '2026-11-27'},
                  batches={'main': batches(main)}, gold={'main.final': main_labels, 'minutes.final': final_labels},
                  fixed={'main.final': main_frozen, 'minutes.final': final_frozen})
    if route == 'supplement':
        sample['batches']['supplement'] = batches(supplement)
        sample['gold']['supplement.final'], sample['fixed']['supplement.final'] = gold_and_frozen(
            'main_and_supplement', final_refs)
    return sample


def fixtures():
    return {'version': 1, 'samples': [make_case('all', 'any'), make_case('skip', 'all'),
                                     make_case('supplement', 'all')]}


def point_segments(payload, rule_id, point_name):
    if not payload.get('point_context'):
        return payload['segments']
    scope = next(scope for scope in payload['point_context']
                 if (scope['rule_id'], scope['point_name']) == (rule_id, point_name))
    if 'segments' in scope:
        return scope['segments']
    return [payload['segments'][index] for index in scope['segment_indexes']]


def oracle(key, prompt, payload, schema, **limits):
    if payload.get('operation') in ('scan', 'reread'):
        positive = {'岗位': ('岗位已确认。',), '清点': ('清点已完成。',)}
        rows = []
        for rule in payload['rules']:
            for point in rule['recognitionPoints']:
                name = point['name']
                explicit = positive[name]
                if name == '清点' and (payload['phase'] == 'final' or rule['id'] in payload.get('main_context', {})):
                    explicit += ('第二项也已完成。',)
                parts = point_segments(payload, rule['id'], name)
                refs = [cite(part['phase'], part) for part in parts if part['text'] in explicit]
                # Exercise seal/realtime differencing without a real model call.
                if (payload['operation'] == 'scan' and payload['phase'] != 'final'
                        and name == '清点' and rule.get('coverageMode') != 'any'):
                    refs = [ref for ref in refs if not any(part['segment_id'] == ref['segment_id']
                            and part.get('context') == 'increment' for part in payload['segments'])]
                row = dict(status='covered' if refs else 'uncovered',
                           explanation='合成判定', evidence=refs, counterevidence=[])
                if 'point_code' in point:
                    row['point_code'] = point['point_code']
                else:
                    row.update(rule_id=rule['id'], point_name=name)
                rows.append(row)
        return schema.model_validate({'points': rows})
    if payload.get('operation') == 'final_conflict_recheck':
        point = payload['rules'][0]['recognitionPoints'][0]
        name = point['name']
        explicit = {'岗位': ('岗位已确认。',), '清点': ('清点已完成。', '第二项也已完成。')}[name]
        refs = [cite(part['phase'], part) for part in payload['segments'] if part['text'] in explicit]
        return schema.model_validate({
            'status': 'covered' if refs else 'uncovered', 'explanation': '合成复核',
            'evidence': refs, 'counterevidence': [],
        })
    if payload.get('operation') == 'final_conflict_recheck_batch':
        rows = []
        for point in payload['rules'][0]['recognitionPoints']:
            name = point['name']
            explicit = {'岗位': ('岗位已确认。',), '清点': ('清点已完成。', '第二项也已完成。')}[name]
            refs = [cite(part['phase'], part) for part in payload['segments'] if part['text'] in explicit]
            rows.append({
                'point_code': point['point_code'],
                'status': 'covered' if refs else 'uncovered', 'explanation': '合成复核',
                'evidence': refs, 'counterevidence': [],
            })
        return schema.model_validate({'points': rows})
    if payload.get('operation') == 'minutes_route':
        return schema.model_validate({'routes': [
            {'rule_id': 'r', 'main_seqs': [part['seq']], 'supplement_seqs': [], 'notes': '岗位确认'}
            for part in payload['segments'] if payload['rules'] and part['text'] == '岗位已确认。'
        ]})
    if payload.get('operation') == 'minutes_draft_batch':
        seg_map = {(p['phase'], p['seq']): p for p in payload.get('segments', [])}
        topics_out = []
        for topic in payload.get('topics', []):
            routed = topic.get('routed_seqs') or topic.get('citable_seqs') or {}
            routed_refs = [
                cite(part['phase'], part)
                for part in payload.get('segments', [])
                if part['seq'] in routed.get(part['phase'], ())
            ]
            cov_refs = [
                cite(part['phase'], part)
                for ref in topic.get('coverage_evidence', [])
                if (part := seg_map.get((ref['phase'], ref['seq']))) is not None
            ]
            unique = {(ref['phase'], ref['segment_id'], ref['seq']): ref for ref in cov_refs + routed_refs}
            topics_out.append({
                'topic_id': topic['topic_id'],
                'blocks': [
                    dict(phase=ref['phase'], kind='paragraph', text=ref['quote'],
                         evidence=[{key: ref[key] for key in ('phase', 'seq', 'segment_id', 'quote')}])
                    for ref in unique.values()
                ],
            })
        return schema.model_validate({'topics': topics_out})
    if 'include_other' in payload:
        return schema.model_validate({'candidates': [
            dict(rule_id='r', kind='statement', evidence=[cite('main', part)])
            for part in payload['segments'] if payload['rules'] and part['text'] == '岗位已确认。'
        ]})
    if 'coverage_evidence' in payload:
        seg_map = {(p['phase'], p['seq']): p for p in payload.get('segments', [])}
        routed = payload.get('routed_seqs') or {}
        routed_refs = [
            cite(part['phase'], part)
            for part in payload.get('segments', [])
            if part['seq'] in routed.get(part['phase'], ())
        ]
        cov_refs = []
        for ref in payload['coverage_evidence']:
            part = seg_map.get((ref['phase'], ref['seq']))
            if part is not None:
                cov_refs.append(cite(part['phase'], part))
            else:
                cov_refs.append({**ref, 'quote': ref.get('quote', ref.get('short_quote', ''))})
        refs = cov_refs + routed_refs + [
            ref for item in payload.get('candidates', []) for ref in item['evidence']
        ]
        unique = {(ref['phase'], ref['segment_id'], ref['seq']): ref for ref in refs}
        return schema.model_validate({'blocks': [
            dict(phase=ref['phase'], kind='paragraph', text=ref['quote'],
                 evidence=[{key: ref[key] for key in ('phase', 'seq', 'segment_id', 'quote')}])
            for ref in unique.values()
        ]})
    raise AssertionError('Unexpected synthetic model call')
