"""Exercise local PostgreSQL scheduling with synthetic transcripts and an offline model."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import random
from threading import Event, Lock, Thread
from time import monotonic, process_time, sleep
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.engine import make_url

try:
    import psycopg
    from psycopg import sql
except ImportError:  # Optional [postgres] extra
    psycopg = None
    sql = None

from preflight_ai.app.v07_api import PREFIX, create_app
from preflight_ai.app.v07_worker import Worker, init_db
from preflight_ai.modules.sop_review.v07_service import SopService
from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_model import TransportError
from preflight_ai.platform.sop_v07_store import Store, outbox, tasks


class SyntheticModel:
    def __init__(self, delay=0.1, rate=0.05, seed=1):
        self.delay, self.rate = delay, rate
        self.random = random.Random(seed)
        self.lock = Lock()
        self.calls = self.limited = 0
        self.busy = self.peak = 0

    def __call__(self, key, prompt, payload, schema, **limits):
        with self.lock:
            self.calls += 1
            self.busy += 1
            self.peak = max(self.peak, self.busy)
            delay = self.delay * self.random.choice((0.5, 1, 2, 4))
            limited = self.random.random() < self.rate
            self.limited += limited
        try:
            sleep(min(delay, limits['timeout']))
            if limited:
                raise TransportError('MODEL_UNAVAILABLE', status=429, retry_after=0.05)
            if payload.get('operation') in ('scan', 'reread'):
                points = []
                for rule in payload['rules']:
                    for point in rule['recognitionPoints']:
                        context = next((row for row in payload.get('point_context', [])
                                        if (row['rule_id'], row['point_name']) == (rule['id'], point['name'])), None)
                        parts = (context.get('segments', []) if context and 'segments' in context else
                                 [payload['segments'][index] for index in context['segment_indexes']] if context else
                                 payload['segments'])
                        evidence = [{**{name: part[name] for name in ('phase', 'seq', 'segment_id')},
                                     'quote': part['text']} for part in parts if point['name'] in part['text']]
                        row = dict(status='covered' if evidence else 'uncovered',
                                   explanation='合成负载判定。', evidence=evidence, counterevidence=[])
                        if 'point_code' in point:
                            row['point_code'] = point['point_code']
                        else:
                            row.update(rule_id=rule['id'], point_name=point['name'])
                        points.append(row)
                return schema.model_validate({'points': points})
            if payload.get('operation') == 'final_conflict_recheck':
                point = payload['rules'][0]['recognitionPoints'][0]
                evidence = [{**{name: part[name] for name in ('phase', 'seq', 'segment_id')},
                             'quote': part['text']} for part in payload['segments'] if point['name'] in part['text']]
                return schema.model_validate({
                    'status': 'covered' if evidence else 'uncovered', 'explanation': '合成复核。',
                    'evidence': evidence, 'counterevidence': [],
                })
            if payload.get('operation') == 'final_conflict_recheck_batch':
                rows = []
                for point in payload['rules'][0]['recognitionPoints']:
                    evidence = [{**{name: part[name] for name in ('phase', 'seq', 'segment_id')},
                                 'quote': part['text']} for part in payload['segments'] if point['name'] in part['text']]
                    rows.append({
                        'point_code': point['point_code'],
                        'status': 'covered' if evidence else 'uncovered', 'explanation': '合成复核。',
                        'evidence': evidence, 'counterevidence': [],
                    })
                return schema.model_validate({'points': rows})
            if payload.get('operation') == 'minutes_route':
                return schema.model_validate({'routes': []})
            if payload.get('operation') == 'minutes_draft_batch':
                seg_map = {(p['phase'], p['seq']): p for p in payload.get('segments', [])}
                topics_out = []
                for topic in payload.get('topics', []):
                    blocks = []
                    for ref in topic.get('coverage_evidence', []):
                        part = seg_map.get((ref['phase'], ref['seq']))
                        quote = part['text'] if part else ref.get('short_quote', ref.get('quote', ''))
                        ev = {'phase': ref['phase'], 'seq': ref['seq'], 'quote': quote}
                        if part is not None and 'segment_id' in part:
                            ev['segment_id'] = part['segment_id']
                        blocks.append(dict(phase=ref['phase'], kind='paragraph', text=quote, evidence=[ev]))
                    topics_out.append({'topic_id': topic['topic_id'], 'blocks': blocks})
                return schema.model_validate({'topics': topics_out})
            if 'include_other' in payload:
                return schema.model_validate({'candidates': []})
            if 'coverage_evidence' in payload:
                seg_map = {(p['phase'], p['seq']): p for p in payload.get('segments', [])}
                blocks = []
                for ref in payload['coverage_evidence']:
                    part = seg_map.get((ref['phase'], ref['seq']))
                    quote = part['text'] if part else ref.get('short_quote', ref.get('quote', ''))
                    ev = {'phase': ref['phase'], 'seq': ref['seq'], 'quote': quote}
                    if part is not None and 'segment_id' in part:
                        ev['segment_id'] = part['segment_id']
                    blocks.append(dict(phase=ref['phase'], kind='paragraph', text=quote, evidence=[ev]))
                return schema.model_validate({'blocks': blocks})
            raise ValueError('Unexpected synthetic model operation')
        finally:
            with self.lock:
                self.busy -= 1


def percentile(values, quantile):
    ordered = sorted(values)
    return round(ordered[max(0, math.ceil(len(ordered) * quantile) - 1)], 3) if ordered else None


def run_case(database_url, *, meetings=5, supplement=False, concurrency=2, workers=1, delay=0.1,
             rate=0.05, timeout=180):
    url = make_url(database_url)
    if url.get_backend_name() != 'postgresql' or url.host not in ('127.0.0.1', 'localhost', '::1'):
        raise ValueError('Use a disposable loopback PostgreSQL database')
    if set(url.query) - {'options', 'connect_timeout', 'sslmode'}:
        raise ValueError('Unsupported connection parameters for a local load test')
    if psycopg is None or sql is None:
        raise RuntimeError('psycopg optional extra is required for PostgreSQL load runs')
    host = '127.0.0.1' if url.host == 'localhost' else url.host
    url = url.set(host=host, port=url.port or 5432, query={**url.query, 'hostaddr': host})
    schema = 'sop_load_' + uuid4().hex
    admin_url = url.set(drivername='postgresql').render_as_string(hide_password=False)
    isolated_url = url.set(drivername='postgresql+psycopg', query={**url.query, 'options': f'-csearch_path={schema}'})
    token = uuid4().hex
    settings = Settings(_env_file=None, database_url=isolated_url.render_as_string(hide_password=False),
                        service_token=token, model_name='synthetic-offline', qa_enabled=False,
                        worker_concurrency=concurrency, v08_final_rerun_delay_seconds=0.1)
    model = SyntheticModel(delay, rate)
    engines, futures, failures, write_ms = [], set(), [], []
    owners = {}
    stop = Event()
    lock = Lock()
    metrics = {'transactions': 0, 'connections_peak': 0}

    def count_transaction(conn):
        with lock:
            metrics['transactions'] += 1

    with psycopg.connect(admin_url, autocommit=True, connect_timeout=5) as admin:
        initial_commits, = admin.execute('SELECT xact_commit FROM pg_stat_database WHERE datname=current_database()').fetchone()
        admin.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
        store = Store(settings.database_url)
        engines.append(store.engine)
        try:
            init_db(store)
            app = create_app(settings, store=store, protocol='0.8.0')
            worker_list = []
            for _ in range(workers):
                worker_store = Store(settings.database_url)
                engines.append(worker_store.engine)
                worker_list.append(Worker(SopService(worker_store, settings, protocol='0.8.0'), model))
            for engine in engines:
                event.listen(engine, 'begin', count_transaction)

            def monitor():
                with psycopg.connect(admin_url, autocommit=True) as conn:
                    while not stop.wait(0.1):
                        peak, = conn.execute('SELECT COUNT(*) FROM pg_stat_activity WHERE datname=current_database()').fetchone()
                        metrics['connections_peak'] = max(metrics['connections_peak'], peak)

            thread = Thread(target=monitor, daemon=True)
            thread.start()
            rules = [dict(id=f'r{index}', name=f'确认{index}', sopStage='协作确认', itemCategory='协作确认',
                          ruleType='base', slot='强制必讲', riskLevel='中', coverageMode='any', enabled=True,
                          recognitionPoints=[dict(name=f'核对{index}项', description=f'明确核对{index}项')],
                          recognitionPrompt=f'确认核对{index}项', source='合成', schemaVersion='sop-v3')
                     for index in range(1, 14)]
            ids = [f'load-{uuid4().hex}' for _ in range(meetings)]
            sent_supplement = set()
            began = monotonic()
            cpu_began = process_time()

            with TestClient(app, headers={'Authorization': f'Bearer {token}'}) as client:
                def post(path, body):
                    started = monotonic()
                    response = client.post(path, json=body)
                    write_ms.append((monotonic() - started) * 1000)
                    if not response.is_success:
                        raise RuntimeError(f'Local load request failed: HTTP {response.status_code}')

                def feed(meeting, phase):
                    covered = range(8, 14) if phase == 'supplement' else range(1, 8 if supplement else 14)
                    texts = [f'已完成核对{index}项。' for index in covered]
                    post(PREFIX + '/transcripts', dict(meeting_id=meeting, phase=phase, batch_id=phase,
                         is_final=True, segments=[dict(segment_id=f'{phase}-{index}', seq=index, text=value,
                                                      speaker_id=None) for index, value in enumerate(texts, 1)]))

                for meeting in ids:
                    post(PREFIX + '/meetings/start', dict(meeting_id=meeting, rules=rules,
                         meeting_info=dict(flight_no='SYN01', flight_date='2026-12-01')))
                    feed(meeting, 'main')
                with ThreadPoolExecutor(max_workers=workers * concurrency) as executor:
                    while monotonic() - began < timeout:
                        finished = {future for future in futures if future.done()}
                        for future in finished:
                            future.result()
                            owners.pop(future, None)
                        futures -= finished
                        for worker in worker_list:
                            slots = concurrency - sum(owner is worker for owner in owners.values())
                            if slots > 0:
                                for claim in worker.claims():
                                    future = executor.submit(worker.execute, claim)
                                    futures.add(future)
                                    owners[future] = worker
                                    slots -= 1
                                    if not slots:
                                        break
                        with store.engine.connect() as conn:
                            rows = conn.execute(select(tasks)).mappings().all()
                            failed = [row for row in rows if row['status'] == 'failed']
                            if failed:
                                failures.extend(row['error_code'] for row in failed)
                                break
                            if supplement:
                                ready = [row['meeting_id'] for row in rows if row['kind'] == 'main_final_review'
                                         and row['status'] == 'succeeded' and row['meeting_id'] not in sent_supplement]
                            else:
                                ready = []
                            complete = [row for row in rows if row['kind'] == 'minutes_generate' and row['status'] == 'succeeded']
                        for meeting in ready:
                            feed(meeting, 'supplement')
                            sent_supplement.add(meeting)
                        if len(complete) == meetings:
                            break
                        sleep(0.02)
                    else:
                        failures.append('LOAD_TIMEOUT')
            for engine in engines:
                event.remove(engine, 'begin', count_transaction)
            with store.engine.connect() as conn:
                rows = conn.execute(select(tasks)).mappings().all()
                events = conn.scalars(select(outbox.c.body).order_by(outbox.c.event_seq)).all()
            expected = ['main.final', *(['supplement.final'] if supplement else []), 'minutes.final']
            for meeting in ids:
                emitted = [entry for entry in events if entry['task']['meeting_id'] == meeting]
                if ([entry['event_seq'] for entry in emitted] != list(range(1, len(expected) + 1))
                        or [entry['event_type'] for entry in emitted] != expected):
                    failures.append('EVENT_ORDER')
            queued = [max(0, row['started_at'] - row['created_at']) for row in rows if row['started_at'] is not None]
            end_to_end = [row['ended_at'] - min(other['created_at'] for other in rows if other['meeting_id'] == row['meeting_id'])
                          for row in rows if row['kind'] == 'minutes_generate' and row['status'] == 'succeeded']
            stop.set()
            thread.join()
            for engine in engines:
                engine.dispose()
            sleep(1.1)
            admin.execute('SELECT pg_stat_clear_snapshot()')
            final_commits, = admin.execute('SELECT xact_commit FROM pg_stat_database WHERE datname=current_database()').fetchone()
            return dict(meetings=meetings, supplement=supplement, workers=workers, concurrency=concurrency,
                        delay_seconds=delay, rate_429=rate, elapsed_seconds=round(monotonic() - began, 3),
                        cpu_seconds=round(process_time() - cpu_began, 3), pg_xact_commit_delta=final_commits - initial_commits,
                        failures=failures, model_calls=model.calls, injected_429=model.limited, model_peak=model.peak,
                        queue_p95_seconds=percentile(queued, 0.95), minutes_p95_seconds=percentile(end_to_end, 0.95),
                        ingress_p95_ms=percentile(write_ms, 0.95), outbox_events=len(events), **metrics,
                        transactions_per_call=round(metrics['transactions'] / model.calls, 3) if model.calls else None)
        finally:
            stop.set()
            if 'thread' in locals():
                thread.join()
            for engine in engines:
                engine.dispose()
            admin.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--meetings', nargs='+', type=int, default=[5, 10, 20])
    parser.add_argument('--concurrency', nargs='+', type=int, default=[2, 4])
    parser.add_argument('--workers', type=int, default=1)
    parser.add_argument('--delay', type=float, default=0.1)
    parser.add_argument('--rate-429', type=float, default=0.05)
    parser.add_argument('--timeout', type=float, default=180)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if (min(args.meetings + args.concurrency + [args.workers]) < 1 or args.workers > 3 or args.delay < 0
            or not 0 <= args.rate_429 <= 1 or args.timeout <= 0):
        parser.error('Invalid load parameters')
    results = []
    for count in args.meetings:
        for concurrency in args.concurrency:
            for supplement in (False, True):
                result = run_case(os.environ['SOP_V07_TEST_POSTGRES'], meetings=count, supplement=supplement,
                                  concurrency=concurrency, workers=args.workers, delay=args.delay,
                                  rate=args.rate_429, timeout=args.timeout)
                results.append(result)
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
                print(json.dumps(result, ensure_ascii=False), flush=True)
    return int(any(row['failures'] for row in results))


if __name__ == '__main__':
    raise SystemExit(main())
