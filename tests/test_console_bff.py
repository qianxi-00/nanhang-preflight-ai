"""Unit tests for the Unified Test Console BFF (tools.test_console)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from preflight_ai.contracts.sop_v07 import PhaseBatch, PhaseMeetingStart, TranscriptSegment
from preflight_ai.modules.qa.sync import validate_item
from preflight_ai.platform.qa_index_store import IndexStore
from preflight_ai.platform.qa_turn_store import TurnStore
from tools.test_console.db_reader import DatabaseReader, build_readonly_engine
from tools.test_console.parsers import parse_transcript
from tools.test_console.presets import get_qa_presets, get_sop_presets
from tools.test_console.server import ConsoleConfig, create_app


REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC_SOP_PATH = REPO_ROOT / 'docs' / '静态SOP.json'


def _seed_qa_db(db_path: Path) -> str:
    dsn = f'sqlite:///{db_path.as_posix()}'
    index_store = IndexStore(dsn, initialize=True)
    turn_store = TurnStore(dsn, initialize=True)
    try:
        # Document 1: completed with 3 chunks (one > 1000 chars to test over_1000 metric).
        r1 = index_store.sync_item(
            {
                'document_id': 'doc-manual-01',
                'operation': 'create',
                'version': 'v1',
                'file_name': '客舱乘务员手册.docx',
                'file_url': 'http://test-console:18118/files/aaa.docx',
                'category': '乘务手册',
            }
        )
        assert r1['result'] == 'ok'
        r2 = index_store.sync_item({'document_id': 'doc-manual-01', 'operation': 'enable', 'version': 'v2'})
        assert r2['result'] == 'ok'
        claim = index_store.claim(lease_seconds=60)
        assert claim is not None
        ok = index_store.finish(
            claim,
            records=[
                {
                    'quote': '2.1.1 执勤期间必须携带现行有效电子证照与飞行装具。',
                    'locator': {'format': 'docx', 'section': '2 资质管理', 'clause': '2.1.1'},
                    'terms': ' 执勤 证件 装具 ',
                },
                {
                    'quote': '3.2.1 开关舱门前必须严格执行双人制交叉确认。',
                    'locator': {'format': 'docx', 'section': '3 舱门安全', 'clause': '3.2.1'},
                    'terms': ' 舱门 双人制 ',
                },
                {
                    'quote': '超长测试片段' + ('甲' * 1020),
                    'locator': {'format': 'docx', 'section': '4 附录', 'clause': '4.1'},
                    'terms': ' 超长 测试 ',
                },
            ],
            actual_format='docx',
        )
        assert ok is True

        # Document 2: failed parse with Chinese error message.
        index_store.sync_item(
            {
                'document_id': 'doc-scan-02',
                'operation': 'create',
                'version': 'v1',
                'file_name': '扫描件.pdf',
                'file_url': 'http://test-console:18118/files/bbb.pdf',
                'category': '测试文档',
            }
        )
        claim2 = index_store.claim(lease_seconds=60)
        assert claim2 is not None
        index_store.finish(
            claim2,
            error={'code': 'PARSE_FAILED', 'message': '该 PDF 为扫描件或无可提取纯文本正文。'},
            actual_format='pdf',
        )

        # FAQs: one enabled, one disabled, one deleted.
        turn_store.begin_faq_sync()
        turn_store.sync_item(
            {
                'faq_id': 'faq-01',
                'operation': 'create',
                'version': 'v1',
                'question': '酒测异常如何处理？',
                'answer': '立即停止执勤并上报值班经理。',
                'category': '航前准备',
                'keywords': ['酒测', '异常'],
            },
            publish=False,
        )
        turn_store.sync_item({'faq_id': 'faq-01', 'operation': 'enable', 'version': 'v2'}, publish=False)
        turn_store.sync_item(
            {
                'faq_id': 'faq-02',
                'operation': 'create',
                'version': 'v1',
                'question': '停用中的标准问答',
                'answer': '暂未启用。',
                'category': '测试',
            },
            publish=False,
        )
        turn_store.sync_item(
            {
                'faq_id': 'faq-03',
                'operation': 'create',
                'version': 'v1',
                'question': '将被删除的问答',
                'answer': '已下线。',
            },
            publish=False,
        )
        turn_store.sync_item({'faq_id': 'faq-03', 'operation': 'delete', 'version': 'v2'}, publish=False)
        turn_store.complete_faq_sync()
    finally:
        index_store.close()
        turn_store.close()
    return dsn


# ── 1. Transcript Parser & Presets ───────────────────────────────────────────


def test_parse_transcript_timestamped_txt_format():
    raw = (
        '=== 完整转写 ===\n'
        '这里是一段非时间戳汇总说明，应被忽略。\n'
        '=== 分句（共3句）===\n'
        '[00:00:01.20-00:00:05.85] Speaker0: 各位组员早上好，现在开始航前协作会。\n'
        '[00:06.10-00:11.00] Speaker1：收到，仪容仪表和手表都已确认。\n'
        '[00:00:12.00-00:00:15.50] 全员签到与酒测均已完成。\n'
    )
    parsed = parse_transcript(raw)
    assert parsed['format'] == 'timestamped_txt'
    assert parsed['count'] == 3
    segs = parsed['segments']
    assert segs[0] == {
        'segment_id': 'seg-0001',
        'seq': 1,
        'text': '各位组员早上好，现在开始航前协作会。',
        'speaker_id': 'Speaker0',
        'audio_start_ms': 1200,
        'audio_end_ms': 5850,
    }
    assert segs[1]['seq'] == 2
    assert segs[1]['speaker_id'] == 'Speaker1'
    assert segs[1]['audio_start_ms'] == 6100
    assert segs[1]['audio_end_ms'] == 11000
    assert segs[2]['speaker_id'] is None
    assert segs[2]['audio_start_ms'] == 12000
    assert segs[2]['audio_end_ms'] == 15500

    for seg in segs:
        TranscriptSegment.model_validate(seg)


def test_parse_transcript_asr_json_variants():
    # Dict with `sentences` key and millisecond times
    payload_ms = json.dumps(
        {
            'sentences': [
                {'speaker': 0, 'text': '第一句测试内容', 'start_ms': 500, 'end_ms': 2300},
                {'speaker_id': 'Speaker1', 'text': '第二句测试内容', 'bg': 2600, 'ed': 4900},
                {'text': '   '},  # blank skipped
            ]
        },
        ensure_ascii=False,
    )
    res_ms = parse_transcript(payload_ms, start_seq=10)
    assert res_ms['format'] == 'asr_json'
    assert res_ms['count'] == 2
    assert res_ms['segments'][0]['segment_id'] == 'seg-0010'
    assert res_ms['segments'][0]['speaker_id'] == 'Speaker0'
    assert res_ms['segments'][0]['audio_start_ms'] == 500
    assert res_ms['segments'][1]['audio_end_ms'] == 4900

    # List of dicts with floating-point seconds
    payload_sec = json.dumps(
        [
            {'speaker': '乘务长', 'content': '请确认舱门双人制。', 'start': 1.5, 'end': 4.25},
            {'content': '收到明白。', 'start': 4.5, 'end': 6.0},
        ],
        ensure_ascii=False,
    )
    res_sec = parse_transcript(payload_sec)
    assert res_sec['format'] == 'asr_json'
    assert res_sec['segments'][0]['audio_start_ms'] == 1500
    assert res_sec['segments'][0]['audio_end_ms'] == 4250
    assert res_sec['segments'][1]['speaker_id'] is None
    for seg in res_sec['segments']:
        TranscriptSegment.model_validate(seg)


def test_parse_transcript_plain_lines_omits_audio_times():
    raw = (
        '=== 会议记录 ===\n'
        'Speaker0: 大家检查一下证照和手册。\n'
        '乘务长：今天重点关注颠簸和锂电池。\n'
        '没有说话人前缀的纯文本行\n'
    )
    parsed = parse_transcript(raw)
    assert parsed['format'] == 'plain_lines'
    assert parsed['count'] == 3
    for seg in parsed['segments']:
        assert 'audio_start_ms' not in seg
        assert 'audio_end_ms' not in seg
        TranscriptSegment.model_validate(seg)
    assert parsed['segments'][0]['speaker_id'] == 'Speaker0'
    assert parsed['segments'][1]['speaker_id'] == '乘务长'
    assert parsed['segments'][2]['speaker_id'] is None


def test_synthetic_sop_and_qa_presets_validate_against_formal_contracts():
    rules = json.loads(STATIC_SOP_PATH.read_text(encoding='utf-8'))
    presets = get_sop_presets()
    assert len(presets) == 3
    ids = {p['id'] for p in presets}
    assert ids == {'preset-main-and-supplement', 'preset-main-direct-minutes', 'preset-qa-and-case'}

    for preset in presets:
        PhaseMeetingStart.model_validate(
            {
                'meeting_id': f'test-{preset["id"]}',
                'rules': rules,
                'meeting_info': preset['meeting_info'],
            }
        )
        main_segs = preset['main_segments']
        assert len(main_segs) >= 24
        # Chunk into <=20 segments per batch and validate PhaseBatch contract.
        for idx in range(0, len(main_segs), 20):
            chunk = main_segs[idx : idx + 20]
            PhaseBatch.model_validate(
                {
                    'meeting_id': f'test-{preset["id"]}',
                    'phase': 'main',
                    'batch_id': f'batch-main-{idx}',
                    'is_final': idx + 20 >= len(main_segs),
                    'segments': chunk,
                }
            )
        sup_segs = preset['supplement_segments']
        if preset['id'] == 'preset-main-and-supplement':
            assert len(sup_segs) == 6
            assert sup_segs[0]['seq'] == main_segs[-1]['seq'] + 1
            PhaseBatch.model_validate(
                {
                    'meeting_id': f'test-{preset["id"]}',
                    'phase': 'supplement',
                    'batch_id': 'batch-sup-0',
                    'is_final': True,
                    'segments': sup_segs,
                }
            )
        # Re-parsing the generated text produces identical segment counts.
        reparsed = parse_transcript(preset['main_transcript_text'])
        assert reparsed['count'] == len(main_segs)

    qa_presets = get_qa_presets()
    assert [q['id'] for q in qa_presets['questions']] == ['Q1', 'Q2', 'Q3']
    assert len(qa_presets['faqs']) == 3
    for faq in qa_presets['faqs']:
        validate_item('faq', {**faq, 'operation': 'create', 'version': 'v1'}, None)


# ── 2. Auth, Config & Static Assets ──────────────────────────────────────────


def test_optional_passcode_auth_and_config_secret_redaction(tmp_path: Path):
    web_dir = tmp_path / 'web'
    web_dir.mkdir()
    (web_dir / 'index.html').write_text('<!doctype html><title>Console</title>', encoding='utf-8')
    (web_dir / 'app.mjs').write_text('export const ok = true;\n', encoding='utf-8')

    cfg = ConsoleConfig(
        api_base_url='https://ingress:8443',
        sop_token='super-secret-sop-token',
        qa_token='super-secret-qa-token',
        database_url='postgresql://user:db-pass@postgres:5432/preflight',
        file_host_origin='http://test-console:18118',
        hiagent_mock_url='http://hiagent-mock:18095',
        hiagent_mock_api_key='secret-hiagent-key',
        access_password='console-pass-123',
        upload_dir=str(tmp_path / 'uploads'),
        static_sop_path=str(STATIC_SOP_PATH),
        web_dir=str(web_dir),
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        assert client.get('/healthz').json() == {'status': 'ok'}
        assert client.get('/').status_code == 200
        assert client.get('/assets/app.mjs').status_code == 200
        assert 'no-store' in client.get('/assets/app.mjs').headers['cache-control']
        # Path traversal blocked
        assert client.get('/assets/..%2fserver.py').status_code == 404
        assert client.get('/assets/..\\server.py').status_code == 404

        # /api/config works before login and never leaks any secret
        cfg_resp = client.get('/api/config')
        assert cfg_resp.status_code == 200
        raw_text = cfg_resp.text
        for secret in ('super-secret-sop-token', 'super-secret-qa-token', 'db-pass', 'console-pass-123', 'secret-hiagent-key'):
            assert secret not in raw_text
        data = cfg_resp.json()
        assert data['auth_required'] is True
        assert data['authenticated'] is False
        assert data['default_env']['has_sop_token'] is True
        assert data['default_env']['has_qa_token'] is True
        assert data['default_env']['has_db'] is True
        assert data['default_env']['has_file_host'] is True
        assert data['default_env']['has_hiagent_mock'] is True

        # Protected API returns 401 before login
        assert client.get('/api/sop/presets').status_code == 401

        # External callbacks still accepted without browser cookie
        cb_resp = client.post('/api/callbacks/sop', json={'event_type': 'main_final', 'task_id': 't-1'})
        assert cb_resp.status_code == 200

        # Header passcode works
        assert client.get('/api/sop/presets', headers={'X-Console-Passcode': 'console-pass-123'}).status_code == 200

        # Wrong login fails
        assert client.post('/api/auth/login', json={'passcode': 'wrong'}).status_code == 401

        # Correct login sets HttpOnly SameSite=Lax cookie
        login_resp = client.post('/api/auth/login', json={'passcode': 'console-pass-123'})
        assert login_resp.status_code == 200
        set_cookie = login_resp.headers['set-cookie'].lower()
        assert 'httponly' in set_cookie
        assert 'samesite=lax' in set_cookie
        assert client.get('/api/sop/presets').status_code == 200
        assert client.get('/api/config').json()['authenticated'] is True

        # Logout clears cookie
        logout_resp = client.post('/api/auth/logout')
        assert logout_resp.status_code == 200
        assert client.get('/api/sop/presets').status_code == 401


# ── 3. SOP & QA Proxy, SSE Streaming, Env Health, HiAgent Logs, Callbacks ────


def test_sop_qa_proxies_sse_health_hiagent_logs_and_callbacks(tmp_path: Path):
    db_dsn = _seed_qa_db(tmp_path / 'qa.db')
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                'method': request.method,
                'url': str(request.url),
                'auth': request.headers.get('authorization'),
                'apikey': request.headers.get('apikey'),
            }
        )
        url = str(request.url)
        if url.endswith('/healthz'):
            return httpx.Response(200, json={'status': 'ok'})
        if '/admin/logs' in url:
            assert request.headers.get('apikey') == 'mock-key-1'
            return httpx.Response(
                200,
                json={
                    'summary': {'total': 2, 'success': 2, 'stopped': 0, 'failed': 0},
                    'items': [{'run_id': 'run-1', 'capability': 'sop_review', 'status': 'success'}],
                },
            )
        if url.endswith('/api/v1/sop/meetings/start'):
            return httpx.Response(201, json={'meeting_id': 'm-1', 'status': 'started'})
        if url.endswith('/api/v1/sop/transcripts'):
            return httpx.Response(200, json={'accepted': True, 'review_task_id': 'task-01'})
        if url.endswith('/api/v1/sop/meetings/m-1/minutes/generate'):
            return httpx.Response(202, json={'task_id': 'task-min-01', 'status': 'queued'})
        if url.endswith('/api/v1/sop/tasks/task-01'):
            return httpx.Response(200, json={'task_id': 'task-01', 'status': 'succeeded'})
        if url.endswith('/api/v1/qa/ask'):
            body = json.loads(request.content)
            if body.get('question') == 'trigger-busy':
                return httpx.Response(409, json={'code': 'CONVERSATION_BUSY', 'message': 'busy'})
            sse = (
                'event: progress\ndata: {"stage":"document_search"}\n\n'
                'event: delta\ndata: {"text":"测试回答[1]"}\n\n'
                'event: done\ndata: {"request_id":"r1","status":"supported","answer":"测试回答[1]","sources":[],"uncovered":[]}\n\n'
            )
            return httpx.Response(200, content=sse.encode('utf-8'), headers={'content-type': 'text/event-stream'})
        if url.endswith('/api/v1/qa/suggestions'):
            return httpx.Response(200, json={'items': [{'faq_id': 'faq-01', 'version': 'v2', 'question': '酒测异常如何处理？'}]})
        if url.endswith('/api/v1/qa/sync/faqs'):
            return httpx.Response(200, json={'items': [{'faq_id': 'faq-synth-01', 'version': 'v1', 'result': 'ok'}]})
        if url.endswith('/api/v1/qa/sync/documents'):
            return httpx.Response(200, json={'items': [{'document_id': 'doc-x', 'version': 'v1', 'result': 'ok'}]})
        return httpx.Response(404, json={'code': 'NOT_FOUND'})

    cfg = ConsoleConfig(
        api_base_url='https://ingress:8443',
        sop_token='sop-tok-default',
        qa_token='qa-tok-default',
        database_url=db_dsn,
        hiagent_mock_url='http://hiagent-mock:18095',
        hiagent_mock_api_key='mock-key-1',
        upload_dir=str(tmp_path / 'uploads'),
        static_sop_path=str(STATIC_SOP_PATH),
    )
    app = create_app(cfg, transport=httpx.MockTransport(handler))
    with TestClient(app) as client:
        # Static SOP rules
        rules_resp = client.get('/api/sop/rules/default')
        assert rules_resp.status_code == 200
        assert rules_resp.json()['count'] == 13

        # Parse transcript via multipart upload
        upload_txt = '=== 分句（共1句）===\n[00:00:01.00-00:00:04.00] Speaker0: 开始航前协作会。\n'.encode('utf-8')
        mp_resp = client.post(
            '/api/sop/parse-transcript',
            files={'file': ('transcript.txt', upload_txt, 'text/plain')},
            data={'start_seq': '5'},
        )
        assert mp_resp.status_code == 200
        assert mp_resp.json()['segments'][0]['seq'] == 5

        # Env health
        health = client.post('/api/env/health').json()
        assert health['api']['ok'] is True
        assert health['api']['status'] == 200
        assert health['db']['ok'] is True
        assert health['hiagent_mock']['ok'] is True

        # HiAgent logs proxy
        logs = client.get('/api/hiagent/logs?limit=20&capability=sop_review&status=success')
        assert logs.status_code == 200
        assert logs.json()['summary']['total'] == 2
        assert 'capability=sop_review' in captured[-1]['url']

        # SOP proxies
        start_resp = client.post('/api/sop/meetings/start', json={'meeting_id': 'm-1', 'rules': [], 'meeting_info': {}})
        assert start_resp.status_code == 200
        assert start_resp.json()['status_code'] == 201
        assert start_resp.json()['request_body']['meeting_id'] == 'm-1'
        assert captured[-1]['auth'] == 'Bearer sop-tok-default'

        # Custom target override headers
        tr_resp = client.post(
            '/api/sop/transcripts',
            json={'meeting_id': 'm-1', 'phase': 'main', 'batch_id': 'b1', 'is_final': False, 'segments': []},
            headers={
                'X-Target-Url': 'http://192.168.16.69:18117',
                'X-Target-Sop-Token': 'override-sop-tok',
                'X-Target-Verify-Tls': 'false',
            },
        )
        assert tr_resp.status_code == 200
        assert captured[-1]['url'] == 'http://192.168.16.69:18117/api/v1/sop/transcripts'
        assert captured[-1]['auth'] == 'Bearer override-sop-tok'

        # Invalid target URL rejected
        bad_target = client.get('/api/sop/tasks/task-01', headers={'X-Target-Url': 'file:///etc/passwd'})
        assert bad_target.status_code == 400

        # Minutes generate & Task GET (omits request_body)
        min_resp = client.post('/api/sop/meetings/m-1/minutes/generate', json={'supplement_used': False})
        assert min_resp.json()['status_code'] == 202
        task_resp = client.get('/api/sop/tasks/task-01')
        assert task_resp.json()['status_code'] == 200
        assert 'request_body' not in task_resp.json()

        # QA SSE streaming & error passthrough
        sse_resp = client.post('/api/qa/ask', json={'session_id': 's1', 'request_id': 'r1', 'question': '舱门'})
        assert sse_resp.status_code == 200
        assert sse_resp.headers['content-type'].startswith('text/event-stream')
        assert sse_resp.headers['x-accel-buffering'] == 'no'
        assert 'event: done' in sse_resp.text
        assert captured[-1]['auth'] == 'Bearer qa-tok-default'

        busy_resp = client.post('/api/qa/ask', json={'session_id': 's1', 'request_id': 'r2', 'question': 'trigger-busy'})
        assert busy_resp.status_code == 409
        assert busy_resp.json()['code'] == 'CONVERSATION_BUSY'

        # QA suggestions & sync
        assert client.post('/api/qa/suggestions', json={'query': '酒测'}).json()['status_code'] == 200
        assert client.post('/api/qa/sync/faqs', json={'items': []}).json()['status_code'] == 200
        assert client.post('/api/qa/sync/documents', json={'items': []}).json()['status_code'] == 200

        # Callbacks recorder (newest first + sensitive headers stripped)
        client.post(
            '/api/callbacks/sop',
            json={'task_id': 't-first'},
            headers={'Authorization': 'Bearer secret-cb-token', 'X-Event-Id': 'evt-1'},
        )
        client.post('/api/callbacks/sop', json={'task_id': 't-second'})
        client.post('/api/callbacks/qa', json={'document_id': 'doc-1', 'status': 'completed'})

        sop_cbs = client.get('/api/callbacks?kind=sop').json()
        assert sop_cbs['total'] == 2
        assert sop_cbs['items'][0]['payload']['task_id'] == 't-second'
        assert 'authorization' not in sop_cbs['items'][1]['headers']
        assert sop_cbs['items'][1]['headers']['x-event-id'] == 'evt-1'

        qa_cbs = client.get('/api/callbacks?kind=qa').json()
        assert qa_cbs['total'] == 1
        assert qa_cbs['items'][0]['payload']['status'] == 'completed'


# ── 4. QA Upload, File Hosting & Security ────────────────────────────────────


def test_qa_upload_file_hosting_token_and_traversal_rejection(tmp_path: Path):
    synced_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith('/api/v1/qa/sync/documents'):
            body = json.loads(request.content)
            synced_payloads.append(body)
            # Validate every generated item against the real QA sync validator!
            for item in body['items']:
                validate_item('document', item, 'http://test-console:18118')
            return httpx.Response(
                200,
                json={
                    'items': [
                        {'document_id': item['document_id'], 'version': item['version'], 'result': 'ok'}
                        for item in body['items']
                    ]
                },
            )
        return httpx.Response(404)

    cfg = ConsoleConfig(
        api_base_url='https://ingress:8443',
        sop_token='shared-tok',
        file_host_origin='http://test-console:18118',
        file_token='file-secret-token',
        upload_dir=str(tmp_path / 'uploads'),
        max_upload_bytes=1024,
    )
    app = create_app(cfg, transport=httpx.MockTransport(handler))
    with TestClient(app) as client:
        content = b'PK\x03\x04fake-docx-bytes-for-test'
        resp = client.post(
            '/api/qa/upload',
            files={'file': ('《客舱乘务员手册》07版.docx', content, 'application/octet-stream')},
            data={'display_name': '客舱乘务员手册', 'category': '安全手册'},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body['status_code'] == 200
        assert body['file_size'] == len(content)
        assert body['file_name'] == '客舱乘务员手册.docx'
        assert body['version'] == 'v1'
        assert body['operation_version'] == 'v2'
        assert body['file_url'].startswith('http://test-console:18118/files/')
        assert body['file_url'].endswith('.docx')
        assert len(synced_payloads) == 1
        assert [item['operation'] for item in synced_payloads[0]['items']] == ['create', 'enable']

        key = body['file_url'].rsplit('/files/', 1)[1]
        # Token required on GET /files/{key}
        assert client.get(f'/files/{key}').status_code == 401
        assert client.get(f'/files/{key}', headers={'Authorization': 'Bearer wrong'}).status_code == 401
        ok_file = client.get(f'/files/{key}', headers={'Authorization': 'Bearer file-secret-token'})
        assert ok_file.status_code == 200
        assert ok_file.content == content

        # Path traversal & invalid keys rejected
        assert client.get('/files/..%2f..%2fetc%2fpasswd', headers={'Authorization': 'Bearer file-secret-token'}).status_code == 400
        assert client.get('/files/not-a-valid-key.docx', headers={'Authorization': 'Bearer file-secret-token'}).status_code == 400

        # Disallowed extension rejected
        bad_ext = client.post(
            '/api/qa/upload',
            files={'file': ('evil.exe', b'MZ1234', 'application/octet-stream')},
        )
        assert bad_ext.status_code == 415

        # Oversize file rejected (max_upload_bytes=1024)
        too_big = client.post(
            '/api/qa/upload',
            files={'file': ('huge.pdf', b'x' * 2048, 'application/pdf')},
        )
        assert too_big.status_code == 413


# ── 5. Read-Only DB Reader ───────────────────────────────────────────────────


def test_readonly_db_reader_documents_chunks_and_faqs(tmp_path: Path):
    db_path = tmp_path / 'qa_readonly.db'
    dsn = _seed_qa_db(db_path)

    # Direct read-only enforcement check on SQLite (?mode=ro rejects writes)
    reader = DatabaseReader(dsn)
    try:
        assert reader.check_health()['ok'] is True
        with pytest.raises(OperationalError):
            with reader._engine.begin() as conn:
                conn.execute(text("DELETE FROM qa_index_documents"))
    finally:
        reader.close()

    # PostgreSQL DSN builder accepts Docker container hostnames & appends read-only option
    pg_engine = build_readonly_engine('postgresql://qa:secret@postgres:5432/preflight?options=-csearch_path=qa_v08')
    try:
        assert pg_engine.dialect.name == 'postgresql'
        assert pg_engine.url.host == 'postgres'
    finally:
        pg_engine.dispose()

    cfg = ConsoleConfig(database_url=dsn, upload_dir=str(tmp_path / 'uploads'))
    app = create_app(cfg)
    with TestClient(app) as client:
        docs_resp = client.get('/api/qa/library/documents')
        assert docs_resp.status_code == 200
        docs_data = docs_resp.json()
        assert docs_data['connected'] is True
        by_id = {d['document_id']: d for d in docs_data['documents']}
        assert set(by_id) == {'doc-manual-01', 'doc-scan-02'}
        d1 = by_id['doc-manual-01']
        assert d1['status'] == 'completed'
        assert d1['enabled'] is True
        assert d1['version'] == 'v1'
        assert d1['active_version'] == 'v1'
        assert d1['operation_version'] == 'v2'
        assert d1['chunk_count'] == 3
        assert d1['max_chunk_chars'] == 1026
        assert d1['over_1000'] == 1
        assert d1['updated_at'] is not None

        d2 = by_id['doc-scan-02']
        assert d2['status'] == 'failed'
        assert d2['error']['code'] == 'PARSE_FAILED'

        # Chunks pagination & search
        chunks_p1 = client.get('/api/qa/library/chunks?document_id=doc-manual-01&version=v1&page=1&page_size=2').json()
        assert chunks_p1['total'] == 3
        assert chunks_p1['max_chars'] == 1026
        assert chunks_p1['over_1000'] == 1
        assert len(chunks_p1['items']) == 2
        assert chunks_p1['items'][0]['chunk_id'] == 'doc-manual-01/v1/1'
        assert chunks_p1['items'][0]['locator']['clause'] == '2.1.1'

        chunks_search = client.get('/api/qa/library/chunks?document_id=doc-manual-01&q=3.2.1').json()
        assert chunks_search['filtered_total'] == 1
        assert chunks_search['items'][0]['chunk_id'] == 'doc-manual-01/v1/2'

        # Unknown document -> 404
        assert client.get('/api/qa/library/chunks?document_id=missing&version=v1').status_code == 404

        # FAQs (includes enabled + disabled, excludes deleted)
        faqs = client.get('/api/qa/library/faqs').json()
        assert faqs['connected'] is True
        faq_map = {f['faq_id']: f for f in faqs['items']}
        assert set(faq_map) == {'faq-01', 'faq-02'}
        assert faq_map['faq-01']['enabled'] is True
        assert faq_map['faq-01']['operation_version'] == 'v2'
        assert faq_map['faq-02']['enabled'] is False


# ── 6. Edge Cases: Chunked Multipart Boundary Split, Token Fallback, Update ──


def test_open_mode_qa_token_fallback_and_upload_update_operation(tmp_path: Path):
    seen_auth: list[str | None] = []
    seen_sync: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get('authorization'))
        if str(request.url).endswith('/api/v1/qa/sync/documents'):
            body = json.loads(request.content)
            seen_sync.append(body)
            return httpx.Response(200, json={'items': [{'document_id': 'doc-exist', 'version': 'v3', 'result': 'ok'}]})
        return httpx.Response(200, json={'items': []})

    cfg = ConsoleConfig(
        api_base_url='http://127.0.0.1:18117',
        sop_token='shared-only-token',
        qa_token='',
        access_password='',
        file_host_origin='http://test-console:18118',
        upload_dir=str(tmp_path / 'uploads'),
    )
    app = create_app(cfg, transport=httpx.MockTransport(handler))
    with TestClient(app) as client:
        # Open mode: zero auth friction
        cfg_data = client.get('/api/config').json()
        assert cfg_data['auth_required'] is False
        assert cfg_data['authenticated'] is True
        assert cfg_data['default_env']['has_qa_token'] is True

        # QA route falls back to sop_token when qa_token is blank
        assert client.post('/api/qa/suggestions', json={'query': '舱门'}).json()['status_code'] == 200
        assert seen_auth[-1] == 'Bearer shared-only-token'

        # Upload with explicit existing document_id + version=v3 defaults to single `update` item
        resp = client.post(
            '/api/qa/upload',
            files={'file': ('manual_v3.md', b'# Chapter 1\nContent\n', 'text/markdown')},
            data={'document_id': 'doc-exist', 'version': 'v3', 'category': '修订手册'},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body['document_id'] == 'doc-exist'
        assert body['version'] == 'v3'
        assert body['operation_version'] == 'v3'
        assert len(seen_sync[-1]['items']) == 1
        assert seen_sync[-1]['items'][0]['operation'] == 'update'


@pytest.mark.anyio
async def test_streaming_multipart_handles_tiny_chunk_splits(tmp_path: Path):
    from tools.test_console.storage import parse_multipart_request

    boundary = '----TinyChunkBoundary777'
    file_bytes = b'Line1\r\n--almost-boundary\r\n\x00\xffBinaryData' * 12
    raw = (
        f'--{boundary}\r\n'
        'Content-Disposition: form-data; name="category"\r\n\r\n'
        '运行手册\r\n'
        f'--{boundary}\r\n'
        "Content-Disposition: form-data; name=\"file\"; filename*=UTF-8''%E6%89%8B%E5%86%8C.pdf\r\n"
        'Content-Type: application/pdf\r\n\r\n'
    ).encode('utf-8') + file_bytes + f'\r\n--{boundary}--\r\n'.encode('utf-8')

    class _ChunkedRequest:
        headers = {
            'content-type': f'multipart/form-data; boundary={boundary}',
            'content-length': str(len(raw)),
        }

        async def stream(self):
            # Feed 5 bytes at a time so every delimiter is split across multiple chunks.
            for idx in range(0, len(raw), 5):
                yield raw[idx : idx + 5]

    async with parse_multipart_request(_ChunkedRequest(), staging_dir=tmp_path) as parsed:  # type: ignore[arg-type]
        assert parsed.fields == {'category': '运行手册'}
        assert parsed.file is not None
        assert parsed.file.filename == '手册.pdf'
        assert parsed.file.size == len(file_bytes)
        assert parsed.file.temp_path.read_bytes() == file_bytes

