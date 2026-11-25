"""Replay a locally prepared de-identified VAD meeting and a synthetic supplement."""

import argparse
import json
import os
import time
from pathlib import Path
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4

from v07_smoke import BASE, Client, check_evidence


PROBE_ID = 'replay-only-verification-code'
PROBE_CODE = '青石-7384'


def supplement_fixture(fixture):
    """Keep the historical rule results and exercise a controlled phase transition."""
    rules = fixture['rules']
    main, supplement = fixture['main'], fixture['supplement']
    assert rules and len(main) >= 20 and len(supplement) >= 5
    assert all(rule['id'] != PROBE_ID for rule in rules)
    assert all(PROBE_CODE not in row['text'] for row in main + supplement)
    probe = {**rules[0], 'id': PROBE_ID, 'name': '联调核验码确认', 'coverageMode': 'any',
             'recognitionPoints': [{'name': '核验码一致',
                                    'description': f'发言明确确认核验码 {PROBE_CODE} 已复核一致。'}],
             'recognitionPrompt': f'仅在发言明确确认核验码 {PROBE_CODE} 已复核一致时覆盖。',
             'source': 'synthetic-replay-only'}
    tail = {**supplement[-1], 'text': f"{supplement[-1]['text']} 联调核验码 {PROBE_CODE} 已复核一致。"}
    return [*rules, probe], main, [*supplement[:-1], tail]


def send_batches(client, meeting_id, phase, segments, batch_size, speed):
    started = time.monotonic()
    origin = segments[0]['audio_start_ms']
    last = None
    for offset in range(0, len(segments), batch_size):
        batch = segments[offset:offset + batch_size]
        due = started + (batch[-1]['audio_end_ms'] - origin) / 1000 / speed
        time.sleep(max(0, due - time.monotonic()))
        body = {
            'meeting_id': meeting_id, 'phase': phase, 'batch_id': f'{phase}-{offset + 1}',
            'is_final': False, 'segments': batch,
        }
        receipt = client.request('POST', f'{BASE}/transcripts', 200, body)
        assert receipt['ack'] == 'accepted'
        assert receipt['through_seq'] == batch[-1]['seq']
        if offset == 0:
            replay = client.request('POST', f'{BASE}/transcripts', 200, body)
            assert replay == {**receipt, 'ack': 'duplicate'}
        last = receipt
    return last


def validate_coverage(result, rules, sources):
    ids = {rule['id'] for rule in rules}
    assert len(result['rules']) == len(ids)
    assert {row['rule_id'] for row in result['rules']} == ids
    rule_points = {rule['id']: [point['name'] for point in rule['recognitionPoints']] for rule in rules}
    covered, missed = set(), set()
    for row in result['rules']:
        assert [point['point_name'] for point in row['point_results']] == rule_points[row['rule_id']]
        matches = [point['status'] == 'covered' for point in row['point_results']]
        succeeds = any(matches) if row['coverage_mode'] == 'any' else all(matches)
        assert row['status'] == ('covered' if succeeds else 'uncovered')
        (covered if succeeds else missed).add(row['rule_id'])
    assert set(result['omitted_rule_ids']) == missed
    assert result['covered_rule_count'] == len(covered)
    assert abs(result['coverage_rate'] - len(covered) / len(ids)) < 0.0001
    return check_evidence(result, sources)


def run(client, fixture, batch_size, speed):
    meeting_id = f'vad-v07-{uuid4().hex[:12]}'
    rules, main_segments, extra_segments = supplement_fixture(fixture)
    targets = set(fixture['target_rule_ids'])
    assert targets and targets <= {rule['id'] for rule in fixture['rules']}
    sources = {(phase, item['seq']): item for phase, rows in (
        ('main', main_segments), ('supplement', extra_segments),
    ) for item in rows}
    print(json.dumps({'started_meeting': meeting_id, 'main_segments': len(main_segments),
                      'supplement_segments': len(extra_segments), 'rules': len(rules)}), flush=True)
    start = {'meeting_id': meeting_id, 'rules': rules}
    assert client.request('POST', f'{BASE}/meetings/start', 201, start)['ready']
    send_batches(client, meeting_id, 'main', main_segments, batch_size, speed)
    main_task = client.request('POST', f'{BASE}/meetings/{meeting_id}/main/end', 202, {'last_seq': len(main_segments)})
    main, main_ms = client.poll(main_task)
    evidence_main = validate_coverage(main, rules, sources)
    assert main['phase_final'] and main['through_seq'] == len(main_segments)
    print(json.dumps({'main_ms': main_ms, 'main_coverage': main['coverage_rate'],
                      'main_omissions': main['omitted_rule_ids']}, ensure_ascii=False), flush=True)
    historical_omissions = sorted(targets.intersection(main['omitted_rule_ids']))
    assert PROBE_ID in main['omitted_rule_ids'], 'Synthetic code is absent from main transcript'
    live_receipt = send_batches(client, meeting_id, 'supplement', extra_segments, batch_size, speed)
    live, live_ms = client.poll(live_receipt['review_task_id'])
    validate_coverage(live, rules, sources)
    assert not live['phase_final'] and live['through_seq'] == len(extra_segments)
    assert PROBE_ID not in live['omitted_rule_ids'], 'Synthetic code was supplied in supplement'
    final = client.request('POST', f'{BASE}/transcripts', 200, {
        'meeting_id': meeting_id, 'phase': 'supplement', 'batch_id': 'supplement-seal', 'is_final': True, 'segments': [],
    })
    assert final['review_task_id'] != live_receipt['review_task_id']
    supplement, supplement_ms = client.poll(final['review_task_id'])
    validate_coverage(supplement, rules, sources)
    assert supplement['phase_final'] and supplement['through_seq'] == len(extra_segments)
    assert supplement['omitted_rule_ids'] == live['omitted_rule_ids']
    minutes_task = client.request('POST', f'{BASE}/meetings/{meeting_id}/minutes/generate', 202, {
        'meeting_info': {'flight_no': 'DEMO-VAD', 'flight_date': '2026-11-25', 'supplement_used': True},
    })
    result, minutes_ms = client.poll(minutes_task)
    final_coverage = result['final_sop_coverage']
    assert final_coverage['phase_scope'] == 'final'
    validate_coverage(final_coverage, rules, sources)
    probe = next(rule for rule in final_coverage['rules'] if rule['rule_id'] == PROBE_ID)
    assert probe['status'] == 'covered' and probe['covered_by'] == 'supplement'
    assert result['main_omitted_rule_ids'] == main['omitted_rule_ids']
    evidence_final = check_evidence(result, sources)
    assert evidence_final > 0
    minutes = result['minutes']
    assert minutes['sections'] and minutes['supplement_sections']
    blocks = [block for group in minutes['sections'] + minutes['supplement_sections']
              for topic in group['topics'] for block in topic['blocks']]
    print(json.dumps({
        'meeting_id': meeting_id, 'rules': len(rules), 'main_coverage': main['coverage_rate'],
        'supplement_live_coverage': live['coverage_rate'], 'supplement_coverage': supplement['coverage_rate'],
        'final_coverage': final_coverage['coverage_rate'], 'main_omissions': main['omitted_rule_ids'],
        'final_omissions': final_coverage['omitted_rule_ids'],
        'historical_target_omissions': historical_omissions, 'synthetic_probe': PROBE_ID,
        'main_evidence_refs': evidence_main,
        'final_evidence_refs': evidence_final, 'minutes_blocks': len(blocks),
        'minutes_dialogues': sum(block.get('source_mode') == 'dialogue' for block in blocks),
        'minutes_cases': sum(block['kind'] == 'case' for block in blocks), 'main_ms': main_ms,
        'supplement_live_ms': live_ms, 'supplement_end_ms': supplement_ms, 'minutes_ms': minutes_ms,
    }, ensure_ascii=False), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixture', type=Path, required=True)
    parser.add_argument('--url', required=True)
    parser.add_argument('--ca')
    parser.add_argument('--speed', type=float, default=40)
    parser.add_argument('--batch-size', type=int, default=5)
    parser.add_argument('--wait-seconds', type=int, default=660)
    args = parser.parse_args()
    token = os.environ.get('SERVICE_TOKEN')
    if not token or args.speed <= 0 or not 1 <= args.batch_size <= 20:
        parser.error('SERVICE_TOKEN, a positive speed, and batch-size between 1 and 20 are required')
    if args.url.startswith('https://') and args.ca:
        client = Client(args.url, args.ca, token, args.wait_seconds)
    elif args.url.startswith('http://127.0.0.1:'):
        client = Client(args.url, None, token, args.wait_seconds)
        client.opener = build_opener(ProxyHandler({}))
    else:
        parser.error('require HTTPS with a CA or loopback HTTP')
    with args.fixture.open(encoding='utf-8') as source:
        fixture = json.load(source)
    client.request('GET', '/healthz', 200)
    run(client, fixture, args.batch_size, args.speed)


if __name__ == '__main__':
    main()
