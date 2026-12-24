"""Security hardening regression tests for Test Console & HiAgent Mock Proxy (v2.1.2)."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
import socket
from time import monotonic, time as wall_time
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest

from tools.hiagent_mock_proxy import ProxyConfig, create_app as create_mock_proxy_app
from tools.test_console import __main__ as console_main
from tools.test_console.history_store import HistoryStore, validate_record_id
from tools.test_console.parsers import parse_transcript
from tools.test_console.server import (
    CallbackStore,
    ConsoleConfig,
    TargetNotAllowedError,
    _is_dangerous_target_host,
    _validate_target_token,
    create_app,
    validate_target_origin,
)
from tools.test_console.storage import StagedUpload, UploadError, UploadStorage, parse_multipart_request

EXPECTED_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
    "base-uri 'none'; frame-ancestors 'none'"
)


def _ok_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/api/asr/create_task_upload':
            return httpx.Response(
                200,
                json={'Response': {'RequestId': 'req-1', 'Data': {'TaskId': 12, 'Bytes': len(request.content)}}},
            )
        if request.url.path == '/api/v1/qa/ask':
            return httpx.Response(
                200,
                content=b'event: done\ndata: {"status":"supported","answer":"ok"}\n\n',
                headers={'content-type': 'text/event-stream'},
            )
        if request.url.path == '/api/v1/qa/sync/documents':
            body = json.loads(request.content)
            return httpx.Response(
                200,
                json={'items': [{'document_id': it['document_id'], 'version': it['version'], 'result': 'ok'} for it in body['items']]},
            )
        return httpx.Response(200, json={'ok': True})

    return httpx.MockTransport(handler)


def _signed_callback_headers(secret: str, raw_body: bytes, *, ts: int | None = None) -> dict[str, str]:
    ts_str = str(int(wall_time()) if ts is None else ts)
    sig = hmac.new(secret.encode('utf-8'), ts_str.encode('utf-8') + b'.' + raw_body, hashlib.sha256).hexdigest()
    return {
        'Content-Type': 'application/json',
        'X-Signature': f'sha256={sig}',
        'X-Signature-Timestamp': ts_str,
    }


def _minimal_sop_snapshot(meeting_id: str) -> dict[str, Any]:
    return {
        'schema_version': 1,
        'meeting_id': meeting_id,
        'meeting_info': {'flight_no': 'SYN1001', 'flight_date': '2026-12-24'},
        'rules': [],
        'main_segments': [{'segment_id': 'm-1', 'seq': 1, 'text': '合成测试分句。'}],
        'supplement_segments': [],
        'tasks': {'main_final': None, 'supplement_final': None, 'minutes_generate': None},
    }


# ── 1. OpenAPI / Docs / ReDoc Disabled & Server Header Off ───────────────────


def test_openapi_docs_redoc_disabled_on_console_and_mock_proxy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    console_app = create_app(ConsoleConfig(upload_dir=str(tmp_path / 'uploads'), history_dir=tmp_path / 'history'))
    with TestClient(console_app) as client:
        for path in ('/openapi.json', '/docs', '/redoc'):
            assert client.get(path).status_code == 404

    proxy_app = create_mock_proxy_app(ProxyConfig(api_key='k', upstream_base_url='http://127.0.0.1:9/v1'))
    with TestClient(proxy_app) as client:
        for path in ('/openapi.json', '/docs', '/redoc'):
            assert client.get(path).status_code == 404

    # CLI entry points pass server_header=False to uvicorn.run
    recorded: dict[str, Any] = {}

    def fake_uvicorn_run(app, **kwargs):
        recorded.update(kwargs)

    monkeypatch.setattr(console_main.uvicorn, 'run', fake_uvicorn_run)
    monkeypatch.delenv('CONSOLE_ACCESS_PASSWORD', raising=False)
    monkeypatch.delenv('CONSOLE_ALLOW_ANONYMOUS', raising=False)
    console_main.main(['--host', '127.0.0.1', '--port', '18199'])
    assert recorded['server_header'] is False
    assert recorded['host'] == '127.0.0.1'
    assert recorded['port'] == 18199


# ── 2. HTTP Security Response Headers ────────────────────────────────────────


def test_security_response_headers_on_normal_and_error_responses(tmp_path: Path):
    web_dir = tmp_path / 'web'
    web_dir.mkdir()
    (web_dir / 'index.html').write_text('<!doctype html><title>Test</title>', encoding='utf-8')
    (web_dir / 'app.mjs').write_text('export const x = 1;\n', encoding='utf-8')

    cfg = ConsoleConfig(
        access_password='pw',
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=tmp_path / 'history',
        web_dir=str(web_dir),
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        responses = [
            client.get('/'),
            client.get('/healthz'),
            client.get('/api/config'),
            client.get('/assets/app.mjs'),
            client.get('/api/sop/presets'),  # early 401 from middleware
            client.post('/api/auth/login', json={'passcode': 'pw'}, headers={'Origin': 'https://evil.example'}),  # early 403
        ]
        for resp in responses:
            assert resp.headers.get('x-content-type-options') == 'nosniff'
            assert resp.headers.get('x-frame-options') == 'DENY'
            assert resp.headers.get('referrer-policy') == 'no-referrer'
            assert resp.headers.get('permissions-policy') == 'camera=(), microphone=(), geolocation=()'
            assert resp.headers.get('content-security-policy') == EXPECTED_CSP


# ── 3. Fail-Closed Non-Loopback Password Guard ───────────────────────────────


def test_non_loopback_bind_requires_password_or_explicit_allow_anonymous(monkeypatch: pytest.MonkeyPatch, capsys):
    empty_cfg = ConsoleConfig(access_password='', allow_anonymous=False)
    for loopback in ('127.0.0.1', 'localhost', '::1', '[::1]', 'LOCALHOST'):
        console_main.validate_bind_security(loopback, empty_cfg)

    for exposed in ('0.0.0.0', '::', '192.168.16.69', '10.0.0.5'):
        with pytest.raises(ValueError, match='CONSOLE_ACCESS_PASSWORD'):
            console_main.validate_bind_security(exposed, empty_cfg)

    console_main.validate_bind_security('0.0.0.0', ConsoleConfig(access_password='strong-secret'))
    console_main.validate_bind_security('0.0.0.0', ConsoleConfig(access_password='', allow_anonymous=True))

    called = False

    def should_not_run(*_args, **_kwargs):
        nonlocal called
        called = True

    monkeypatch.setattr(console_main.uvicorn, 'run', should_not_run)
    monkeypatch.delenv('CONSOLE_ACCESS_PASSWORD', raising=False)
    monkeypatch.delenv('CONSOLE_ALLOW_ANONYMOUS', raising=False)
    with pytest.raises(SystemExit) as exc_info:
        console_main.main(['--host', '0.0.0.0', '--port', '18118'])
    assert exc_info.value.code != 0
    assert called is False
    assert 'CONSOLE_ACCESS_PASSWORD' in capsys.readouterr().err

    # Env parsing check
    monkeypatch.setenv('CONSOLE_ALLOW_ANONYMOUS', 'true')
    monkeypatch.setenv('CONSOLE_ALLOW_INSECURE_TLS', 'true')
    monkeypatch.setenv('CONSOLE_TRUST_PROXY_HEADERS', 'true')
    monkeypatch.setenv('CONSOLE_PORT', '19001')
    env_cfg = ConsoleConfig.from_env()
    assert env_cfg.allow_anonymous is True
    assert env_cfg.allow_insecure_tls is True
    assert env_cfg.trust_proxy_headers is True
    assert env_cfg.listen_port == 19001


# ── 4. Brute-Force Protection, Session Rotation, Cookie Flags & Non-ASCII ────


def test_non_ascii_credentials_and_tokens_never_crash_500(tmp_path: Path):
    cfg = ConsoleConfig(
        api_base_url='https://api.internal:8443',
        sop_token='sop-tok',
        access_password='secret-password',
        callback_secret='cb-secret',
        file_token='file-tok',
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=tmp_path / 'history',
    )
    app = create_app(cfg, transport=_ok_transport())
    with TestClient(app) as client:
        # 1. Non-ASCII login passcode -> 401 (never 500 TypeError from hmac.compare_digest)
        assert client.post('/api/auth/login', json={'passcode': '非ASCII密码🔥'}).status_code == 401

        # 2. Non-ASCII X-Console-Passcode (raw latin-1 high bytes over HTTP/ASGI) -> 401
        r_hdr = client.get('/api/sop/presets', headers=[(b'x-console-passcode', b'\xe4\xb8\xad\xff')])
        assert r_hdr.status_code == 401

        # 3. Non-ASCII callback X-Signature -> 401
        raw_cb = b'{"event":"ping"}'
        ts = str(int(wall_time()))
        r_cb = client.post(
            '/api/callbacks/sop',
            content=raw_cb,
            headers=[
                (b'content-type', b'application/json'),
                (b'x-signature', b'sha256=\xe4\xb8\xad\xff'),
                (b'x-signature-timestamp', ts.encode('ascii')),
            ],
        )
        assert r_cb.status_code == 401

        # 4. Non-ASCII /files/ Authorization -> 401
        r_file = client.get(
            '/files/' + 'a' * 32 + '-' + 'b' * 64 + '.txt',
            headers=[(b'authorization', b'Bearer \xe4\xb8\xad\xff')],
        )
        assert r_file.status_code == 401

        # 5. Non-ASCII / whitespace / control chars in X-Target-*-Token -> 400 INVALID_TARGET (including /api/qa/ask)
        assert client.post('/api/auth/login', json={'passcode': 'secret-password'}).status_code == 200
        for hdr_name in (b'x-target-sop-token', b'x-target-qa-token', b'x-target-risk-token'):
            for bad_tok in (b'tok\xff\xe9', b'bad token', b'tok\x00x', b'tok\x7fx'):
                r_sop = client.get('/api/sop/tasks/t-1', headers=[(hdr_name, bad_tok)])
                assert r_sop.status_code == 400
                assert r_sop.json()['code'] == 'INVALID_TARGET'

                r_qa = client.post(
                    '/api/qa/ask',
                    json={'session_id': 's1', 'request_id': 'r1', 'question': 'q'},
                    headers=[(hdr_name, bad_tok)],
                )
                assert r_qa.status_code == 400
                assert r_qa.json()['code'] == 'INVALID_TARGET'

        # Direct validator also rejects CR/LF, whitespace, and Unicode
        for bad_str in ('中文token', 'bad token', 'tok\r\nX-Inject: 1', 'tok\nline', 'tok\t1'):
            with pytest.raises(ValueError):
                _validate_target_token('X-Target-Sop-Token', bad_str)
        assert _validate_target_token('X-Target-Sop-Token', 'Valid_Token-123.abc!') == 'Valid_Token-123.abc!'

    # 6. Non-ASCII Apikey on hiagent_mock_proxy -> 401
    proxy_app = create_mock_proxy_app(ProxyConfig(api_key='ascii-key', upstream_base_url='http://127.0.0.1:9/v1'))
    with TestClient(proxy_app) as pclient:
        assert pclient.get('/admin/logs', headers=[(b'apikey', b'\xe4\xb8\xad\xff')]).status_code == 401


def test_qa_ask_build_request_error_returns_400_not_500(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = ConsoleConfig(
        api_base_url='https://api.internal:8443',
        qa_token='qa-tok',
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=tmp_path / 'history',
    )
    app = create_app(cfg, transport=_ok_transport())
    with TestClient(app) as client:
        def boom(*_args, **_kwargs):
            raise ValueError('bad header encoding')

        monkeypatch.setattr(app.state.client_verified, 'build_request', boom)
        resp = client.post('/api/qa/ask', json={'session_id': 's1', 'request_id': 'r1', 'question': 'hi'})
        assert resp.status_code == 400
        assert resp.json()['code'] == 'INVALID_TARGET'


def test_passcode_header_brute_force_rate_limit_across_middleware_config_and_files(tmp_path: Path):
    storage = UploadStorage(tmp_path / 'uploads')
    tmp_f = tmp_path / 'seed.txt'
    tmp_f.write_bytes(b'hello')
    stored = storage.store_staged(
        StagedUpload('file', 'seed.txt', tmp_f, 5, hashlib.sha256(b'hello').hexdigest())
    )

    cfg = ConsoleConfig(
        access_password='real-password',
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=tmp_path / 'history',
    )

    # 1. Middleware brute-force via X-Console-Passcode
    app1 = create_app(cfg)
    with TestClient(app1, client=('10.1.1.1', 12345)) as c1:
        for _ in range(10):
            assert c1.get('/api/sop/presets', headers={'X-Console-Passcode': 'wrong'}).status_code == 401
        r429 = c1.get('/api/sop/presets', headers={'X-Console-Passcode': 'real-password'})
        assert r429.status_code == 429
        assert r429.json()['code'] == 'RATE_LIMITED'
        assert 'retry-after' in r429.headers

    # 2. GET /api/config brute-force via X-Console-Passcode
    app2 = create_app(cfg)
    with TestClient(app2, client=('10.1.1.2', 12345)) as c2:
        for _ in range(10):
            r = c2.get('/api/config', headers={'X-Console-Passcode': 'wrong'})
            assert r.status_code == 200
            assert r.json()['authenticated'] is False
        r429 = c2.get('/api/config', headers={'X-Console-Passcode': 'real-password'})
        assert r429.status_code == 429
        assert r429.json()['code'] == 'RATE_LIMITED'

    # 3. GET /files/{key} brute-force via X-Console-Passcode (even from loopback!)
    app3 = create_app(cfg)
    with TestClient(app3, client=('127.0.0.1', 12345)) as c3:
        for _ in range(10):
            assert c3.get(f'/files/{stored.key}', headers={'X-Console-Passcode': 'wrong'}).status_code == 401
        r429 = c3.get(f'/files/{stored.key}', headers={'X-Console-Passcode': 'real-password'})
        assert r429.status_code == 429
        assert r429.json()['code'] == 'RATE_LIMITED'

    # 4. Valid passcode clears failure counter
    app4 = create_app(cfg)
    with TestClient(app4, client=('10.1.1.4', 12345)) as c4:
        for _ in range(5):
            assert c4.get('/api/sop/presets', headers={'X-Console-Passcode': 'wrong'}).status_code == 401
        assert c4.get('/api/sop/presets', headers={'X-Console-Passcode': 'real-password'}).status_code == 200
        for _ in range(5):
            assert c4.get('/api/sop/presets', headers={'X-Console-Passcode': 'wrong'}).status_code == 401
        assert c4.get('/api/sop/presets', headers={'X-Console-Passcode': 'real-password'}).status_code == 200


def test_login_revokes_previous_session_and_logout_deletes_cookie_with_matching_flags(tmp_path: Path):
    cfg = ConsoleConfig(
        access_password='pw-123',
        trust_proxy_headers=True,
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=tmp_path / 'history',
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        r1 = client.post('/api/auth/login', json={'passcode': 'pw-123'})
        assert r1.status_code == 200
        old_cookie = r1.cookies.get('console_session')
        assert old_cookie

        # Re-login while presenting old cookie -> old cookie MUST be revoked!
        r2 = client.post('/api/auth/login', json={'passcode': 'pw-123'})
        assert r2.status_code == 200
        new_cookie = r2.cookies.get('console_session')
        assert new_cookie and new_cookie != old_cookie

        # Old cookie no longer works
        with TestClient(app) as c_old:
            assert c_old.get('/api/sop/presets', headers={'Cookie': f'console_session={old_cookie}'}).status_code == 401

        # Logout delete_cookie includes HttpOnly, SameSite=lax, and Secure when HTTPS
        logout_resp = client.post('/api/auth/logout', headers={'X-Forwarded-Proto': 'https'})
        assert logout_resp.status_code == 200
        sc = logout_resp.headers.get('set-cookie', '').lower()
        assert 'httponly' in sc
        assert 'samesite=lax' in sc
        assert 'secure' in sc


# ── 5. SSRF Default-Deny, Host Hardening & TLS-Downgrade Rejection ───────────


def test_ssrf_default_deny_and_tls_downgrade_rejection(tmp_path: Path):
    cfg_default = ConsoleConfig(
        api_base_url='https://api.internal:8443',
        asr_base_url='http://asr.internal:18080',
        sop_token='sop-tok',
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=tmp_path / 'history',
    )
    app = create_app(cfg_default, transport=_ok_transport())
    with TestClient(app) as client:
        # Custom X-Target-Url denied by default when allowed_target_origins is empty
        r_custom = client.get('/api/sop/tasks/t-1', headers={'X-Target-Url': 'http://192.168.16.69:18117'})
        assert r_custom.status_code == 403
        assert r_custom.json()['code'] == 'TARGET_NOT_ALLOWED'

        # Matching default_api_url origin is still allowed
        r_same = client.get('/api/sop/tasks/t-1', headers={'X-Target-Url': 'https://api.internal:8443'})
        assert r_same.status_code == 200

        # Custom X-Target-Asr-Url denied by default when allowed_target_origins is empty
        r_asr_custom = client.post(
            '/api/sop/asr/tasks',
            files={'file': ('a.wav', b'RIFF1234', 'audio/wav')},
            headers={'X-Target-Asr-Url': 'http://192.168.16.105:18080'},
        )
        assert r_asr_custom.status_code == 403
        assert r_asr_custom.json()['code'] == 'TARGET_NOT_ALLOWED'

        # Matching default asr_base_url origin is allowed
        r_asr_same = client.post(
            '/api/sop/asr/tasks',
            files={'file': ('a.wav', b'RIFF1234', 'audio/wav')},
            headers={'X-Target-Asr-Url': 'http://asr.internal:18080'},
        )
        assert r_asr_same.status_code == 202

        # X-Target-Verify-Tls: false rejected by default
        r_tls = client.get('/api/sop/tasks/t-1', headers={'X-Target-Verify-Tls': 'false'})
        assert r_tls.status_code == 403
        assert r_tls.json()['code'] == 'TARGET_NOT_ALLOWED'

    # Even with allowlisted custom target, TLS downgrade stays rejected unless allow_insecure_tls=True
    cfg_allowlist = ConsoleConfig(
        api_base_url='https://api.internal:8443',
        allowed_target_origins=('https://192.168.16.69:18117',),
        allow_insecure_tls=False,
        upload_dir=str(tmp_path / 'uploads2'),
        history_dir=tmp_path / 'history2',
    )
    with TestClient(create_app(cfg_allowlist, transport=_ok_transport())) as client:
        assert client.get(
            '/api/sop/tasks/t-1',
            headers={'X-Target-Url': 'https://192.168.16.69:18117', 'X-Target-Verify-Tls': 'false'},
        ).status_code == 403
        assert client.get(
            '/api/sop/tasks/t-1',
            headers={'X-Target-Url': 'https://192.168.16.69:18117', 'X-Target-Verify-Tls': 'true'},
        ).status_code == 200


def test_is_dangerous_target_host_blocks_non_canonical_ips_metadata_ipv6_mapped_and_dns_rebind(
    monkeypatch: pytest.MonkeyPatch,
):
    dangerous = (
        '',
        'localhost',
        'sub.localhost',
        '127.0.0.1',
        '127.1',
        '127.0.1',
        '2130706433',
        '2852039166',
        '0x7f000001',
        '0x7f.0.0.1',
        '0xa9fea9fe',
        '0177.0.0.1',
        '169.254.169.254',
        '169.254.43518',
        '100.100.100.200',
        '0.0.0.0',
        '0.1.2.3',
        '224.0.0.1',
        '::',
        '::1',
        'fe80::1',
        'fe80::1%eth0',
        'fd00:ec2::254',
        'ff02::1',
        '::ffff:169.254.169.254',
        '::ffff:127.0.0.1',
        '::ffff:100.100.100.200',
        '::ffff:a9fe:a9fe',
        'metadata.google.internal',
    )
    for host in dangerous:
        assert _is_dangerous_target_host(host) is True, f'Expected dangerous host to be blocked: {host!r}'

    # Safe canonical LAN IP literals allowed
    assert _is_dangerous_target_host('192.168.16.69') is False
    assert _is_dangerous_target_host('10.10.20.30') is False

    # DNS rebinding resolution check + offline DNS failure tolerance
    def fake_getaddrinfo(host, port, **kwargs):
        if host == 'rebind-meta.corp':
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('169.254.169.254', 0))]
        if host == 'rebind-v6mapped.corp':
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, '', ('::ffff:127.0.0.1', 0, 0, 0))]
        if host == 'safe-lan.corp':
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('192.168.16.69', 0))]
        raise socket.gaierror(-2, 'Name or service not known')

    monkeypatch.setattr(socket, 'getaddrinfo', fake_getaddrinfo)
    assert _is_dangerous_target_host('rebind-meta.corp') is True
    assert _is_dangerous_target_host('rebind-v6mapped.corp') is True
    assert _is_dangerous_target_host('safe-lan.corp') is False
    assert _is_dangerous_target_host('offline-unresolvable.corp') is False

    # Even if an allowlist contains a hostname whose DNS flips to metadata IP, validate_target_origin rejects it
    with pytest.raises(TargetNotAllowedError):
        validate_target_origin('http://rebind-meta.corp:8080', allowed_origins=('http://rebind-meta.corp:8080',))
    assert validate_target_origin('http://safe-lan.corp:8080', allowed_origins=('http://safe-lan.corp:8080',)) == 'http://safe-lan.corp:8080'


# ── 6. Callback Auth, Timestamp Anti-Replay, 64KB Cap & 8 MiB Store Cap ──────


def test_callbacks_timestamp_anti_replay_unauth_rejection_and_size_caps(tmp_path: Path):
    # A. Secret configured: require fresh X-Signature-Timestamp (+-300s), drop raw timestamp-less fallback
    cfg_secret = ConsoleConfig(
        callback_secret='cb-secret-v212',
        upload_dir=str(tmp_path / 'uploads_s'),
        history_dir=tmp_path / 'history_s',
    )
    app_secret = create_app(cfg_secret)
    with TestClient(app_secret) as client:
        raw = b'{"event_type":"main_final"}'
        # Timestamp-less HMAC MUST be rejected now
        legacy_sig = hmac.new(b'cb-secret-v212', raw, hashlib.sha256).hexdigest()
        assert client.post(
            '/api/callbacks/sop',
            content=raw,
            headers={'Content-Type': 'application/json', 'X-Signature': f'sha256={legacy_sig}'},
        ).status_code == 401

        # Stale (>300s old) and far-future (>300s ahead) timestamps rejected
        now_int = int(wall_time())
        assert client.post(
            '/api/callbacks/sop',
            content=raw,
            headers=_signed_callback_headers('cb-secret-v212', raw, ts=now_int - 305),
        ).status_code == 401
        assert client.post(
            '/api/callbacks/sop',
            content=raw,
            headers=_signed_callback_headers('cb-secret-v212', raw, ts=now_int + 305),
        ).status_code == 401

        # Fresh timestamp succeeds
        assert client.post(
            '/api/callbacks/sop',
            content=raw,
            headers=_signed_callback_headers('cb-secret-v212', raw, ts=now_int),
        ).status_code == 200

        # >64 KiB callback body rejected with 413
        big_body = ('{"data":"' + ('a' * (64 * 1024)) + '"}').encode('utf-8')
        assert len(big_body) > 64 * 1024
        r413 = client.post(
            '/api/callbacks/qa',
            content=big_body,
            headers=_signed_callback_headers('cb-secret-v212', big_body, ts=now_int),
        )
        assert r413.status_code == 413
        assert r413.json()['code'] == 'CALLBACK_TOO_LARGE'

    # B. Secret empty: allow loopback OR authenticated session, reject external unauthenticated
    cfg_nosecret = ConsoleConfig(
        callback_secret='',
        access_password='pw',
        upload_dir=str(tmp_path / 'uploads_n'),
        history_dir=tmp_path / 'history_n',
    )
    app_nosecret = create_app(cfg_nosecret)
    with TestClient(app_nosecret, client=('203.0.113.5', 44444)) as ext_client:
        assert ext_client.post('/api/callbacks/sop', json={'ok': 1}).status_code == 401
        assert ext_client.post('/api/auth/login', json={'passcode': 'pw'}).status_code == 200
        assert ext_client.post('/api/callbacks/sop', json={'ok': 2}).status_code == 200
    with TestClient(app_nosecret, client=('127.0.0.1', 44445)) as local_client:
        assert local_client.post('/api/callbacks/qa', json={'ok': 3}).status_code == 200

    # C. CallbackStore total retained serialized bytes cap evicts oldest entries across buckets
    store = CallbackStore(maxlen=200, max_total_bytes=4096)
    for i in range(15):
        kind = 'sop' if i % 2 == 0 else 'qa'
        store.record(kind, {}, {'i': i, 'pad': 'x' * 500})
    assert store._total_bytes <= 4096
    retained = store.list()
    assert len(retained) < 15
    assert retained[0]['payload']['i'] == 14


# ── 7. Files, Upload Host Fallback, ASR Streaming, Assets, CSRF & Quotas ─────


def test_files_auth_modes_and_hardened_download_headers(tmp_path: Path):
    storage = UploadStorage(tmp_path / 'uploads')
    src = tmp_path / 'sample.txt'
    src.write_bytes(b'safe-content')
    stored = storage.store_staged(
        StagedUpload('file', 'sample.txt', src, 12, hashlib.sha256(b'safe-content').hexdigest())
    )

    # 1. access_password set, file_token empty: loopback allowed, external unauth 401, session allowed
    cfg_pw = ConsoleConfig(
        access_password='pw',
        file_token='',
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=tmp_path / 'history',
    )
    app_pw = create_app(cfg_pw)
    with TestClient(app_pw, client=('127.0.0.1', 50000)) as local_client:
        r_local = local_client.get(f'/files/{stored.key}')
        assert r_local.status_code == 200
        assert r_local.content == b'safe-content'
        assert r_local.headers['content-disposition'].startswith('attachment;')
        assert r_local.headers['content-security-policy'] == 'sandbox'
        assert r_local.headers['cache-control'] == 'no-store'

    with TestClient(app_pw, client=('198.51.100.7', 50000)) as ext_client:
        assert ext_client.get(f'/files/{stored.key}').status_code == 401
        assert ext_client.post('/api/auth/login', json={'passcode': 'pw'}).status_code == 200
        assert ext_client.get(f'/files/{stored.key}').status_code == 200

    # 2. access_password empty & allow_anonymous=False -> external 401; allow_anonymous=True -> external 200
    cfg_no_anon = ConsoleConfig(upload_dir=str(tmp_path / 'uploads'), allow_anonymous=False)
    with TestClient(create_app(cfg_no_anon), client=('198.51.100.8', 50000)) as c_ext:
        assert c_ext.get(f'/files/{stored.key}').status_code == 401
    cfg_anon = ConsoleConfig(upload_dir=str(tmp_path / 'uploads'), allow_anonymous=True)
    with TestClient(create_app(cfg_anon), client=('198.51.100.8', 50000)) as c_anon:
        assert c_anon.get(f'/files/{stored.key}').status_code == 200


def test_qa_upload_ignores_host_header_when_file_host_origin_empty(tmp_path: Path):
    cfg = ConsoleConfig(
        api_base_url='https://api.internal:8443',
        qa_token='qa-tok',
        file_host_origin='',
        listen_port=18188,
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=tmp_path / 'history',
    )
    app = create_app(cfg, transport=_ok_transport())
    with TestClient(app) as client:
        resp = client.post(
            '/api/qa/upload',
            files={'file': ('manual.txt', b'hello manual', 'text/plain')},
            headers={'Host': 'evil.attacker.example:9999'},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body['file_url'].startswith('http://127.0.0.1:18188/files/')
        assert 'evil.attacker.example' not in body['file_url']


def test_asr_upload_streams_temp_file_without_read_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    captured_body: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_body.append(request.content)
        return httpx.Response(
            200,
            json={'Response': {'RequestId': 'req-stream', 'Data': {'TaskId': 99, 'Bytes': len(request.content)}}},
        )

    cfg = ConsoleConfig(
        asr_base_url='http://asr.internal:18080',
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=tmp_path / 'history',
    )
    app = create_app(cfg, transport=httpx.MockTransport(handler))
    payload = b'RIFF' + (b'A' * 150_000)

    def forbid_read_bytes(self: Path) -> bytes:
        raise AssertionError('Path.read_bytes() must not be used for ASR audio upload')

    monkeypatch.setattr(Path, 'read_bytes', forbid_read_bytes)
    with TestClient(app) as client:
        resp = client.post(
            '/api/sop/asr/tasks',
            files={'file': ('stream_test.wav', payload, 'audio/wav')},
        )
        assert resp.status_code == 202
        assert resp.json()['task_id'] == 99
        assert resp.json()['bytes'] == len(payload)
        assert captured_body == [payload]


def test_assets_block_dotfiles_and_disallowed_extensions_json_cap_q_cap_and_csrf_proxy_trust(tmp_path: Path):
    web_dir = tmp_path / 'web'
    (web_dir / 'sub').mkdir(parents=True)
    (web_dir / '.env').write_text('SECRET=1', encoding='utf-8')
    (web_dir / 'sub' / '.hidden.js').write_text('console.log(1)', encoding='utf-8')
    (web_dir / 'leak.py').write_text('x = 1', encoding='utf-8')
    (web_dir / 'ok.js').write_text('export const ok = 1;', encoding='utf-8')

    cfg = ConsoleConfig(
        api_base_url='https://api.internal:8443',
        web_dir=str(web_dir),
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=tmp_path / 'history',
        trust_proxy_headers=False,
    )
    app = create_app(cfg, transport=_ok_transport())
    with TestClient(app) as client:
        # Assets hardening
        assert client.get('/assets/.env').status_code == 404
        assert client.get('/assets/sub/.hidden.js').status_code == 404
        assert client.get('/assets/leak.py').status_code == 404
        assert client.get('/assets/ok.js').status_code == 200

        # Query q max_length=256 on /api/qa/library/chunks
        assert client.get('/api/qa/library/chunks', params={'document_id': 'd1', 'q': 'x' * 256}).status_code == 200
        assert client.get('/api/qa/library/chunks', params={'document_id': 'd1', 'q': 'x' * 257}).status_code == 422

        # JSON body size cap (10 MiB -> 413)
        r413 = client.post(
            '/api/sop/meetings/start',
            content=b'{}',
            headers={'Content-Type': 'application/json', 'Content-Length': str(10 * 1024 * 1024 + 1)},
        )
        assert r413.status_code == 413
        assert r413.json()['code'] == 'PAYLOAD_TOO_LARGE'

        # CSRF checks origin_scheme == req_scheme AND ignores X-Forwarded-* when trust_proxy_headers=False
        r_scheme = client.post(
            '/api/sop/meetings/start',
            json={},
            headers={'Origin': 'https://testserver:80', 'Host': 'testserver:80'},
        )
        assert r_scheme.status_code == 403
        assert r_scheme.json()['code'] == 'CSRF_REJECTED'

        r_spoof_xfh = client.post(
            '/api/sop/meetings/start',
            json={},
            headers={
                'Origin': 'https://evil.proxy',
                'X-Forwarded-Host': 'evil.proxy',
                'X-Forwarded-Proto': 'https',
            },
        )
        assert r_spoof_xfh.status_code == 403
        assert r_spoof_xfh.json()['code'] == 'CSRF_REJECTED'

    # With trust_proxy_headers=True, X-Forwarded-Host / X-Forwarded-Proto are respected
    cfg_proxy = ConsoleConfig(
        api_base_url='https://api.internal:8443',
        upload_dir=str(tmp_path / 'uploads2'),
        history_dir=tmp_path / 'history2',
        trust_proxy_headers=True,
    )
    with TestClient(create_app(cfg_proxy, transport=_ok_transport())) as pclient:
        r_ok = pclient.post(
            '/api/sop/meetings/start',
            json={},
            headers={
                'Origin': 'https://console.corp.local',
                'X-Forwarded-Host': 'console.corp.local',
                'X-Forwarded-Proto': 'https',
            },
        )
        assert r_ok.status_code == 200


@pytest.mark.anyio
async def test_storage_multipart_part_cap_and_upload_quotas(tmp_path: Path):
    boundary = '----PartCapBoundary'
    parts = ''.join(
        f'--{boundary}\r\nContent-Disposition: form-data; name="f{i}"\r\n\r\nv{i}\r\n'
        for i in range(65)
    )
    raw = (parts + f'--{boundary}--\r\n').encode('utf-8')

    class _Req:
        headers = {
            'content-type': f'multipart/form-data; boundary={boundary}',
            'content-length': str(len(raw)),
        }

        async def stream(self):
            yield raw

    with pytest.raises(UploadError) as exc_info:
        async with parse_multipart_request(_Req(), staging_dir=tmp_path):  # type: ignore[arg-type]
            pass
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == 'TOO_MANY_MULTIPART_PARTS'

    # UploadStorage file count & total byte quotas
    quota_storage = UploadStorage(tmp_path / 'quota_files', max_upload_bytes=1000, max_total_bytes=100, max_files=2)
    for idx in range(2):
        f = tmp_path / f'f{idx}.txt'
        f.write_bytes(b'12345')
        quota_storage.store_staged(StagedUpload('file', f.name, f, 5, hashlib.sha256(b'12345').hexdigest()))
    f3 = tmp_path / 'f3.txt'
    f3.write_bytes(b'12345')
    with pytest.raises(UploadError) as count_exc:
        quota_storage.store_staged(StagedUpload('file', f3.name, f3, 5, hashlib.sha256(b'12345').hexdigest()))
    assert count_exc.value.code == 'STORAGE_QUOTA_EXCEEDED'

    byte_storage = UploadStorage(tmp_path / 'quota_bytes', max_upload_bytes=1000, max_total_bytes=10, max_files=10)
    b1 = tmp_path / 'b1.txt'
    b1.write_bytes(b'123456')
    byte_storage.store_staged(StagedUpload('file', b1.name, b1, 6, hashlib.sha256(b'123456').hexdigest()))
    b2 = tmp_path / 'b2.txt'
    b2.write_bytes(b'123456')
    with pytest.raises(UploadError) as byte_exc:
        byte_storage.store_staged(StagedUpload('file', b2.name, b2, 6, hashlib.sha256(b'123456').hexdigest()))
    assert byte_exc.value.code == 'STORAGE_QUOTA_EXCEEDED'


def test_history_store_windows_reserved_names_archive_cap_and_cache_cap(tmp_path: Path):
    for bad in ('CON', 'con', 'PRN', 'AUX', 'NUL', 'COM1', 'COM9', 'LPT1', 'LPT9', 'NUL.v1', 'con.backup'):
        with pytest.raises(ValueError):
            validate_record_id(bad)

    store = HistoryStore(tmp_path / 'hist', max_archives=3, max_cache_entries=2)
    for i in range(3):
        store.save_snapshot(_minimal_sop_snapshot(f'mtg-{i}'), record_id=f'arch-{i}')

    # Updating an existing archive at quota still works
    store.save_snapshot(_minimal_sop_snapshot('mtg-0'), record_id='arch-0', notes='updated')

    # Creating a 4th archive exceeds max_archives=3
    with pytest.raises(ValueError, match='上限'):
        store.save_snapshot(_minimal_sop_snapshot('mtg-3'), record_id='arch-3')

    # list_summaries returns all 3 while bounding _summary_cache to max_cache_entries=2
    summaries = store.list_summaries()
    assert len(summaries) == 3
    assert len(store._summary_cache) <= 2


def test_parsers_header_line_no_redos_linear_time():
    adversarial = ('=' * 50_000) + 'a'
    started = monotonic()
    res = parse_transcript(adversarial)
    elapsed_ms = (monotonic() - started) * 1000.0
    assert res['count'] == 1
    assert elapsed_ms < 50.0, f'parse_transcript took {elapsed_ms:.1f}ms (possible ReDoS)'
