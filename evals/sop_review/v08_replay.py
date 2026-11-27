"""Business-side VAD replay. Advance using durable inbox events. GET verifies reconciled tasks."""
import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from v07_smoke import APPROVED_URL_ENV, BASE, Client, check_evidence
from v07_vad_replay import validate_coverage


def execute(route, args):
    meeting = f'v08-{route}-{uuid4().hex[:12]}'
    fixture = json.loads((args.first if route == 'A' else args.alternate).read_text(encoding='utf-8-sig'))
    rules = json.loads(args.rules.read_text(encoding='utf-8-sig'))
    rules = [r for r in rules if r['enabled'] and r['ruleType'] == 'base']
    assert len(rules) == 13 and sum(len(r['recognitionPoints']) for r in rules) == 43
    sources = {(phase, s['seq']): s for phase in ('main', 'supplement') for s in fixture[phase]}
    client = Client(args.url, args.ca, os.environ['SERVICE_TOKEN'], args.timeout)
    report = {'meeting_id': meeting, 'route': route, 'receipts': [], 'events': [], 'stages': {}}
    dest = args.output / (meeting + '.json')

    def save():
        dest.with_suffix('.part').write_text(json.dumps(report, ensure_ascii=False), encoding='utf8')
        dest.with_suffix('.part').replace(dest)

    def batches(phase, speed, size):
        rows = fixture[phase]
        clock = time.monotonic()
        report[phase + '_start'] = time.time()
        for start in range(0, len(rows), size):
            batch = rows[start:start + size]
            until = clock + batch[-1]['audio_end_ms'] / 1000 / speed
            time.sleep(max(0, until - time.monotonic()))
            final = start + len(batch) == len(rows)
            body = dict(meeting_id=meeting, phase=phase, batch_id=f'{phase}-{start+1}', is_final=final, segments=batch)
            sent = time.time()
            r = client.request('POST', BASE + '/transcripts', 200, body)
            report['receipts'].append(dict(response=r, sent_at=sent))
            assert r['is_final'] == final and r['through_seq'] == batch[-1]['seq']
            if phase == 'main' and not final:
                assert r['review_task_id'] is None
            if start == 0 or final:
                assert client.request('POST', BASE + '/transcripts', 200, body) == {**r, 'ack': 'duplicate'}
            if final:
                report[phase + '_seal'] = sent
            save()
        return r['review_task_id']

    def wait_for(event_type, task_id):
        deadline = time.monotonic() + args.timeout
        while time.monotonic() < deadline:
            with closing(sqlite3.connect(args.inbox)) as db:
                rows = db.execute('SELECT received, body FROM events WHERE meeting=? AND seq>? ORDER BY seq',
                                  (meeting, len(report['events']))).fetchall()
            for received, raw in rows:
                event = json.loads(raw)
                task = event['task']
                report['events'].append({'received_at': received, 'event': event})
                save()
                assert event['event_seq'] == len(report['events']) and task['meeting_id'] == meeting
                assert client.request('GET', BASE+'/tasks/'+task['task_id'], 200) == task
                if task['status'] != 'succeeded':
                    raise RuntimeError(f"{event['event_type']} {task['task_id']} {task.get('error_code')}")
                kind = event['event_type']
                result = task['result']['final_sop_coverage'] if kind == 'minutes.final' else task['result']
                if kind == 'supplement.live':
                    assert 'coverage_rate' not in result and not result['phase_final']
                    checked = {**result, 'coverage_rate': result['covered_rule_count'] / len(rules)}
                else:
                    assert result['phase_final']
                    checked = result
                count = validate_coverage(checked, rules, sources)
                if kind == 'minutes.final':
                    check_evidence(task['result']['minutes'], sources)
                print(f"{meeting} {kind} seq={event['event_seq']} through={result['through_seq']} "
                      f"covered={result['covered_rule_count']}/13 refs={count} ms={task['processing_duration_ms']}", flush=True)
                if kind == event_type:
                    assert task['task_id'] == task_id
                    report['stages'][kind] = task
                    save()
                    return task
                assert kind == 'supplement.live' and event_type == 'supplement.final'
            time.sleep(0.25)
        raise TimeoutError(f'{meeting} timed out awaiting {event_type}')

    try:
        body = {'meeting_id': meeting, 'meeting_info': {'flight_no': 'REPLAY', 'flight_date': '2026-11-26'}, 'rules': rules}
        ready = client.request('POST', BASE+'/meetings/start', 201, body)
        assert ready['accepted_rule_count'] == len(rules) and client.request('POST', BASE+'/meetings/start', 200, body) == ready
        print(f'{meeting} start main_segments={len(fixture["main"])}', flush=True)
        main = wait_for('main.final', batches('main', 4, 3))
        skip_path = BASE+f'/meetings/{meeting}/minutes/generate'
        if not main['result']['omitted_rule_ids']:
            taken = 'A'
            minutes_id = main['next_minutes_task_id']
        elif route == 'C':
            taken = 'C'
            assert 'next_minutes_task_id' not in main
            final = wait_for('supplement.final', batches('supplement', 1, 2))
            minutes_id = final['next_minutes_task_id']
            live = [e['received_at'] for e in report['events'] if e['event']['event_type'] == 'supplement.live']
            assert sum(t < report['supplement_seal'] for t in live) >= 2
        else:
            taken = 'B'
            assert 'next_minutes_task_id' not in main
            minutes_id = client.request('POST', skip_path, 202, {'supplement_used': False})['task_id']
        minutes = wait_for('minutes.final', minutes_id)
        if taken == 'B':
            assert client.request('POST', skip_path, 200, {'supplement_used': False}) == minutes
        assert minutes['result']['main_omitted_rule_ids'] == main['result']['omitted_rule_ids']
        report.update(taken=taken, completed=True)
        save()
        print(f'{meeting} finished path={taken} requested={route}', flush=True)
        return route == taken
    finally:
        save()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ('first', 'alternate', 'rules', 'inbox', 'output'):
        parser.add_argument('--'+field, type=Path, required=True)
    parser.add_argument('--url', required=True, help=f'HTTPS algorithm origin matching {APPROVED_URL_ENV}')
    parser.add_argument('--ca', required=True, help='CA bundle used to verify the algorithm ingress')
    parser.add_argument('--timeout', type=int, default=1200)
    parser.add_argument('--routes', default='ABC', choices=['A','B','C','ABC'])
    args = parser.parse_args()
    assert sha256(args.rules.read_bytes()).hexdigest() == 'b8c2d34728224e1516a38cd50cdfb0ff9107ffb16f0f889c66ee3c82466ce503'
    os.umask(0o077)
    args.output.mkdir(mode=0o700, exist_ok=True, parents=True)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(len(args.routes)) as pool:
        outcomes = [pool.submit(execute, route, args) for route in args.routes]
        results = [future.result() for future in outcomes]
    if not all(results):
        raise SystemExit('One or more requested routes require an additional authorized sample')
