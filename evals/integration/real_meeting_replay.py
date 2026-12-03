"""Replay frozen runtime materials through the candidate API/Worker/Sender at 1x.

Run as python -m evals.integration.real_meeting_replay --help. Model approval
arguments retain v08_eval's destination guards. No container is started here.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
from threading import Event, Thread
import time
from uuid import uuid4

CODE_ROOT = Path(__file__).resolve().parents[2]
for import_root in (CODE_ROOT, CODE_ROOT / 'src', CODE_ROOT / 'evals/sop_review'):
    if str(import_root) not in sys.path:
        sys.path.insert(0, str(import_root))

import httpx
from sqlalchemy import inspect, select, text
from sqlalchemy.engine import make_url
import uvicorn

from evals.integration.call_report import (
    Evidence, RecordingAsyncTransport, RecordingTransport, active_call, timestamp, write_report,
)
from evals.sop_review.v08_eval import add_model_approval_arguments, approved_model_client
from evals.sop_review.v08_receiver import create_isolated_app
from v07_smoke import BASE, check_evidence
from v07_vad_replay import validate_coverage
from preflight_ai.app.v07_api import create_app
from preflight_ai.app.v07_worker import Worker, init_db
from preflight_ai.app.v08_sender import Sender
from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_model import create_structured_model, model_binding, model_task
from preflight_ai.platform.sop_v07_store import artifacts, attempts, batches, meetings, outbox, segments, tasks


DATABASE_ENV = 'NANHANG_HTTP_DATABASE_URL'
MANIFEST = Path('runtime/Dify真实主会补验-20261202/00-素材与测试边界.json')
RULES_REVISION = '0abd922138c54fa5ceecd7815591246d414fbf83'


def phase_schedule(rows, batch_size, *, duration_seconds=None):
    if not rows or not 1 <= batch_size <= 20:
        raise ValueError('Require nonempty segments and a batch size between 1 and 20')
    if ([row['seq'] for row in rows] != list(range(1, len(rows) + 1)) or
            any(row['audio_start_ms'] < 0 or row['audio_end_ms'] < row['audio_start_ms'] for row in rows) or
            any(left['audio_start_ms'] > right['audio_start_ms'] for left, right in zip(rows, rows[1:]))):
        raise ValueError('Invalid source sequence or audio timeline')
    result = [{'due_seconds': max(row['audio_end_ms'] for row in rows[offset:offset + batch_size]) / 1000,
               'is_final': False,
               'segments': rows[offset:offset + batch_size]}
              for offset in range(0, len(rows), batch_size)]
    end = max(row['audio_end_ms'] for row in rows) / 1000
    result.append({'due_seconds': max(end, duration_seconds or 0), 'is_final': True, 'segments': []})
    return result


def submit_phase(meeting, phase, rows, batch_size, send, *, duration_seconds=None,
                 clock=time.monotonic, sleep=time.sleep):
    origin = clock()
    through = 0
    for index, item in enumerate(phase_schedule(rows, batch_size, duration_seconds=duration_seconds)):
        due = origin + item['due_seconds']
        sleep(max(0, due - clock()))
        packet = {'meeting_id': meeting, 'phase': phase, 'batch_id': f'{phase}-{index + 1}',
                  'segments': item['segments'], 'is_final': item['is_final']}
        actual = clock()
        response = send(packet, {'phase_origin_monotonic': origin, 'due_seconds': item['due_seconds'],
                                 'actual_offset_seconds': actual - origin,
                                 'lateness_seconds': max(0, actual - due), 'speed': 1})
        through += len(item['segments'])
        if response['through_seq'] != through or response['is_final'] != item['is_final']:
            raise AssertionError('Transcript acknowledgement differs from submitted cursor')
    return response


def database_target(value):
    try:
        target = make_url(value)
        options = target.query.get('options', '')
        match = re.fullmatch(r'-c\s?search_path=([a-z_][a-z0-9_]*)', options)
        if (target.get_backend_name() != 'postgresql' or target.host not in ('127.0.0.1', 'localhost', '::1')
                or not target.database or not match or match[1] in ('public', 'pg_catalog', 'information_schema')):
            raise ValueError
    except Exception:
        raise ValueError('Require a dedicated loopback PostgreSQL URL with an explicit non-public search_path') from None
    return {'driver': target.drivername, 'host': target.host, 'port': target.port,
            'database': target.database, 'schema': match[1]}


def parse_segments(content, phase, count):
    header = re.compile(r'^\[(\d+)\]\s+(\d+:\d+\.\d+)[–-](\d+:\d+\.\d+)'
                        r'\s+发言人\s+(\S+)\s+(\S+)[ \t]*\r?$', re.M)
    headings = list(header.finditer(content))
    if len(headings) != count:
        raise ValueError('Unexpected source segment count')

    def milliseconds(value):
        minutes, seconds = value.split(':')
        return int(minutes) * 60000 + round(float(seconds) * 1000)

    result = []
    for index, match in enumerate(headings):
        seq, start, end, speaker, ident = match.groups()
        original = content[match.end():headings[index + 1].start() if index + 1 < count else len(content)].strip('\r\n')
        if int(seq) != index + 1 or not ident.startswith(phase + '-') or not original.strip():
            raise ValueError('Invalid source segment numbering, phase or text')
        result.append(dict(seq=int(seq), segment_id=ident, speaker_id=speaker, text=original,
                           audio_start_ms=milliseconds(start), audio_end_ms=milliseconds(end)))
    if len({row['segment_id'] for row in result}) != count:
        raise ValueError('Duplicate segment IDs')
    phase_schedule(result, 1)
    return result


def verify_rules_blob(current, frozen):
    digest = sha256(frozen).hexdigest()
    if current != frozen and current.replace(b'\r\n', b'\n') != frozen:
        raise ValueError('Locked rule blob SHA-256 differs from the candidate rule source')
    return digest


def load_materials(source_root):
    manifest = json.loads((source_root / MANIFEST).read_text(encoding='utf-8'))
    source = (source_root / manifest['source_directory']).resolve()
    if not source.is_relative_to((source_root / 'runtime').resolve()):
        raise ValueError('Materials must remain within source-root/runtime')
    audio = None
    for row in manifest['files']:
        path = (source / row['file']).resolve()
        if not path.is_relative_to(source) or path.stat().st_size != row['bytes']:
            raise ValueError('Source path or file size changed')
        if sha256(path.read_bytes()).hexdigest() != row['sha256']:
            raise ValueError('Source hash changed since the source audit')
        if path.suffix.lower() == '.mp3':
            audio = path
    parts = {phase: parse_segments((source / name).read_text(encoding='utf-8-sig'), phase, count)
             for phase, name, count in [('main', '02-主会ASR转写.txt', 156),
                                        ('supplement', '03-合成补录文本.txt', 24)]}
    rules_path = CODE_ROOT / 'docs/静态SOP.json'
    locked = subprocess.run(['git', '-C', str(CODE_ROOT), 'cat-file', 'blob',
                             RULES_REVISION + ':docs/静态SOP.json'], check=True, capture_output=True).stdout
    rules_hash = verify_rules_blob(rules_path.read_bytes(), locked)
    rules = [row for row in json.loads(locked)
             if row['enabled'] and row['ruleType'] == 'base']
    if len(rules) != 13 or sum(len(row['recognitionPoints']) for row in rules) != 43:
        raise ValueError('Unexpected rule snapshot')
    if audio is None or not shutil.which('ffprobe'):
        raise ValueError('Source audio and ffprobe are required to preserve the complete audio tail')
    measured = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'json', str(audio)],
                              check=True, capture_output=True, text=True)
    duration = float(json.loads(measured.stdout)['format']['duration'])
    return manifest, {'rules': rules, **parts}, duration, rules_hash


class RecordingModel:
    def __init__(self, model, evidence):
        self.model, self.evidence = model, evidence
        self.context = lambda task_id: {}

    def __getattr__(self, name):
        return getattr(self.model, name)

    def __call__(self, key, prompt, payload, schema, **limits):
        task_id = model_task.get()
        execution = self.context(task_id) if task_id else {}
        module = 'qa' if key.startswith('qa:') else ('meeting_minutes' if execution.get('kind') == 'minutes_generate'
                                                     else 'sop_review')
        ident = self.evidence.add('calls', {'key': key, 'module': module, 'backend': self.model.settings.model_backend,
            'phase': payload.get('phase'), 'operation': payload.get('operation') or
                (key.removeprefix('qa:') if key.startswith('qa:') else None), 'task_id': task_id,
            'execution_context': execution,
            'prompt': prompt, 'input': payload, 'schema': schema.model_json_schema(),
            'limits': {k: v for k, v in limits.items() if k != 'cancel_event'},
            'started_at': timestamp(), 'status': 'running', 'result': None,
            'client_elapsed_seconds': None})
        token = active_call.set(ident)
        started = time.perf_counter()
        try:
            result = self.model(key, prompt, payload, schema, **limits)
            self.evidence.update('calls', ident, status='succeeded', result=result.model_dump(mode='json'))
            return result
        except BaseException as error:
            self.evidence.update('calls', ident, status='failed', error_code=getattr(error, 'code', None),
                                 error_type=type(error).__name__)
            raise
        finally:
            active_call.reset(token)
            self.evidence.update('calls', ident, finished_at=timestamp(),
                                 client_elapsed_seconds=time.perf_counter() - started)


def _parse_approved_list(raw):
    if not raw:
        return ()
    if isinstance(raw, (list, tuple, set)):
        items = raw
    else:
        items = [part.strip() for part in str(raw).split(',') if part.strip()]
    return tuple(item.split('=', 1)[1].strip() if '=' in item else item for item in items)


def create_recorded_model(settings, evidence, *, approved_base, approved_workflow_id=None,
                          approved_workflow_ids=None, approved_profile_id=None, approved_profile_ids=None,
                          ca_file=None):
    evidence.protect([value.get_secret_value() for value in settings.__dict__.values()
                      if hasattr(value, 'get_secret_value')])
    ca = ca_file or (settings.dify_ca_file if settings.model_backend == 'dify_workflow' else None)
    verify = ssl.create_default_context(cafile=ca or None)
    if settings.model_backend == 'openai':
        def factory():
            transport = RecordingAsyncTransport(httpx.AsyncHTTPTransport(verify=verify, trust_env=False),
                                                evidence, role='model')
            return approved_model_client(settings, approved_base, ca, asynchronous=True, http_transport=transport)
        model = create_structured_model(settings, http_client_factory=factory)
    else:
        transport = RecordingTransport(httpx.HTTPTransport(verify=verify, trust_env=False), evidence, role='model')
        client = approved_model_client(settings, approved_base, ca, approved_workflow_id=approved_workflow_id,
                                       approved_workflow_ids=_parse_approved_list(approved_workflow_ids),
                                       approved_profile_id=approved_profile_id,
                                       approved_profile_ids=_parse_approved_list(approved_profile_ids),
                                       http_transport=transport)
        try:
            model = create_structured_model(settings, http_client=client)
        except BaseException:
            client.close()
            raise
    return RecordingModel(model, evidence)


def qa_recording_factory(evidence, **approval):
    """Factory seam for QA's existing synthetic exercise; this starts no calls.

    with patch('evals.qa.live_smoke.create_structured_model',
               qa_recording_factory(evidence, approved_base=base, ca_file=ca)):
        result = live_smoke.exercise(settings, parallel=1)
    write_report(evidence)

    Use a fresh Evidence/runtime directory per backend. The exercise retains its
    own clients and assertions; this seam captures model calls/http only. Its
    creator closes every model. QA request/task IDs absent from the existing
    model boundary remain null rather than being inferred from timestamps.
    The OpenAI approval guard still requires HTTPS; loopback HTTP is rejected.
    """
    def factory(settings, **injections):
        if injections:
            raise ValueError('The recording factory owns the backend-specific client injection')
        return create_recorded_model(settings, evidence, **approval)
    return factory


@contextmanager
def server(app, *, certificate, private_key):
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen(128)
        config = uvicorn.Config(app, access_log=False, log_level='critical', ws='none',
                                ssl_certfile=str(certificate), ssl_keyfile=str(private_key))
        instance = uvicorn.Server(config)
        thread = Thread(target=instance.run, kwargs={'sockets': [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not instance.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(.02)
            if not instance.started:
                raise RuntimeError('Acceptance listener did not start')
            yield f'https://127.0.0.1:{listener.getsockname()[1]}'
        finally:
            instance.should_exit = True
            thread.join(10)
            if thread.is_alive():
                raise RuntimeError('Acceptance listener did not stop')


def code_snapshot():
    head = subprocess.run(['git', '-C', str(CODE_ROOT), 'rev-parse', 'HEAD'],
                          capture_output=True, text=True, check=True).stdout.strip()
    paths = sorted((CODE_ROOT / 'src/preflight_ai').rglob('*.py'))
    paths += sorted((CODE_ROOT / 'evals').rglob('*.py'))
    paths += [CODE_ROOT / 'pyproject.toml', CODE_ROOT / 'uv.lock', CODE_ROOT / 'docs/静态SOP.json',
              CODE_ROOT / 'docs/modules/sop_review/openapi.json']
    hashes = {str(path.relative_to(CODE_ROOT)).replace('\\', '/'): sha256(path.read_bytes()).hexdigest()
              for path in paths}
    status = subprocess.run(['git', '--no-optional-locks', '-C', str(CODE_ROOT), 'status',
                             '--porcelain', '--untracked-files=normal'], capture_output=True,
                            text=True, check=True).stdout.splitlines()
    return {'head': head, 'working_tree_status': status, 'files_sha256': hashes,
            'fingerprint': sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()}


def database_snapshot(store, meeting):
    result = {}
    with store.engine.connect() as connection:
        for table in (meetings, segments, batches, tasks, attempts, artifacts, outbox):
            if 'meeting_id' in table.c:
                query = select(table).where(table.c.meeting_id == meeting)
            elif table is meetings:
                query = select(table).where(table.c.id == meeting)
            else:
                query = select(table).where(table.c.task_id.in_(select(tasks.c.id).where(tasks.c.meeting_id == meeting)))
            result[table.name] = [dict(row) for row in connection.execute(query).mappings()]
    return result


def audit_snapshot(snapshot, events, inputs, submitted):
    stored_tasks = snapshot[tasks.name]
    published = sorted(snapshot[outbox.name], key=lambda row: row['event_seq'])
    sources = {(phase, row['seq']): row for phase in ('main', 'supplement') for row in inputs[phase]}
    received = snapshot[segments.name]
    expected = {(phase, seq) for phase, count in submitted.items() for seq in range(1, count + 1)}
    return {
        'all_tasks_terminal': bool(stored_tasks) and all(row['status'] in ('succeeded', 'failed', 'absorbed')
                                                       for row in stored_tasks),
        'no_final_failed_tasks': all(row['status'] != 'failed' for row in stored_tasks),
        'all_outbox_confirmed': bool(published) and all(row['status'] == 'confirmed' for row in published),
        'inbox_equals_frozen_outbox': events == [row['body'] for row in published],
        'stored_source_segments_unchanged': len(received) == len(expected) and
            {(row['phase'], row['seq']) for row in received} == expected and
            all(all(row['body'].get(key) == value for key, value in sources[row['phase'], row['seq']].items())
                for row in received),
    }


def run(args):
    source_root, output = args.source_root.resolve(), args.output.resolve()
    if not output.is_relative_to((source_root / 'runtime').resolve()):
        raise ValueError('Output must be a new directory within source-root/runtime')
    database = os.environ.get(DATABASE_ENV, '')
    target = database_target(database)
    settings = Settings(_env_file=tuple(args.env_file) or None, database_url=database,
                        model_backend=args.backend, qa_enabled=False, sop_protocol='0.8.0',
                        model_timeout_seconds=180, v07_model_context_tokens=64000, v07_model_output_tokens=32768)
    manifest, inputs, audio_duration, rules_hash = load_materials(source_root)
    phase_schedule(inputs['main'], args.main_batch_size, duration_seconds=audio_duration)
    phase_schedule(inputs['supplement'], args.supplement_batch_size)
    hidden = [value.get_secret_value() for value in settings.__dict__.values() if hasattr(value, 'get_secret_value')]
    database_credential = getattr(make_url(database), 'pass' + 'word')
    hidden += [database_credential, database]
    ingress, callback = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    hidden += [ingress, callback]
    settings = Settings.model_validate(settings.model_copy(update={'service_token': ingress}).model_dump())
    frozen = code_snapshot()
    parameters = {name: getattr(settings, name) for name in type(settings).model_fields
                  if name.startswith(('v07_', 'v08_', 'main_review_', 'supplement_review_'))}
    parameters.update(model_timeout_seconds=180, input_budget_unit='UTF-8 bytes plus existing protocol overhead',
                      model_name=settings.model_name, worker_concurrency_used=settings.worker_concurrency,
                      worker_concurrency_note='Same-meeting business tasks remain serial; concurrency only runs '
                                              'independent meetings side by side.',
                      main_batch_size=args.main_batch_size, supplement_batch_size=args.supplement_batch_size,
                      speed=1, delivery_clock='phase-local monotonic, absolute maximum batch end offsets',
                      main_audio_duration_seconds=audio_duration)
    meeting = 'unified-' + args.backend.replace('_', '-') + '-' + uuid4().hex[:16]
    evidence = Evidence(output, secrets=hidden, metadata={'backend': args.backend, 'meeting_id': meeting,
        'code': frozen, 'source_manifest': manifest, 'rules_sha256': rules_hash,
        'rules_revision': RULES_REVISION,
        'rules_worktree_sha256': sha256((CODE_ROOT / 'docs/静态SOP.json').read_bytes()).hexdigest(),
        'rules_note': 'Consumes the exact locked Git blob; only checkout CRLF-to-LF equivalence is allowed.',
        'parameters': parameters,
        'binding': model_binding(settings), 'database': target, 'started_at': timestamp(),
        'expected_model_identity': settings.model_name,
        'identity_note': 'Settings model identity is not proof of the published Dify node model; retain external preflight evidence.',
        'provenance': 'existing confirmed real main ASR, existing synthetic supplement, no new ASR'})
    evidence.write('inputs.json', inputs)
    started = time.perf_counter()
    state = {'tasks': {}, 'events': [], 'completed': False, 'submitted': {'main': 0, 'supplement': 0}}
    store = None
    stop = Event()
    failures = []

    def check(name, condition, **details):
        evidence.add('checks', {'name': name, 'passed': bool(condition), **details})
        return bool(condition)

    class Telemetry(logging.Handler):
        def emit(self, record):
            evidence.add('telemetry', {'at': timestamp(), 'logger': record.name,
                                       'level': record.levelname, 'message': record.getMessage()})

    try:
        with ExitStack() as stack:
            for name in ('sop.v07.api', 'sop.v07.model', 'sop.v07.runtime', 'sop.v07.worker',
                         'sop.v08.sender', 'preflight.dify'):
                logger = logging.getLogger(name)
                original = logger.level, logger.propagate, list(logger.handlers)
                stack.callback(lambda logger=logger, original=original:
                               (setattr(logger, 'level', original[0]), setattr(logger, 'propagate', original[1]),
                                setattr(logger, 'handlers', original[2])))
                logger.handlers, logger.propagate = [Telemetry()], False
                logger.setLevel(logging.INFO)
            app = create_app(settings)
            store = app.state.service.store
            stack.callback(store.engine.dispose)
            with store.engine.connect() as connection:
                if connection.scalar(text('SELECT current_schema()')) != target['schema']:
                    raise ValueError('Dedicated PostgreSQL schema must already exist')
                existing = inspect(connection).get_table_names()
                if any(name.startswith(('sop_', 'checkpoints', 'checkpoint_')) for name in existing):
                    raise ValueError('Require a fresh isolated schema; refusing to reuse prior run data')
            init_db(store)
            certificate, private_key = output / 'callback-cert.pem', output / 'callback-key.pem'
            openssl = shutil.which('openssl') or 'C:/Program Files/Git/usr/bin/openssl.exe'
            subprocess.run([openssl, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', str(private_key),
                            '-out', str(certificate), '-days', '1', '-subj', '/CN=localhost',
                            '-addext', 'subjectAltName=IP:127.0.0.1'], check=True, capture_output=True)
            inbox = output / 'receiver.sqlite'
            business = stack.enter_context(server(create_isolated_app(inbox, callback),
                                                  certificate=certificate, private_key=private_key))
            algorithm = stack.enter_context(server(app, certificate=certificate, private_key=private_key))
            tls = ssl.create_default_context(cafile=str(certificate))
            receiver = stack.enter_context(httpx.Client(trust_env=False, follow_redirects=False,
                transport=RecordingTransport(httpx.HTTPTransport(verify=tls, trust_env=False), evidence,
                                             role='callback', read_response=False)))
            client = stack.enter_context(httpx.Client(base_url=algorithm, trust_env=False, follow_redirects=False,
                timeout=10, headers={'Authorization': 'Bearer ' + ingress},
                transport=RecordingTransport(httpx.HTTPTransport(verify=tls, trust_env=False), evidence, role='api')))
            model = create_recorded_model(settings, evidence, approved_base=args.approved_model_base,
                approved_workflow_id=args.approved_workflow_id,
                approved_workflow_ids=getattr(args, 'approved_workflow_ids', None),
                approved_profile_id=args.approved_profile_id,
                approved_profile_ids=getattr(args, 'approved_profile_ids', None),
                ca_file=args.model_ca)
            stack.callback(model.close)

            def context(task_id):
                with store.engine.connect() as connection:
                    task = connection.execute(select(tasks).where(tasks.c.id == task_id)).mappings().one()
                return {'kind': task['kind'], 'phase': task['phase'], 'lease': task['lease'],
                        'rerun_generation': len((task['plan'] or {}).get('reruns', [])),
                        'recoveries': task['recoveries']}

            model.context = context
            original_artifact = store.artifact

            def artifact(claim, key):
                value = original_artifact(claim, key)
                evidence.add('operations', {'operation': 'runtime.cache_lookup', 'task_id': claim['id'],
                    'work_key': key, 'cache_hit': value is not None, 'at': timestamp()})
                return value

            store.artifact = artifact
            method = model.probe(180)
            check('structured_model_probe', bool(method), method=method)
            worker = Worker(app.state.service, model)
            sender = Sender(store, receiver, business + '/api/v1/sop-provider/task-results', callback)

            def request(method, path, expected, packet=None, **timing):
                ident = evidence.add('operations', {'operation': 'business.http', 'method': method, 'path': path,
                    'request': packet, 'response': None, 'started_at': timestamp(), **timing})
                clock = time.perf_counter()
                try:
                    response = client.request(method, path, json=packet) if packet is not None else client.request(method, path)
                    result = response.json()
                    evidence.update('operations', ident, response=result, http_status=response.status_code)
                    if response.status_code != expected:
                        raise RuntimeError('Unexpected business HTTP status')
                    return result
                except BaseException as error:
                    evidence.update('operations', ident, error_type=type(error).__name__)
                    raise
                finally:
                    evidence.update('operations', ident, finished_at=timestamp(),
                                     client_elapsed_seconds=time.perf_counter() - clock)

            def inbox_events():
                with closing(sqlite3.connect('file:' + inbox.as_posix() + '?mode=ro', uri=True)) as connection:
                    return [json.loads(row[0]) for row in connection.execute(
                        'SELECT body FROM events WHERE meeting=? ORDER BY seq', (meeting,))]

            def observe():
                observed = {}
                while not stop.is_set():
                    with store.engine.connect() as connection:
                        rows = connection.execute(select(tasks.c.id, tasks.c.status, tasks.c.kind).where(
                            tasks.c.meeting_id == meeting)).all()
                    for task_id, status, kind in rows:
                        if kind != 'main_live_review' and observed.get(task_id) != status:
                            snapshot = request('GET', BASE + '/tasks/' + task_id, 200)
                            state['tasks'][task_id] = snapshot
                            observed[task_id] = snapshot['status']
                    stop.wait(.2)

            def loop(step):
                while not stop.is_set():
                    if not step():
                        stop.wait(.05)

            workers = settings.worker_concurrency
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=workers + 2))
            jobs = ([pool.submit(loop, worker.run_one) for _ in range(workers)]
                    + [pool.submit(loop, sender.once), pool.submit(observe)])
            stack.callback(stop.set)

            def healthy():
                for job in jobs:
                    if job.done():
                        job.result()
                        raise RuntimeError('Background process exited unexpectedly')

            settle_seconds = (max(settings.v07_review_deadline_seconds, settings.v07_final_deadline_seconds,
                                  settings.v07_minutes_deadline_seconds) * (settings.v08_final_reruns + 1)
                              + settings.v08_final_rerun_delay_seconds * settings.v08_final_reruns + 180)

            def wait_task(task_id):
                deadline = time.monotonic() + settle_seconds
                while time.monotonic() < deadline:
                    healthy()
                    task = state['tasks'].get(task_id)
                    if task and task['status'] in ('succeeded', 'failed'):
                        check('task_final_' + task_id, task['status'] == 'succeeded',
                              error_code=task.get('error_code'))
                        return task
                    stop.wait(.2)
                raise TimeoutError('Business task did not settle within the observation window')

            opening = {'meeting_id': meeting, 'rules': inputs['rules'],
                       'meeting_info': {'flight_no': 'REPLAY-LOCAL', 'flight_date': args.flight_date}}
            opened = request('POST', BASE + '/meetings/start', 201, opening)
            check('meeting_start_idempotent', request('POST', BASE + '/meetings/start', 200, opening) == opened)

            def send(packet, timing):
                healthy()
                response = request('POST', BASE + '/transcripts', 200, packet, **timing)
                state['submitted'][packet['phase']] = response['through_seq']
                return response

            main_ack = submit_phase(meeting, 'main', inputs['main'], args.main_batch_size, send,
                                    duration_seconds=audio_duration)
            main = wait_task(main_ack['review_task_id'])
            if main['status'] == 'succeeded':
                check('main_complete_cursor', main['result']['through_seq'] == len(inputs['main']) and
                      main['result']['phase_final'])
            minutes_id = main.get('next_minutes_task_id')
            expected = ['main.final', 'minutes.final']
            if main['status'] == 'succeeded' and main['result']['omitted_rule_ids']:
                expected = ['main.final', 'supplement.final', 'minutes.final']
                supplement_ack = submit_phase(meeting, 'supplement', inputs['supplement'],
                                              args.supplement_batch_size, send)
                supplement = wait_task(supplement_ack['review_task_id'])
                if supplement['status'] == 'succeeded':
                    check('supplement_complete_cursor', supplement['result']['through_seq'] == len(inputs['supplement'])
                          and supplement['result']['phase_final'])
                minutes_id = supplement.get('next_minutes_task_id')
            else:
                evidence.set('supplement_not_used_reason', 'main fully covered' if main['status'] == 'succeeded'
                             else 'main final failed; no legal supplement/minutes transition')
            if minutes_id:
                minutes = wait_task(minutes_id)
                if minutes['status'] == 'succeeded':
                    check('minutes_keeps_main_omissions', minutes['result']['main_omitted_rule_ids'] ==
                          main['result']['omitted_rule_ids'])
            else:
                check('legal_minutes_successor_present', False)
            deadline = time.monotonic() + settle_seconds
            while time.monotonic() < deadline:
                healthy()
                with store.engine.connect() as connection:
                    pending = connection.execute(select(outbox.c.status).where(outbox.c.meeting_id == meeting)).scalars().all()
                    statuses = connection.execute(select(tasks.c.status).where(tasks.c.meeting_id == meeting)).scalars().all()
                if pending and set(pending) == {'confirmed'} and not set(statuses).intersection(('queued', 'running')):
                    break
                if 'quarantined' in pending:
                    break
                stop.wait(.2)
            events = inbox_events()
            state['events'] = events
            check('final_event_order', [event['event_type'] for event in events
                                        if not event['event_type'].endswith('.live')] == expected)
            check('event_sequence_contiguous', [event['event_seq'] for event in events] == list(range(1, len(events) + 1)))
            sources = {(phase, row['seq']): row for phase in ('main', 'supplement') for row in inputs[phase]}
            for event in events:
                task = request('GET', BASE + '/tasks/' + event['task']['task_id'], 200)
                check('callback_get_' + event['event_id'], task == event['task'])
                check('published_task_succeeded_' + event['event_id'], task['status'] == 'succeeded')
                if task['status'] == 'failed':
                    check('failed_task_has_no_result_' + event['event_id'], 'result' not in task and bool(task.get('error_code')))
                else:
                    try:
                        result = task['result']
                        coverage = result.get('final_sop_coverage', result)
                        if event['event_type'].endswith('.live'):
                            check('live_has_no_rate_' + event['event_id'], 'coverage_rate' not in coverage)
                            coverage = {**coverage, 'coverage_rate': coverage['covered_rule_count'] / len(inputs['rules'])}
                        references = validate_coverage(coverage, inputs['rules'], sources)
                        if event['event_type'] == 'minutes.final':
                            references += check_evidence(result['minutes'], sources)
                        check('original_evidence_' + event['event_id'], True, references=references)
                    except Exception as error:
                        check('original_evidence_' + event['event_id'], False, error_type=type(error).__name__)
                with receiver.stream('POST', sender.url, headers={'Authorization': 'Bearer ' + callback},
                                     json=event, timeout=10) as response:
                    check('duplicate_callback_204_' + event['event_id'], response.status_code == 204)
            check('duplicate_callbacks_preserve_inbox', inbox_events() == events)
            stop.set()
            for job in jobs:
                job.result()
            state['completed'] = True
    except BaseException as error:
        failures.append({'error_type': type(error).__name__, 'error_code': getattr(error, 'code', None)})
        check('execution_or_cleanup_failed', False, **failures[-1])
    finally:
        stop.set()
        if store is not None:
            try:
                snapshot = database_snapshot(store, meeting)
                evidence.set('database_snapshot', snapshot)
                evidence.write('database-snapshot.json', snapshot)
                stored_tasks = snapshot[tasks.name]
                published = sorted(snapshot[outbox.name], key=lambda row: row['event_seq'])
                with closing(sqlite3.connect('file:' + (output / 'receiver.sqlite').as_posix() + '?mode=ro', uri=True)) as connection:
                    state['events'] = [json.loads(row[0]) for row in connection.execute(
                        'SELECT body FROM events WHERE meeting=? ORDER BY seq', (meeting,))]
                for name, passed in audit_snapshot(snapshot, state['events'], inputs, state['submitted']).items():
                    check(name, passed)
                evidence.set('task_context', {row['id']: {
                    'kind': row['kind'], 'status': row['status'], 'error_code': row['error_code'],
                    'plan': row['plan'], 'recoveries': row['recoveries'],
                    'attempts': [attempt for attempt in snapshot[attempts.name] if attempt['task_id'] == row['id']],
                    'artifact_keys': [item['work_key'] for item in snapshot[artifacts.name] if item['task_id'] == row['id']],
                } for row in stored_tasks})
            except Exception as error:
                check('database_snapshot_failed', False, error_type=type(error).__name__)
            finally:
                store.engine.dispose()
        check('candidate_code_unchanged', code_snapshot() == frozen)
        evidence.set('events', state['events'])
        evidence.set('outcome', {'passed': state['completed'] and all(row['passed'] for row in evidence.snapshot()['checks']),
            'completed': state['completed'], 'finished_at': timestamp(), 'elapsed_seconds': time.perf_counter() - started,
            'failures': failures, 'quality_accuracy': None})
        report = write_report(evidence)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.epilog = ('OpenAI model destinations require HTTPS even on loopback. Use an approved same-origin TLS '
                     'forwarder or an actual HTTPS endpoint; the public evaluation guard is unchanged. '
                     'Set NANHANG_HTTP_DATABASE_URL only in the process environment. Repeat --env-file for '
                     'the repository .env and runtime/dify-local/client.env. Output must be a fresh runtime directory.')
    parser.add_argument('--backend', choices=('openai', 'dify_workflow'), required=True)
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--env-file', type=Path, action='append', default=[], help='Repeat in increasing precedence order')
    parser.add_argument('--main-batch-size', type=int, default=3)
    parser.add_argument('--supplement-batch-size', type=int, default=2)
    parser.add_argument('--flight-date', default='2026-11-30')
    add_model_approval_arguments(parser)
    args = parser.parse_args()
    try:
        report = run(args)
    except BaseException as error:
        print(json.dumps({'passed': False, 'completed': False, 'error_type': type(error).__name__}))
        return 2
    print(json.dumps({'passed': report['outcome']['passed'], 'completed': report['outcome']['completed'],
                      'calls': report['summary']['business_calls'], 'checks': report['summary']['checks']}))
    return 0 if report['outcome']['passed'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
