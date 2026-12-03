import json
import shutil
import ssl
import subprocess
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import sleep
from unittest.mock import patch

import httpx
import pytest
from pydantic import BaseModel

from evals.integration.call_report import Evidence, RecordingTransport, write_report
from evals.integration.real_meeting_replay import (
    audit_snapshot, create_recorded_model, database_target, phase_schedule, qa_recording_factory,
    server, submit_phase, verify_rules_blob,
)
from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_model import model_task
from preflight_ai.platform.sop_v07_store import attempts, artifacts, batches, meetings, outbox, segments, tasks


class Answer(BaseModel):
    items: list[dict]


@contextmanager
def gateway(tmp_path, *, tls=False, delayed=False):
    sent = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.reply({'mode': 'workflow'} if self.path.endswith('/info') else {
                'user_input_form': [
                    {kind: {'variable': name, 'required': True}}
                    for kind, name in [('paragraph', 'system_prompt'), ('paragraph', 'user_content'),
                                       ('number', 'output_tokens')]
                ],
            })

        def do_POST(self):
            packet = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            sent.append((self.path, packet))
            if delayed:
                sleep(.15)
            usage = {'prompt_tokens': 11, 'completion_tokens': 7, 'total_tokens': 18}
            if self.path.endswith('/chat/completions'):
                value = {'id': 'synthetic-completion', 'model': 'synthetic', 'usage': usage,
                         'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {
                             'role': 'assistant', 'content': '{"items":[]}'}}]}
            else:
                value = {'workflow_run_id': 'b0bf6024-90fd-4b78-8cb7-a101416ff9cb', 'data': {
                    'workflow_id': '62a40000-d6e4-46ba-8647-0b655dc56965', 'status': 'succeeded',
                    'elapsed_time': .01, 'outputs': {'text': '{"items":[]}', 'usage': usage,
                    'finish_reason': 'stop', 'profile_id': 'synthetic-v1', 'contract_version': 'nanhang-model-v1'}}}
            self.reply(value)

        def reply(self, value):
            body = json.dumps(value).encode()
            try:
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
                pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    certificate = tmp_path / 'certificate.pem'
    if tls:
        openssl = shutil.which('openssl') or 'C:/Program Files/Git/usr/bin/openssl.exe'
        if not Path(openssl).exists():
            server.server_close()
            pytest.skip('the TLS fixture needs an openssl executable on PATH')
        private_key = tmp_path / 'private-key.pem'
        subprocess.run([openssl, 'req', '-x509', '-newkey', 'rsa:2048',
                        '-nodes', '-keyout', str(private_key), '-out', str(certificate), '-days', '1',
                        '-subj', '/CN=localhost', '-addext', 'subjectAltName=IP:127.0.0.1'],
                       check=True, capture_output=True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, private_key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'{"https" if tls else "http"}://127.0.0.1:{server.server_port}/v1', certificate, sent
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)


def segment(seq, start, end):
    return {'seq': seq, 'segment_id': f'main-{seq}', 'speaker_id': '0', 'text': 'synthetic',
            'audio_start_ms': start, 'audio_end_ms': end}


def test_one_speed_uses_batch_start_and_seals_after_full_tail_without_waiting_for_tasks():
    rows = [segment(1, 0, 200), segment(2, 200, 500), segment(3, 800, 1100)]
    schedule = phase_schedule(rows, 2, duration_seconds=1.2)
    assert [(item['due_seconds'], item['is_final']) for item in schedule] == [(.5, False), (1.1, False), (1.2, True)]
    clock = [50.0]
    observed = []

    def send(packet, timing):
        observed.append((clock[0], packet, timing))
        clock[0] += .1
        return {'through_seq': packet['segments'][-1]['seq'] if packet['segments'] else 3,
                'is_final': packet['is_final'], 'review_task_id': 'still-running'}

    submit_phase('meeting', 'main', rows, 2, send, duration_seconds=1.2,
                 clock=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    assert [round(item[0] - 50, 3) for item in observed] == [.5, 1.1, 1.2]
    assert observed[-1][1]['segments'] == []
    assert all(item[2]['lateness_seconds'] < .0001 for item in observed)
    assert all(item[0] - 50 >= max(row['audio_end_ms'] for row in item[1]['segments']) / 1000 - 1e-9
               for item in observed if item[1]['segments'])


@pytest.mark.parametrize('backend', ['openai', 'dify_workflow'])
def test_dual_model_seams_use_real_http_and_capture_probe_business_io_and_task(tmp_path, backend):
    with gateway(tmp_path, tls=backend == 'openai') as (base, certificate, sent):
        settings = Settings(_env_file=None, model_backend=backend, model_base_url=base, model_name='synthetic',
                            model_api_key='secret-model-credential', dify_base_url=base,
                            dify_api_key='secret-workflow-credential', dify_profile_id='synthetic-v1',
                            dify_workflow_id='62a40000-d6e4-46ba-8647-0b655dc56965',
                            v07_model_structure='json_mode', v07_model_unix_socket='')
        evidence = Evidence(tmp_path / 'evidence', secrets=['secret-model-credential', 'secret-workflow-credential'])
        model = create_recorded_model(settings, evidence, approved_base=base,
                                      approved_workflow_id=settings.dify_workflow_id,
                                      approved_profile_id=settings.dify_profile_id,
                                      ca_file=str(certificate) if backend == 'openai' else None)
        from threading import Event
        token = model_task.set('task-synthetic')
        try:
            assert model('sample', 'Return JSON', {'phase': 'main', 'operation': 'scan'}, Answer,
                         timeout=3, output_tokens=256, cancel_event=Event()).items == []
        finally:
            model_task.reset(token)
            model.close()
        snapshot = evidence.snapshot()
        calls = snapshot['calls']
        assert len(calls) == 1 and calls[0]['task_id'] == 'task-synthetic'
        assert calls[0]['status'] == 'succeeded' and calls[0]['client_elapsed_seconds'] > 0
        posts = [row for row in snapshot['http'] if row['method'] == 'POST']
        assert len(posts) == len(sent) == 2
        assert all(row['http_elapsed_seconds'] > 0 and row['response'] for row in posts)
        assert len({row['http_id'] for row in posts}) == 2
        report = write_report(evidence)
        business = report['calls'][0]
        assert business['usage']['total_tokens'] == 18
        assert business['raw_model_output'] == '{"items":[]}'
        assert business['system'] and business['user']
        assert business['workflow_run_id'] is not None if backend == 'dify_workflow' else business['workflow_run_id'] is None
        assert 'secret-model-credential' not in (evidence.folder / 'report.html').read_text(encoding='utf-8')
        assert 'secret-workflow-credential' not in (evidence.folder / 'evidence.json').read_text(encoding='utf-8')


def test_transport_timeout_keeps_request_with_unknown_response_and_usage(tmp_path):
    evidence = Evidence(tmp_path / 'evidence')
    with gateway(tmp_path, delayed=True) as (base, _, sent):
        with httpx.Client(transport=RecordingTransport(httpx.HTTPTransport(trust_env=False), evidence, role='model'),
                          trust_env=False, timeout=.02) as client:
            with pytest.raises(httpx.TimeoutException):
                client.post(base + '/chat/completions', json={'messages': []})
    snapshot = evidence.snapshot()
    assert len(sent) == len(snapshot['http']) == 1
    row = snapshot['http'][0]
    assert row['request'] == {'messages': []} and row['response'] is None and row['http_status'] is None
    assert row['error_type'] == 'ReadTimeout' and row['http_elapsed_seconds'] > 0


def test_redaction_and_existing_output_protection(tmp_path):
    evidence = Evidence(tmp_path / 'private', secrets=['do-not-print-this'])
    evidence.add('operations', {'headers': {'Authorization': 'Bearer do-not-print-this'},
                               'request': {'api_key': 'other-secret', 'message': 'do-not-print-this'},
                               'url': 'postgresql://user:password@localhost/db?token=other-secret'})
    evidence.persist()
    encoded = (evidence.folder / 'evidence.json').read_text(encoding='utf-8')
    assert all(value not in encoded for value in ('Authorization', 'do-not-print-this', 'other-secret', 'user:password'))
    with pytest.raises(FileExistsError):
        Evidence(evidence.folder)


@pytest.mark.parametrize('value', ['sqlite:///x', 'postgresql://user:password@remote/db',
                                   'postgresql://user:password@127.0.0.1/db'])
def test_database_guard_rejects_nonisolated_destinations(value):
    with pytest.raises(ValueError):
        database_target(value)


def test_durable_journal_recovers_every_started_request_without_rewriting_large_snapshots(tmp_path):
    folder = tmp_path / 'evidence'
    evidence = Evidence(folder)
    ident = evidence.add('operations', {'operation': 'request', 'request': {'synthetic': True}})
    evidence.update('operations', ident, status='failed', error_type='TimeoutError')
    assert (folder / 'events.jsonl').exists()
    restored = Evidence.load(folder)
    assert restored.snapshot()['operations'] == evidence.snapshot()['operations']
    assert restored.snapshot()['outcome']['passed'] is False


def test_report_keeps_unavailable_usage_unknown_instead_of_zero(tmp_path):
    evidence = Evidence(tmp_path / 'evidence')
    evidence.add('http', {'role': 'model', 'method': 'POST', 'call_id': None,
                          'request': {}, 'response': {'choices': 'invalid'}, 'http_status': 200})
    report = write_report(evidence)
    assert report['summary']['known_total_tokens'] is None
    assert report['summary']['usage_is_complete'] is False
    with pytest.raises(FileExistsError):
        write_report(evidence)


def test_final_audit_allows_recovered_attempts_but_not_failed_tasks_or_missing_segments():
    source = segment(1, 0, 1)
    event = {'event_seq': 1, 'task': {'task_id': 'task-1', 'status': 'succeeded'}}
    snapshot = {table.name: [] for table in (attempts, artifacts, batches, meetings, outbox, segments, tasks)}
    snapshot[tasks.name] = [{'id': 'task-1', 'status': 'succeeded'}]
    snapshot[attempts.name] = [{'task_id': 'task-1', 'outcome': 'TASK_DEADLINE'}]
    snapshot[outbox.name] = [{'event_seq': 1, 'status': 'confirmed', 'body': event}]
    snapshot[segments.name] = [{'phase': 'main', 'seq': 1, 'body': source}]
    inputs = {'main': [source], 'supplement': []}
    assert all(audit_snapshot(snapshot, [event], inputs, {'main': 1, 'supplement': 0}).values())
    snapshot[tasks.name][0]['status'] = 'failed'
    assert not audit_snapshot(snapshot, [event], inputs, {'main': 1, 'supplement': 0})['no_final_failed_tasks']
    snapshot[segments.name] = []
    assert not audit_snapshot(snapshot, [event], inputs, {'main': 1, 'supplement': 0})['stored_source_segments_unchanged']


def test_identical_rule_counts_cannot_bypass_locked_raw_blob_hash():
    original = b'[{"enabled":true,"ruleType":"base","name":"synthetic-original"}]'
    changed = b'[{"enabled":true,"ruleType":"base","name":"synthetic-modified"}]'
    assert verify_rules_blob(original, original)
    with pytest.raises(ValueError, match='Locked rule blob'):
        verify_rules_blob(changed, original)
    assert verify_rules_blob(original + b'\r\n', original + b'\n')


def test_slow_delivery_does_not_restart_the_audio_clock_or_skip_tail():
    clock = [0.0]
    offsets = []

    def send(packet, timing):
        offsets.append((clock[0], timing['lateness_seconds']))
        clock[0] += .7 if len(offsets) == 1 else .01
        return {'through_seq': packet['segments'][-1]['seq'] if packet['segments'] else 2,
                'is_final': packet['is_final']}

    submit_phase('meeting', 'main', [segment(1, 0, 500), segment(2, 800, 1100)], 1, send,
                 duration_seconds=1.5, clock=lambda: clock[0],
                 sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    assert [round(item[0], 3) for item in offsets] == [.5, 1.2, 1.5]
    assert round(offsets[1][1], 3) == .1


def test_qa_patch_seam_reuses_calls_http_and_redacts_generated_settings_secrets(tmp_path):
    from evals.qa import live_smoke

    with gateway(tmp_path, tls=True) as (base, certificate, _):
        settings = Settings(_env_file=None, model_backend='openai', model_base_url=base, model_name='synthetic',
                            model_api_key='fixture-qa-model-' + 'credential', v07_model_structure='json_mode')
        evidence = Evidence(tmp_path / 'qa-evidence')
        factory = qa_recording_factory(evidence, approved_base=base, ca_file=str(certificate))
        with patch.object(live_smoke, 'create_structured_model', factory):
            model = live_smoke.create_structured_model(settings)
            try:
                model('qa:answer', 'Return JSON', {'question': settings.model_api_key.get_secret_value()}, Answer,
                      timeout=3, output_tokens=256)
            finally:
                model.close()
        report = write_report(evidence)
        assert report['calls'][0]['module'] == 'qa'
        assert report['calls'][0]['operation'] == 'answer'
        assert report['http'] and report['calls'][0]['http']
        assert settings.model_api_key.get_secret_value() not in (evidence.folder / 'report.json').read_text(encoding='utf-8')


def test_formal_https_api_accepts_independent_empty_seal_without_waiting_for_live_result(tmp_path):
    from preflight_ai.app.v07_api import create_app
    from test_sop_v07_runtime import BASE, RULE

    app = create_app(Settings(_env_file=None, database_url=f'sqlite:///{(tmp_path / "unit.db").as_posix()}',
                              sop_protocol='0.8.0', qa_enabled=False, service_token='unit-ingress-credential'))
    evidence = Evidence(tmp_path / 'unit-evidence')
    clock = [0.0]
    try:
        with gateway(tmp_path, tls=True) as (_, certificate, _):
            tls = ssl.create_default_context(cafile=str(certificate))
            with server(app, certificate=certificate, private_key=tmp_path / 'private-key.pem') as origin:
                with httpx.Client(base_url=origin, trust_env=False,
                                  transport=RecordingTransport(httpx.HTTPTransport(verify=tls, trust_env=False),
                                                               evidence, role='api'),
                                  headers={'Authorization': 'Bearer unit-ingress-credential'}) as client:
                    response = client.post(BASE + '/meetings/start', json={'meeting_id': 'synthetic-unit',
                        'rules': [RULE], 'meeting_info': {'flight_no': 'SYNTHETIC', 'flight_date': '2026-12-02'}})
                    assert response.status_code == 201

                    def send(packet, timing):
                        response = client.post(BASE + '/transcripts', json=packet)
                        assert response.status_code == 200
                        return response.json()

                    receipt = submit_phase('synthetic-unit', 'main', [segment(1, 0, 10), segment(2, 10, 20)],
                                           1, send, duration_seconds=.03, clock=lambda: clock[0],
                                           sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
                    task = client.get(BASE + '/tasks/' + receipt['review_task_id']).json()
                    assert task['status'] == 'queued' and task['kind'] == 'main_final_review'
                    assert clock[0] == .03
                    assert len(evidence.snapshot()['http']) == 5
    finally:
        app.state.service.store.engine.dispose()
