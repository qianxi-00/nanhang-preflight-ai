"""Build the official image and run isolated, synthetic V0.8 Compose acceptance.

Run with Python's standard library: python evals/sop_review/v08_synthetic_e2e.py
Select --backend openai (default) or dify_workflow; both use the local fake gateway.
Requires Docker Compose >=2.30.0, a local postgres:16-alpine image and OpenSSL.
Only disposable internal networks are used, with no published host ports. Containers,
networks, PostgreSQL volume and the unique image tag are removed even on failure.
Private generated configuration, TLS and evidence remain under .runtime/.
This verifies synthetic integration, not real-model quality or production readiness.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from time import monotonic, sleep
import traceback
from urllib.parse import urlsplit
from uuid import uuid4


BASE = '/api/v1/sop'
CALLBACK = '/api/v1/sop-provider/task-results'
DIFY_WORKFLOW_ID = '00000000-0000-4000-8000-000000000008'
DIFY_PROFILE_ID = 'synthetic-offline-v1'
OUTPUT_TOKENS = 64_000
DATABASE_AUDIT = '''import json,sys
from sqlalchemy import select
from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_store import Store,tasks,attempts,outbox
store=Store(Settings().database_url)
with store.engine.connect() as conn:
    rows=[dict(row) for row in conn.execute(select(tasks).where(tasks.c.meeting_id==sys.argv[1])).mappings()]
    for row in rows:
        row['attempts']=[dict(item) for item in conn.execute(select(attempts).where(
            attempts.c.task_id==row['id']).order_by(attempts.c.started_at)).mappings()]
    events=[dict(row) for row in conn.execute(select(outbox).where(
        outbox.c.meeting_id==sys.argv[1]).order_by(outbox.c.event_seq)).mappings()]
print(json.dumps(dict(tasks=rows,outbox=events)))
'''
INBOX_AUDIT = '''import json,sqlite3,sys
with sqlite3.connect('file:/inbox/events.sqlite?mode=ro',uri=True) as db:
    events=[json.loads(row[0]) for row in db.execute(
        'SELECT body FROM events WHERE meeting=? ORDER BY seq',(sys.argv[1],))]
    row=db.execute('SELECT event FROM projection WHERE meeting=?',(sys.argv[1],)).fetchone()
print(json.dumps(dict(events=events,projection=row[0] if row else None)))
'''
HTTP_REQUEST = '''import json,ssl,sys
from urllib.error import HTTPError,URLError
from urllib.request import build_opener,HTTPSHandler,ProxyHandler,Request
value=json.load(sys.stdin)
headers={'Content-Type':'application/json'}
if value['credential']:
    headers['Authorization']='Bearer '+value['credential']
request=Request(value['url'],data=json.dumps(value['body'],ensure_ascii=False).encode() if value['body'] is not None else None,
                headers=headers)
opener=build_opener(ProxyHandler({}),HTTPSHandler(context=ssl.create_default_context(cafile='/run/tls/ca.crt')))
try:
    with opener.open(request,timeout=10) as response:
        status,raw=response.status,response.read()
except HTTPError as exc:
    status,raw=exc.code,exc.read()
except (URLError,TimeoutError):
    status,raw=0,b''
print(json.dumps(dict(status=status,body=json.loads(raw) if raw else None)))
'''


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def fingerprint(root):
    digest = hashlib.sha256()
    paths = [root / name for name in ('Dockerfile', 'pyproject.toml', 'uv.lock')]
    paths += sorted((root / 'src').rglob('*.py'))
    for path in paths:
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


class Acceptance:
    def __init__(self, timeout, backend='openai'):
        require(backend in ('openai', 'dify_workflow'), 'Unsupported synthetic backend')
        self.backend = backend
        self.model_binding = ({'backend': 'openai'} if backend == 'openai' else dict(
            backend='dify_workflow', base='http://gateway:8080/v1', workflow_id=DIFY_WORKFLOW_ID,
            profile_id=DIFY_PROFILE_ID, contract='nanhang-model-v1'))
        self.root = Path(__file__).resolve().parents[2]
        self.project = 'sop-synthetic-' + datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S') + '-' + uuid4().hex[:8]
        self.runtime = self.root / '.runtime' / self.project
        self.runtime.mkdir(parents=True)
        self.tls = self.runtime / 'tls'
        self.tls.mkdir()
        (self.runtime / 'inbox').mkdir()
        self.timeout = timeout
        self.inbound = 'synthetic-inbound-' + uuid4().hex
        self.outbound = 'synthetic-receiver-' + uuid4().hex
        self.password = uuid4().hex
        self.image = 'nanhang-sop-v08:' + self.project
        allowed = {'PATH', 'PATHEXT', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'TEMP', 'TMP', 'USERPROFILE',
                   'APPDATA', 'LOCALAPPDATA', 'PROGRAMDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)',
                   'HOMEDRIVE', 'HOMEPATH', 'DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_CONFIG',
                   'DOCKER_CERT_PATH', 'DOCKER_TLS_VERIFY', 'NUMBER_OF_PROCESSORS'}
        self.environment = {name: value for name, value in os.environ.items() if name.upper() in allowed}
        self.environment.update(PYTHONUNBUFFERED='1', DOCKER_BUILDKIT='1')
        self.compose = ['docker', 'compose', '--project-name', self.project,
                        '--env-file', str(self.runtime / 'compose.env'),
                        '--file', str(self.root / 'deploy' / 'compose.v08.yaml'),
                        '--file', str(self.runtime / 'override.yaml')]
        self.report = dict(project=self.project, evidence=str(self.runtime), scope='synthetic-compose-e2e',
                           result='running', cases=[], paid_models=False, business_receiver=False,
                           backend=backend, model_binding=self.model_binding, output_tokens=OUTPUT_TOKENS)
        self.configured = False
        self.built = False

    def redact(self, text):
        for value in (self.inbound, self.outbound, self.password):
            text = text.replace(value, '[synthetic-secret-redacted]')
        return text

    def command(self, arguments, *, log=None, timeout=120, stdin=None):
        if log:
            path = self.runtime / log
            with path.open('w', encoding='utf-8') as output:
                result = subprocess.run(arguments, cwd=self.root, env=self.environment, stdout=output,
                                        stderr=subprocess.STDOUT, text=True, timeout=timeout, check=False)
            contents = self.redact(path.read_text(encoding='utf-8', errors='replace'))
            path.write_text(contents, encoding='utf-8')
        else:
            result = subprocess.run(arguments, cwd=self.root, env=self.environment, capture_output=True,
                                    text=True, encoding='utf-8', errors='replace', timeout=timeout, check=False, input=stdin)
            contents = self.redact(result.stdout + result.stderr)
        if result.returncode:
            raise RuntimeError(f'Command failed ({result.returncode}): {arguments[:4]}\n{contents[-6000:]}')
        return contents

    def docker_compose(self, *arguments, **options):
        return self.command([*self.compose, *arguments], **options)

    def write_env(self, filename, values):
        (self.runtime / filename).write_text(''.join(f'{name}={value}\n' for name, value in values.items()), encoding='utf-8')

    def configure(self):
        print(f'Preparing {self.project}; evidence: {self.runtime}', flush=True)
        context = json.loads(self.command(['docker', 'context', 'inspect']))[0]
        for endpoint in (context['Endpoints']['docker']['Host'], self.environment.get('DOCKER_HOST')):
            if endpoint:
                parsed = urlsplit(endpoint)
                require(parsed.scheme in ('unix', 'npipe') or parsed.scheme in ('tcp', 'http', 'https')
                        and parsed.hostname in ('127.0.0.1', 'localhost', '::1'), 'Use a local Docker daemon only')
        openssl = shutil.which('openssl')
        if not openssl:
            candidate = Path('C:/Program Files/Git/usr/bin/openssl.exe')
            openssl = str(candidate) if candidate.is_file() else None
        require(openssl is not None, 'OpenSSL is required to generate local disposable TLS')
        config = self.tls / 'openssl.cnf'
        config.write_text('''[req]
distinguished_name=dn
prompt=no
[dn]
CN=synthetic-compose
[ca]
basicConstraints=critical,CA:TRUE
keyUsage=critical,keyCertSign,cRLSign
[server]
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:api,DNS:receiver,IP:127.0.0.1
''', encoding='ascii')
        self.command([openssl, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                      '-config', str(config), '-extensions', 'ca', '-keyout', str(self.tls / 'ca.key'),
                      '-out', str(self.tls / 'ca.crt')], log='tls-ca.log')
        self.command([openssl, 'req', '-new', '-newkey', 'rsa:2048', '-nodes', '-config', str(config),
                      '-keyout', str(self.tls / 'server.key'), '-out', str(self.tls / 'server.csr')], log='tls-request.log')
        self.command([openssl, 'x509', '-req', '-in', str(self.tls / 'server.csr'),
                      '-CA', str(self.tls / 'ca.crt'), '-CAkey', str(self.tls / 'ca.key'), '-CAcreateserial',
                      '-days', '1', '-extfile', str(config), '-extensions', 'server',
                      '-out', str(self.tls / 'server.crt')], log='tls-server.log')
        os.chmod(self.tls / 'server.key', 0o644)
        self.write_env('compose.env', dict(SOP_V08_BUILD_TAG=self.project, SOP_V08_RUNTIME_DIR=self.runtime.as_posix(),
                       SOP_V08_TLS_DIR=self.tls.as_posix(), SOP_V08_MODEL_ENV=(self.runtime / 'model.env').as_posix(),
                       SOP_V08_DB_NETWORK=self.project + '_database', SOP_V08_BIND='127.0.0.1'))
        self.write_env('database.env', dict(DATABASE_URL=f'postgresql+psycopg://synthetic:{self.password}@db:5432/synthetic'))
        model_env = dict(MODEL_BACKEND=self.backend,
                       MODEL_BASE_URL='http://gateway:8080/v1' if self.backend == 'openai' else '', MODEL_NAME='synthetic-offline',
                       MODEL_API_KEY='', MODEL_TIMEOUT_SECONDS=10, WORKER_CONCURRENCY=1,
                       V07_MODEL_OUTPUT_TOKENS=OUTPUT_TOKENS,
                       V07_MODEL_STRUCTURE='auto', V07_MODEL_RETRIES=0, V07_LEASE_SECONDS=30,
                       V08_FINAL_RERUNS=1, V08_FINAL_RERUN_DELAY_SECONDS=15)
        if self.backend == 'dify_workflow':
            model_env.update(DIFY_BASE_URL='http://gateway:8080/v1', DIFY_API_KEY='offline-app-key',
                             DIFY_WORKFLOW_ID=DIFY_WORKFLOW_ID, DIFY_PROFILE_ID=DIFY_PROFILE_ID,
                             DIFY_USER='synthetic-compose', DIFY_CA_FILE='')
        self.write_env('model.env', model_env)
        self.write_env('api.env', dict(model_env, SERVICE_TOKEN=self.inbound, MAIN_REVIEW_MIN_SEGMENTS=20,
                       SUPPLEMENT_REVIEW_MIN_SEGMENTS=1, MAIN_REVIEW_MAX_WAIT_SECONDS=180,
                       SUPPLEMENT_REVIEW_MAX_WAIT_SECONDS=30))
        self.write_env('sender.env', dict(SOP_RESULT_URL='https://receiver:8443' + CALLBACK,
                       SOP_RESULT_TOKEN=self.outbound, SOP_RESULT_CA_FILE='/run/ca.crt'))
        self.write_env('receiver.env', dict(SOP_TEST_INBOX='/inbox/events.sqlite', SOP_RESULT_TOKEN=self.outbound))
        self.write_env('postgres.env', dict(POSTGRES_USER='synthetic', POSTGRES_PASSWORD=self.password,
                       POSTGRES_DB='synthetic'))
        env = dict(HTTP_PROXY='', HTTPS_PROXY='', ALL_PROXY='', http_proxy='', https_proxy='', all_proxy='',
                   NO_PROXY='*', no_proxy='*', OPENAI_API_KEY='', LANGSMITH_API_KEY='',
                   LANGCHAIN_API_KEY='', LANGSMITH_TRACING='false', LANGCHAIN_TRACING_V2='false')
        services = '\n'.join(f'  {name}:\n    restart: "no"\n    pull_policy: never\n'
                             f'    environment: {json.dumps(env)}\n' +
                             ('    ports: !reset []\n' if name in ('api', 'receiver') else '')
                             for name in ('api', 'sender', 'receiver'))
        override = f'''services:
{services}
  migrate:
    restart: "no"
    pull_policy: never
    environment: {json.dumps(env)}
    depends_on:
      db: {{condition: service_healthy}}
  worker:
    restart: "no"
    pull_policy: never
    environment: {json.dumps(env)}
    depends_on:
      gateway: {{condition: service_healthy}}
  db:
    image: postgres:16-alpine
    pull_policy: never
    restart: "no"
    env_file:
      - path: {json.dumps((self.runtime / 'postgres.env').as_posix())}
        format: raw
    networks: [database]
    volumes: [pgdata:/var/lib/postgresql/data]
    healthcheck:
      test: [CMD-SHELL, "pg_isready -U synthetic -d synthetic"]
      interval: 1s
      timeout: 3s
      retries: 30
  gateway:
    image: {self.image}
    pull_policy: never
    restart: "no"
    environment: {json.dumps(env)}
    networks: [candidate]
    volumes:
      - "./evals/sop_review:/app/acceptance:ro"
      - "${{SOP_V08_TLS_DIR}}:/run/tls:ro"
    command: [python, /app/acceptance/v08_synthetic_e2e_gateway.py]
    healthcheck:
      test: [CMD, python, -c, "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz',timeout=2)"]
      interval: 1s
      timeout: 3s
      retries: 20
networks:
  candidate:
    internal: true
  database:
    external: !reset null
    internal: true
volumes:
  pgdata: {{}}
'''
        (self.runtime / 'override.yaml').write_text(override, encoding='utf-8')
        config = json.loads(self.docker_compose('config', '--format', 'json'))
        require(all(item.get('internal') and not item.get('external') for item in config['networks'].values()),
                'Both runtime networks must be owned and internal')
        for service in config['services'].values():
            require(not service.get('env_file'), 'Compose must resolve only generated env files')
            require(not service.get('ports'), 'Internal runtime must not publish host ports')
            actual = service.get('environment', {})
            for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'OPENAI_API_KEY', 'LANGSMITH_API_KEY'):
                require(not actual.get(name), f'Runtime must not inherit {name}')
        for name in ('api', 'worker'):
            actual = config['services'][name]['environment']
            require(all(str(actual.get(key)) == str(value) for key, value in model_env.items()),
                    f'The {name} must freeze and use only the selected disposable model configuration')
        require(not self.command(['docker', 'ps', '-aq', '--filter', 'label=com.docker.compose.project=' + self.project]).strip(),
                'Refusing to reuse an existing Compose project')
        self.configured = True
        self.report.update(git_head=self.command(['git', 'rev-parse', 'HEAD']).strip(),
                           source_sha256=fingerprint(self.root), compose=self.command(['docker', 'compose', 'version']).strip(),
                           isolation=dict(internal_networks=True, published_host_ports=False,
                                          inherited_keys=False, inherited_proxies=False))

    def launch(self):
        print('Building the official Dockerfile (no development/test dependencies)', flush=True)
        self.docker_compose('--progress', 'plain', 'build', 'api', log='build.log', timeout=600)
        self.built = True
        require(fingerprint(self.root) == self.report['source_sha256'], 'Source changed during build; rerun against a stable source tree')
        self.report['image_id'] = self.command(['docker', 'image', 'inspect', '--format', '{{.Id}}', self.image]).strip()
        print('Starting private PostgreSQL / API / Worker / Sender / strict Receiver / HTTP gateway', flush=True)
        self.docker_compose('up', '-d', '--no-build', log='up.log', timeout=180)
        self.api = 'https://api:8443'
        self.receiver = 'https://receiver:8443'
        self.gateway = 'http://gateway:8080'
        self.report['endpoints'] = dict(api=self.api, receiver=self.receiver, gateway=self.gateway,
                                       driver_transport='docker exec stdin; real HTTP/TLS inside candidate network')
        for endpoint in (self.api, self.receiver, self.gateway):
            self.wait(lambda: self.health(endpoint), 'TLS/process readiness: ' + endpoint)
        self.wait(lambda: self.metrics()['counts'].get('probe', 0) >= 1, self.backend + ' structured model probe')
        self.verify_runtime_isolation()

    def http(self, endpoint, path, body=None, *, credential=None, expected=200):
        result = json.loads(self.docker_compose('exec', '-T', 'gateway', 'python', '-c', HTTP_REQUEST,
                            stdin=json.dumps(dict(url=endpoint + path, body=body, credential=credential))))
        require(result['status'] == expected,
                f'{path}: expected HTTP {expected}, got {result["status"]}: {str(result["body"])[:1000]}')
        return result['body']

    def health(self, endpoint):
        try:
            return self.http(endpoint, '/healthz')['status'] == 'ok'
        except (TimeoutError, AssertionError):
            return False

    def wait(self, operation, label):
        deadline = monotonic() + self.timeout
        while monotonic() < deadline:
            value = operation()
            if value:
                return value
            sleep(0.35)
        raise TimeoutError('Timed out waiting for ' + label)

    def metrics(self):
        return self.http(self.gateway, '/metrics')

    def control(self, mode):
        return self.http(self.gateway, '/control', {'mode': mode})

    def database(self, meeting):
        return json.loads(self.docker_compose('exec', '-T', 'api', 'python', '-c', DATABASE_AUDIT, meeting))

    def inbox(self, meeting):
        return json.loads(self.docker_compose('exec', '-T', 'receiver', 'python', '-c', INBOX_AUDIT, meeting))

    def verify_model_plans(self, snapshot):
        for task in snapshot['tasks']:
            plan = task['plan'] or {}
            require(plan.get('model_binding') == self.model_binding, 'Frozen task model binding changed')
            require(plan.get('model') == 'synthetic-offline', 'Frozen task model changed')
            require(plan.get('limits', {}).get('output') == OUTPUT_TOKENS, 'Frozen task output budget changed')

    def events(self, meeting, count):
        return self.wait(lambda: (value if len((value := self.inbox(meeting))['events']) >= count else None),
                         f'{meeting}: {count} strict receiver events')['events']

    def verify_runtime_isolation(self):
        networks = json.loads(self.command(['docker', 'network', 'inspect', self.project + '_candidate',
                                           self.project + '_database']))
        require(all(row['Internal'] for row in networks), 'Actual Docker networks must be internal')
        containers = self.docker_compose('ps', '-aq').split()
        states = json.loads(self.command(['docker', 'inspect', *containers]))
        for row in states:
            require(row['Config']['Labels']['com.docker.compose.project'] == self.project, 'Foreign container in project')
            service = row['Config']['Labels']['com.docker.compose.service']
            require(set(row['NetworkSettings']['Networks']) <= {self.project + '_candidate', self.project + '_database'},
                    'Container attached to a foreign network')
            if service != 'db':
                require(row['Image'] == self.report['image_id'], 'All application processes must use the official built image')
            require(not any(row['NetworkSettings']['Ports'].values()), 'An internal container published a host port')
        self.report['runtime_isolation_verified'] = True

    def start_meeting(self, meeting):
        rule = dict(id='r1', name='合成协作确认', sopStage='协作确认', itemCategory='协作确认', ruleType='base',
                    slot='强制必讲', riskLevel='中', coverageMode='all', recognitionPrompt='确认核对岗位及清点',
                    recognitionPoints=[dict(name=name, description='明确确认' + name) for name in ('核对岗位', '清点')],
                    source='合成端到端验收', schemaVersion='sop-v3', enabled=True)
        payload = dict(meeting_id=meeting, rules=[rule], meeting_info=dict(flight_no='SYN-E2E', flight_date='2026-12-02'))
        initial = self.http(self.api, BASE + '/meetings/start', payload, credential=self.inbound, expected=201)
        require(self.http(self.api, BASE + '/meetings/start', payload, credential=self.inbound) == initial,
                'Exact meeting start replay changed the receipt')

    def feed(self, meeting, phase, text, *, final=True):
        payload = dict(meeting_id=meeting, phase=phase, batch_id=phase + ('-final' if final else '-live'),
                       is_final=final, segments=[dict(segment_id=phase + '-1', seq=1, text=text, speaker_id=None)] if text else [])
        receipt = self.http(self.api, BASE + '/transcripts', payload, credential=self.inbound)
        require(self.http(self.api, BASE + '/transcripts', payload, credential=self.inbound) == {**receipt, 'ack': 'duplicate'},
                'Transcript replay changed the receipt')
        return receipt

    def get_task(self, task):
        return self.http(self.api, BASE + '/tasks/' + task, credential=self.inbound)

    def skip(self, meeting, *, expected=202):
        return self.http(self.api, BASE + '/meetings/' + meeting + '/minutes/generate',
                         {'supplement_used': False}, credential=self.inbound, expected=expected)

    def run_case(self, name):
        print('Running synthetic case: ' + name, flush=True)
        meeting = self.project + '-' + name
        self.control('invalid_minutes' if name in ('recover_after_restart', 'persistent_failure') else 'healthy')
        before = self.metrics()['counts']
        self.start_meeting(meeting)
        question = '备用终端的位置是哪里？'
        text = ('已确认核对岗位并完成清点。' if name == 'no_supplement' else
                question if name in ('recover_after_restart', 'persistent_failure') else '已确认核对岗位。')
        receipt = self.feed(meeting, 'main', text)
        main_event = self.events(meeting, 1)[0]
        require(main_event['task']['task_id'] == receipt['review_task_id'], 'Main callback changed task ID')
        require(main_event['task']['status'] == 'succeeded', 'Main review failed')
        kinds = ['main.final']
        if name == 'with_supplement':
            require(main_event['task']['result']['omitted_rule_ids'] == ['r1'], 'Synthetic main omission was lost')
            live = self.feed(meeting, 'supplement', '补录确认清点。', final=False)
            live_event = self.events(meeting, 2)[1]
            require(live_event['task']['task_id'] == live['review_task_id'], 'Supplement live callback changed task ID')
            require('coverage_rate' not in live_event['task']['result'], 'Live supplement exposed coverage_rate')
            final = self.feed(meeting, 'supplement', None)
            final_event = self.events(meeting, 3)[2]
            require(final_event['task']['task_id'] == final['review_task_id'], 'Supplement seal callback changed task ID')
            require(final_event['task']['status'] == 'succeeded', 'Supplement seal failed')
            require(final_event['task']['result']['coverage_rate'] == 1, 'Supplement did not fill the missing point')
            minutes_id = final_event['task']['next_minutes_task_id']
            kinds += ['supplement.live', 'supplement.final']
        elif name == 'no_supplement':
            require(main_event['task']['result']['coverage_rate'] == 1, 'Synthetic complete main was not covered')
            minutes_id = main_event['task']['next_minutes_task_id']
        else:
            require('next_minutes_task_id' not in main_event['task'], 'An incomplete main auto-enqueued minutes')
            minutes_id = self.skip(meeting)['task_id']
        case = dict(name=name, meeting_id=meeting, minutes_task_id=minutes_id)
        self.report['cases'].append(case)
        if name == 'recover_after_restart':
            def requeued():
                snapshot = self.database(meeting)
                task = next(row for row in snapshot['tasks'] if row['id'] == minutes_id)
                require(task['status'] != 'failed', 'Minutes failed before recovery could be injected')
                return snapshot if task['status'] == 'queued' and len((task['plan'] or {}).get('reruns', [])) == 1 else None
            snapshot = self.wait(requeued, 'first semantic failure to requeue the same minutes task')
            initial = next(row for row in snapshot['tasks'] if row['id'] == minutes_id)
            frozen = {key: value for key, value in initial['plan'].items() if key != 'reruns'}
            require(initial['attempts'][0]['outcome'] == 'INVALID_EVIDENCE', 'Failure injection missed semantic validation')
            require(not any(row['task_id'] == minutes_id for row in snapshot['outbox']), 'An intermediate failed event escaped')
            require(len(self.inbox(meeting)['events']) == 1, 'Intermediate minutes callback escaped')
            retry_before = self.metrics()['counts']
            container = self.docker_compose('ps', '-q', 'worker').strip()
            started = self.command(['docker', 'inspect', '--format', '{{.State.StartedAt}}', container]).strip()
            self.docker_compose('stop', '--timeout', '5', 'worker', log='recovery-worker-stop.log')
            self.control('healthy')
            self.docker_compose('start', 'worker', log='recovery-worker-start.log')
            require(self.command(['docker', 'inspect', '--format', '{{.State.StartedAt}}', container]).strip() != started,
                    'Independent worker process did not restart')
            case['worker_restarted'] = True
            case['intermediate_failed_event_absent'] = True
        kinds += ['minutes.final']
        published = self.events(meeting, len(kinds))
        require([event['event_type'] for event in published] == kinds, 'Unexpected receiver event sequence')
        require([event['event_seq'] for event in published] == list(range(1, len(kinds) + 1)), 'Receiver sequence has gaps')
        terminal = published[-1]['task']
        require(terminal['task_id'] == minutes_id, 'Minutes callback changed task ID')
        require(terminal['status'] == ('failed' if name == 'persistent_failure' else 'succeeded'),
                'Unexpected minutes terminal status: ' + json.dumps(terminal, ensure_ascii=False))
        require(len({event['event_id'] for event in published}) == len(kinds), 'Duplicate event ID')
        for event in published:
            require(event['schema_version'] == '1', 'Unexpected callback schema version')
            require(self.get_task(event['task']['task_id']) == event['task'], 'GET and callback terminal objects differ')
            self.http(self.receiver, CALLBACK, event, credential=self.outbound, expected=204)
        require(self.inbox(meeting)['events'] == published, 'Identical HTTP callback replay duplicated inbox rows')
        projected = published[-2] if terminal['status'] == 'failed' else published[-1]
        require(self.inbox(meeting)['projection'] == projected['event_id'], 'Receiver projection references an unexpected event')
        self.http(self.receiver, CALLBACK, {}, credential=self.outbound, expected=400)
        self.http(self.receiver, CALLBACK, published[-1], credential=self.inbound, expected=401)
        if name not in ('no_supplement', 'with_supplement'):
            require(self.skip(meeting, expected=200) == terminal, 'Manual generation replay created a new terminal task')
        def acknowledged():
            value = self.database(meeting)
            return value if all(row['status'] == 'confirmed' for row in value['outbox']) else None
        snapshot = self.wait(acknowledged, 'Sender acknowledgement settlement')
        self.verify_model_plans(snapshot)
        task = next(row for row in snapshot['tasks'] if row['id'] == minutes_id)
        require(sum(row['kind'] == 'minutes_generate' for row in snapshot['tasks']) == 1, 'Recovery created another minutes task')
        require([row['body'] for row in snapshot['outbox']] == published, 'PostgreSQL outbox differs from receiver inbox')
        if name in ('recover_after_restart', 'persistent_failure'):
            require(len(task['plan']['reruns']) == 1, 'Semantic retry did not respect its single-rerun bound')
            require([row['outcome'] for row in task['attempts']] == ['INVALID_EVIDENCE', terminal['status']
                    if terminal['status'] == 'succeeded' else 'INVALID_EVIDENCE'], 'Unexpected PostgreSQL attempt outcomes')
        if name == 'recover_after_restart':
            require({key: value for key, value in task['plan'].items() if key != 'reruns'} == frozen,
                    'Retry changed the frozen task plan')
            after = self.metrics()['counts']
            require(after.get('minutes.scan', 0) > retry_before.get('minutes.scan', 0), 'Retry never refreshed invalid semantic work')
            require({key: value for key, value in after.items() if key.startswith('coverage.')} ==
                    {key: value for key, value in retry_before.items() if key.startswith('coverage.')},
                    'Retry unnecessarily repeated independently valid coverage work')
            case['frozen_plan_preserved'] = True
            case['valid_coverage_reused'] = True
            case['fresh_minutes_scans_after_retry'] = after.get('minutes.scan', 0) - retry_before.get('minutes.scan', 0)
        if name == 'persistent_failure':
            require(terminal['error_code'] == 'INVALID_EVIDENCE' and 'result' not in terminal,
                    'Persistent semantic failure leaked a result or changed its error code')
        case.update(status='passed', events=[dict(event_id=event['event_id'], seq=event['event_seq'],
                    type=event['event_type'], task_id=event['task']['task_id'], status=event['task']['status']) for event in published],
                    attempts=[row['outcome'] for row in task['attempts']], reruns=len(task['plan'].get('reruns', [])),
                    callback_attempts=[row['attempt_count'] for row in snapshot['outbox']],
                    http_model_requests=self.metrics()['counts']['http_requests'] - before.get('http_requests', 0))
        print(f'PASS {name}: {terminal["status"]}, {len(published)} unique ordered events', flush=True)

    def finish_audit(self):
        sleep(1)
        evidence = []
        for case in self.report['cases']:
            inbox = self.inbox(case['meeting_id'])
            require(len(inbox['events']) == len(case['events']), 'Late duplicate callback appeared')
            snapshot = self.database(case['meeting_id'])
            self.verify_model_plans(snapshot)
            require(all(row['status'] in ('succeeded', 'failed') for row in snapshot['tasks']), 'A task remained runnable')
            require(len(snapshot['outbox']) == len(case['events']), 'Late outbox event appeared')
            evidence.append(dict(case=case['name'], postgres=snapshot, receiver=inbox))
        (self.runtime / 'meeting-evidence.json').write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding='utf-8')
        self.report['gateway'] = self.metrics()
        calls = self.report['gateway']['calls']
        require(len(calls) == self.report['gateway']['counts']['http_requests'], 'Model call audit is incomplete')
        require(bool(calls) and all(call['backend'] == self.backend for call in calls), 'Unexpected model backend route')
        require(all(call['output_tokens'] == (512 if call['category'] == 'probe' else OUTPUT_TOKENS) for call in calls),
                'HTTP model output budgets differ from probe or frozen task limits')
        self.report['result'] = 'passed'

    def cleanup(self):
        errors = []
        if self.configured:
            for arguments, log in ((('logs', '--no-color', '--timestamps'), 'processes.log'),
                                   (('ps', '-a', '--format', 'json'), 'containers.log')):
                try:
                    self.docker_compose(*arguments, log=log)
                except Exception as exc:
                    errors.append(self.redact(str(exc)))
            try:
                self.docker_compose('down', '--volumes', '--remove-orphans', '--timeout', '5', log='cleanup.log')
                remaining = dict(containers=self.command(['docker', 'ps', '-aq', '--filter',
                                      'label=com.docker.compose.project=' + self.project]).strip(),
                                 networks=self.command(['docker', 'network', 'ls', '-q', '--filter',
                                      'label=com.docker.compose.project=' + self.project]).strip(),
                                 volumes=self.command(['docker', 'volume', 'ls', '-q', '--filter',
                                      'label=com.docker.compose.project=' + self.project]).strip())
                require(not any(remaining.values()), 'Owned Compose resources survived cleanup: ' + str(remaining))
                self.report['resources_removed'] = True
            except Exception as exc:
                errors.append(self.redact(str(exc)))
        if self.built:
            try:
                self.command(['docker', 'image', 'rm', self.image], log='image-cleanup.log')
                self.report['image_tag_removed'] = True
            except Exception as exc:
                errors.append(self.redact(str(exc)))
        if errors:
            self.report['cleanup_errors'] = errors
            self.report['result'] = 'failed'
        (self.runtime / 'report.json').write_text(self.redact(json.dumps(self.report, indent=2, ensure_ascii=False)), encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend', choices=('openai', 'dify_workflow'), default='openai',
                        help='Text protocol for the local disposable gateway (default: openai)')
    parser.add_argument('--timeout', type=float, default=120, help='Maximum seconds per readiness/event wait')
    arguments = parser.parse_args()
    runner = Acceptance(arguments.timeout, backend=arguments.backend)
    try:
        runner.configure()
        runner.launch()
        for name in ('no_supplement', 'skip_supplement', 'with_supplement', 'recover_after_restart', 'persistent_failure'):
            runner.run_case(name)
        runner.finish_audit()
    except Exception:
        error = runner.redact(traceback.format_exc())
        (runner.runtime / 'failure.log').write_text(error, encoding='utf-8')
        runner.report.update(result='failed', error=error)
        print(error, file=sys.stderr, flush=True)
    finally:
        runner.cleanup()
    print(json.dumps(runner.report, ensure_ascii=False, indent=2), flush=True)
    return 0 if runner.report['result'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
