"""Security hardening regression tests for v2.1.2 core API & platform fixes."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import logging
import os
from pathlib import Path
import stat
from threading import Thread
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import MagicMock
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi.testclient import TestClient
import httpx
from pydantic import SecretStr
import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects import mysql as mysql_dialect
import yaml

from preflight_ai.app import allinone
from preflight_ai.app.qa_api import TurnStreamHub, create_qa_app
from preflight_ai.app.risk_api import create_risk_app
from preflight_ai.app.v07_api import create_app
from preflight_ai.app.v08_sender import _sanitize_boot_url
from preflight_ai.modules.qa import knowledge as qa_knowledge
from preflight_ai.modules.qa.turns import TurnError
from preflight_ai.platform import db_compat, qa_docreader, qa_embedding, qa_rerank
from preflight_ai.platform.asgi_auth import BearerAuthMiddleware, SecurityHeadersMiddleware
from preflight_ai.platform.config import Settings
from preflight_ai.platform.hiagent_model import _parse_json_dict, _strip_fence
from preflight_ai.platform.logging_setup import RedactingFormatter, _make_formatter, redact_secrets
from preflight_ai.platform.qa_provider import ProviderError, _has_unsafe_path, _is_forbidden_host, http_url
from preflight_ai.platform.sop_v07_store import _drop_stale_mysql_index


_EXPECTED_SEC_HEADERS = {
    'x-content-type-options': 'nosniff',
    'x-frame-options': 'DENY',
    'content-security-policy': "default-src 'none'; frame-ancestors 'none'",
    'referrer-policy': 'no-referrer',
    'cache-control': 'no-store',
}


def _assert_security_headers(headers) -> None:
    for key, expected in _EXPECTED_SEC_HEADERS.items():
        assert headers.get(key) == expected, f'missing/wrong header {key}: {headers.get(key)!r}'


def _make_docx_bytes(
    document_xml: bytes,
    *,
    content_types_xml: bytes | None = None,
    styles_xml: bytes | None = None,
    numbering_xml: bytes | None = None,
) -> bytes:
    buf = BytesIO()
    ct = content_types_xml or (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        b'<Override PartName="/word/document.xml" '
        b'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        b'</Types>'
    )
    with ZipFile(buf, 'w', compression=ZIP_DEFLATED) as zf:
        zf.writestr('[Content_Types].xml', ct)
        zf.writestr('word/document.xml', document_xml)
        if styles_xml is not None:
            zf.writestr('word/styles.xml', styles_xml)
        if numbering_xml is not None:
            zf.writestr('word/numbering.xml', numbering_xml)
    return buf.getvalue()


class _StubTurns:
    def submit(self, body):
        self.last_body = body

    def events(self, session_id, request_id):
        return [
            ('progress', {'stage': 'faq_match'}),
            ('done', {'request_id': request_id, 'status': 'faq_answered', 'answer': 'ok', 'sources': [], 'uncovered': []}),
        ]

    def suggest(self, query):
        return {'items': []}


# ── 1. OpenAPI/Docs Off + SecurityHeadersMiddleware + allinone Hardening ──────


def test_openapi_docs_disabled_and_security_headers_across_all_three_apps(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite:///{(tmp_path / "sec.db").as_posix()}',
        service_token=SecretStr('sop-tok-1'),
        qa_enabled=True,
        qa_service_token=SecretStr('qa-tok-1'),
        qa_provider_token=SecretStr('prov-tok-1'),
        qa_file_token=SecretStr('file-tok-1'),
        risk_interpretation_enabled=True,
        risk_interpretation_record_history=False,
        risk_service_token=SecretStr('risk-tok-1'),
    )
    app = create_app(settings, qa=(_StubTurns(), None))
    assert app.openapi_url is None
    assert app.docs_url is None
    assert app.redoc_url is None

    with TestClient(app) as client:
        for path in ('/openapi.json', '/docs', '/redoc'):
            resp = client.get(path)
            assert resp.status_code == 404
            assert 'detail' not in resp.json()
            assert resp.json()['code'] == 'NOT_FOUND'
            _assert_security_headers(resp.headers)

        # /healthz 200
        health = client.get('/healthz')
        assert health.status_code == 200
        _assert_security_headers(health.headers)

        # Unauthenticated 401 across SOP, QA, Risk all carry security headers
        for method, path in (
            ('GET', '/api/v1/sop/tasks/nonexistent'),
            ('POST', '/api/v1/qa/suggestions'),
            ('POST', '/api/v1/risk/interpret'),
        ):
            r = client.request(method, path)
            assert r.status_code == 401
            _assert_security_headers(r.headers)

        # Mounted QA 404/405 return sanitized QA envelope (no FastAPI detail) + security headers
        qa_hdr = {'Authorization': 'Bearer qa-tok-1'}
        qa_404 = client.get('/api/v1/qa/does-not-exist', headers=qa_hdr)
        assert qa_404.status_code == 404
        assert set(qa_404.json()) == {'code', 'message'}
        assert qa_404.json()['code'] == 'NOT_FOUND'
        _assert_security_headers(qa_404.headers)

        qa_405 = client.get('/api/v1/qa/suggestions', headers=qa_hdr)
        assert qa_405.status_code == 405
        assert qa_405.json()['code'] == 'METHOD_NOT_ALLOWED'
        _assert_security_headers(qa_405.headers)

    # Standalone SecurityHeadersMiddleware preserves existing Cache-Control
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse

    mini = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    mini.add_middleware(SecurityHeadersMiddleware)

    @mini.get('/cached')
    def cached():
        return JSONResponse({'ok': True}, headers={'Cache-Control': 'public, max-age=60'})

    with TestClient(mini) as client:
        r = client.get('/cached')
        assert r.headers['cache-control'] == 'public, max-age=60'
        assert r.headers['x-content-type-options'] == 'nosniff'
        assert r.headers['x-frame-options'] == 'DENY'


def test_allinone_no_server_header_port_validation_no_redirect_and_ephemeral_tokens():
    # 1. --no-server-header + ephemeral loopback tokens when standalone URLs default/loopback
    specs = allinone.build_process_specs({
        'QA_ENABLED': 'true',
        'CONSOLE_ENABLED': 'true',
        'QA_PROVIDER_BASE_URL': 'http://127.0.0.1:18118',
        'QA_PROVIDER_TOKEN': '',
        'QA_FILE_ORIGIN': 'http://127.0.0.1:18118',
        'QA_FILE_TOKEN': '',
        'SERVICE_TOKEN': 'prod-service-tok',
    })
    api_spec = next(s for s in specs if s.name == 'api')
    qa_spec = next(s for s in specs if s.name == 'qa-worker')
    console_spec = next(s for s in specs if s.name == 'test-console')
    assert '--no-server-header' in api_spec.cmd
    assert qa_spec.env is not None
    prov_tok = qa_spec.env['QA_PROVIDER_TOKEN']
    file_tok = qa_spec.env['QA_FILE_TOKEN']
    assert len(prov_tok) >= 32 and len(file_tok) >= 32
    assert prov_tok != file_tok
    assert prov_tok != 'prod-service-tok'
    assert api_spec.env['QA_PROVIDER_TOKEN'] == prov_tok
    assert 'CONSOLE_FILE_TOKEN' not in console_spec.env

    # 2. External provider / multi-origin file mode must NOT fabricate fake tokens
    ext_specs = allinone.build_process_specs({
        'QA_ENABLED': 'true',
        'CONSOLE_ENABLED': 'true',
        'QA_PROVIDER_BASE_URL': 'https://biz.example.com',
        'QA_PROVIDER_TOKEN': '',
        'QA_FILE_ORIGIN': 'https://files.example.com,http://127.0.0.1:18118',
        'QA_FILE_TOKEN': '',
    })
    ext_qa = next(s for s in ext_specs if s.name == 'qa-worker')
    assert ext_qa.env is None

    # 3. Port validation rejects invalid values
    for bad_port in ('0', '65536', '-1', 'abc', '8443;id', '8443/foo', '²'):
        with pytest.raises(ValueError, match='API_INTERNAL_PORT'):
            allinone.build_process_specs({'API_INTERNAL_PORT': bad_port})
        with pytest.raises(ValueError, match='CONSOLE_INTERNAL_PORT'):
            allinone.build_process_specs({'CONSOLE_INTERNAL_PORT': bad_port})
        assert allinone.run_healthcheck({'API_INTERNAL_PORT': bad_port, 'CONSOLE_ENABLED': 'false'}) is False

    # 4. Healthcheck disables HTTP redirects
    hits: list[str] = []

    class _RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if self.path == '/healthz':
                self.send_response(302)
                self.send_header('Location', '/target')
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'ok')

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), _RedirectHandler) as srv:
        t = Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        t.start()
        try:
            ok = allinone.run_healthcheck(
                {'API_INTERNAL_PORT': str(srv.server_port), 'CONSOLE_ENABLED': 'false'},
                timeout=2.0,
            )
            assert ok is False
            assert hits == ['/healthz']
        finally:
            srv.shutdown()
            t.join()


# ── 2. ReDoS Elimination ──────────────────────────────────────────────────────


def test_redos_eliminated_in_hiagent_fence_and_md_table_sep():
    # hiagent_model._strip_fence & _parse_json_dict on unclosed fence + 20k spaces
    evil_fence = '```json' + (' ' * 20_000)
    t0 = perf_counter()
    assert _strip_fence(evil_fence) == '```json'
    assert _parse_json_dict(evil_fence) is None
    elapsed_ms = (perf_counter() - t0) * 1000.0
    assert elapsed_ms < 50.0, f'fence parsing too slow: {elapsed_ms:.1f}ms'

    # Normal fence semantics preserved
    assert _strip_fence('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert _strip_fence('结果如下：\n```\n{"a": 1}\n```\n完成。') == '{"a": 1}'
    assert _parse_json_dict('说明' * 60 + '\n```json\n{"k": "v"}\n```') == {'k': 'v'}

    # qa_docreader._MD_TABLE_SEP & _is_md_table_sep on 20k spaces
    evil_lines = [
        ' ' * 20_000 + 'x',
        '|' + ' ' * 20_000 + 'x',
        '---|---' + ' ' * 20_000 + 'x',
        '| --- ' * 2_000 + 'x',
    ]
    t1 = perf_counter()
    for line in evil_lines:
        assert qa_docreader._is_md_table_sep(line) is False
        assert qa_docreader._MD_TABLE_SEP.match(line) is None
    elapsed_md_ms = (perf_counter() - t1) * 1000.0
    assert elapsed_md_ms < 50.0, f'_MD_TABLE_SEP too slow: {elapsed_md_ms:.1f}ms'

    # Valid Markdown table separator rows still match
    for valid in ('| --- | --- |', '  | :--- | :---: | ---: |  \n', '---|---', '|:---|---:|'):
        assert qa_docreader._is_md_table_sep(valid) is True


# ── 3. DOCX Logical Bomb, Archive Ratio Clamp, Safe XML & Private Jieba ──────


def test_docx_vmerge_logical_bomb_and_row_cell_caps():
    assert qa_docreader._DOCX_MAX_EXTRACTED_CHARS == 16_000_000
    assert qa_docreader._DOCX_MAX_TABLE_ROWS == 20_000
    assert qa_docreader._DOCX_MAX_TABLE_CELLS == 100_000

    # vMerge bomb: incompressible 50 KB cell (ZIP ratio ~1:1) repeated across 350 rows -> 17.5 MB > 16 MB logical limit!
    import hashlib

    big_text = ''.join(hashlib.sha256(f'blk-{i}'.encode()).hexdigest() for i in range(782))  # ~50,048 chars
    w_ns = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
    first_row = (
        f'<w:tr><w:tc><w:tcPr><w:vMerge w:val="restart"/></w:tcPr><w:p><w:r><w:t>{big_text}</w:t></w:r></w:p></w:tc>'
        f'<w:tc><w:p><w:r><w:t>c</w:t></w:r></w:p></w:tc></w:tr>'
    )
    cont_row = (
        '<w:tr><w:tc><w:tcPr><w:vMerge/></w:tcPr><w:p/></w:tc>'
        '<w:tc><w:p><w:r><w:t>x</w:t></w:r></w:p></w:tc></w:tr>'
    )
    doc_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:document xmlns:w="{w_ns}"><w:body><w:tbl>'
        f'{first_row}{cont_row * 350}'
        f'</w:tbl></w:body></w:document>'
    ).encode('utf-8')
    docx_bytes = _make_docx_bytes(doc_xml)
    with pytest.raises(qa_docreader.ParseError, match='字符数超过上限'):
        qa_docreader._parse_docx_local(docx_bytes)

    # gridSpan cell explosion: 2,000 rows x gridSpan=64 = 128,000 cells > 100,000 cap
    wide_row = '<w:tr><w:tc><w:tcPr><w:gridSpan w:val="64"/></w:tcPr><w:p><w:r><w:t>a</w:t></w:r></w:p></w:tc></w:tr>'
    tbl_el = qa_docreader.safe_xml_fromstring(f'<w:tbl xmlns:w="{w_ns}">{wide_row * 1600}</w:tbl>')
    with pytest.raises(qa_docreader.ParseError, match='单元格数超过上限'):
        qa_docreader._extract_docx_table_items(tbl_el)

    # Row cap: > 20,000 rows
    tiny_row = '<w:tr><w:tc><w:p><w:r><w:t>a</w:t></w:r></w:p></w:tc></w:tr>'
    many_rows_el = qa_docreader.safe_xml_fromstring(f'<w:tbl xmlns:w="{w_ns}">{tiny_row * 20_005}</w:tbl>')
    with pytest.raises(qa_docreader.ParseError, match='表格行数超过上限'):
        qa_docreader._extract_docx_table_items(many_rows_el)


def test_bounded_zip_stream_clamps_forged_compress_size_with_archive_size():
    # Forged header claims compress_size=500000, but actual archive is only 100 bytes; reading 70 KB must trigger ratio error!
    payload = b'A' * 70_000
    bounded = qa_docreader._BoundedZipStream(
        BytesIO(payload),
        compress_size=500_000,
        max_bytes=10 * 1024 * 1024,
        max_ratio=200,
        archive_size=100,
    )
    with pytest.raises(qa_docreader.ParseError, match='压缩异常'):
        while bounded.read(32768):
            pass


def test_safe_xml_rejects_doctype_entity_and_deep_nesting():
    xxe_payload = b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><root>&xxe;</root>'
    lol_payload = b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]><root>&lol;</root>'

    for bad_xml in (xxe_payload, lol_payload):
        with pytest.raises(qa_docreader.ParseError, match='不允许的 DTD/实体声明'):
            qa_docreader.safe_xml_fromstring(bad_xml)
        with pytest.raises(qa_docreader.ParseError, match='不允许的 DTD/实体声明'):
            list(qa_docreader.safe_xml_iterparse(BytesIO(bad_xml), events=('start', 'end')))

    # Deep nesting > 128 rejected in both helpers
    deep = b'<a>' * 135 + b'x' + b'</a>' * 135
    with pytest.raises(qa_docreader.ParseError, match='嵌套层级过深'):
        qa_docreader.safe_xml_fromstring(deep)
    with pytest.raises(qa_docreader.ParseError, match='嵌套层级过深'):
        list(qa_docreader.safe_xml_iterparse(BytesIO(deep), events=('start', 'end')))

    # DOCX with DOCTYPE in document.xml, styles.xml, numbering.xml, and [Content_Types].xml
    w_ns = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
    ok_doc = f'<?xml version="1.0"?><w:document xmlns:w="{w_ns}"><w:body><w:p><w:r><w:t>正常正文</w:t></w:r></w:p></w:body></w:document>'.encode()
    dtd_doc = f'<?xml version="1.0"?><!DOCTYPE w [<!ENTITY a "b">]><w:document xmlns:w="{w_ns}"><w:body><w:p><w:r><w:t>x</w:t></w:r></w:p></w:body></w:document>'.encode()
    dtd_styles = f'<?xml version="1.0"?><!DOCTYPE s><w:styles xmlns:w="{w_ns}"/>'.encode()
    dtd_num = f'<?xml version="1.0"?><!DOCTYPE n><w:numbering xmlns:w="{w_ns}"/>'.encode()
    dtd_ct = (
        b'<?xml version="1.0"?><!DOCTYPE Types>'
        b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        b'<Override PartName="/word/document.xml" '
        b'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        b'</Types>'
    )

    with pytest.raises(qa_docreader.ParseError, match='DTD/实体声明'):
        qa_docreader._parse_docx_local(_make_docx_bytes(dtd_doc))
    with pytest.raises(qa_docreader.ParseError, match='DTD/实体声明'):
        qa_docreader._parse_docx_local(_make_docx_bytes(ok_doc, styles_xml=dtd_styles))
    with pytest.raises(qa_docreader.ParseError, match='DTD/实体声明'):
        qa_docreader._parse_docx_local(_make_docx_bytes(ok_doc, numbering_xml=dtd_num))
    with pytest.raises(qa_docreader.ParseError, match='DTD/实体声明'):
        qa_knowledge._checked_format('evil.docx', _make_docx_bytes(ok_doc, content_types_xml=dtd_ct))

    # Normal DOCX still parses cleanly
    chunks = qa_docreader._parse_docx_local(_make_docx_bytes(ok_doc))
    assert chunks and '正常正文' in chunks[0]['quote']


def test_jieba_tokenizer_uses_private_tmp_dir():
    import tempfile

    tok = qa_knowledge._tokenizer()
    assert tok.tmp_dir is not None
    tmp_path = Path(tok.tmp_dir)
    assert tmp_path.is_dir()
    assert tmp_path != Path(tempfile.gettempdir())
    assert 'preflight-jieba-' in tmp_path.name
    if hasattr(os, 'getuid'):
        mode = stat.S_IMODE(os.lstat(tmp_path).st_mode)
        assert (mode & 0o077) == 0


# ── 4. SSRF Filter Hardening ──────────────────────────────────────────────────


@pytest.mark.parametrize('forbidden_host', [
    '169.254.169.254',
    '169.254.0.1',
    '100.100.100.200',
    '0.0.0.0',
    '0.1.2.3',
    '224.0.0.1',
    '::',
    'fe80::1',
    'fd00:ec2::254',
    'ff02::1',
    '::ffff:169.254.169.254',
    '::ffff:a9fe:a9fe',
    '::ffff:100.100.100.200',
    '::ffff:0.0.0.1',
    '[::ffff:169.254.169.254]',
    '2852039166',          # decimal integer IP
    '0xa9fea9fe',          # hex integer IP
    '0x7f.0.0.1',          # mixed hex IPv4
    '0251.0376.0251.0376', # octal leading-zero IPv4
    '0177.0.0.1',          # octal loopback
    '127.1',               # 2-part shorthand IPv4
    '169.254.43518',       # 3-part shorthand IPv4
    'metadata.google.internal',
])
def test_ssrf_blocks_metadata_ipv6_mapped_and_non_canonical_numeric_ipv4(forbidden_host):
    assert _is_forbidden_host(forbidden_host) is True


@pytest.mark.parametrize('allowed_url', [
    'http://127.0.0.1:18118/files/manual.pdf',
    'http://10.0.0.8:8088/files/manual.pdf',
    'http://192.168.16.102:8088/files/manual.pdf',
    'http://test-console:18118/files/manual.pdf',
    'https://files.example.com/v1/doc.pdf',
])
def test_ssrf_preserves_canonical_loopback_and_intranet_allowlists(allowed_url):
    assert http_url(allowed_url).host is not None


@pytest.mark.parametrize('bad_url', [
    'http://[::ffff:169.254.169.254]/latest/meta-data/',
    'http://[::ffff:a9fe:a9fe]/latest/meta-data/',
    'http://[::ffff:100.100.100.200]/latest/meta-data/',
    'http://[fd00:ec2::254]/latest/meta-data/',
    'http://2852039166/latest/meta-data/',
    'http://0xa9fea9fe/latest/meta-data/',
    'http://169.254.43518/latest/meta-data/',
    'http://127.1/secret',
    'http://0.1.2.3/secret',
    'https://files.example/%252e%252e/etc/passwd',
    'https://files.example/%25252e%25252e/etc/passwd',
    'https://files.example/%255c/etc/passwd',
    'https://files.example/%2500/doc.pdf',
])
def test_http_url_rejects_ssrf_and_double_encoded_traversal(bad_url):
    with pytest.raises(ProviderError):
        http_url(bad_url)


def test_has_unsafe_path_multi_round_unquote():
    assert _has_unsafe_path('https://files.example/%252e%252e/secret') is True
    assert _has_unsafe_path('https://files.example/%2525252e%2525252e/secret') is True
    assert _has_unsafe_path('https://files.example/manual%20v1.pdf') is False


# ── 5. Log Redaction on exc_info=True, CRLF Injection & Sender Boot URL ──────


def test_redacting_formatter_masks_exc_info_and_http_userinfo():
    formatter = _make_formatter()
    assert isinstance(formatter, RedactingFormatter)

    try:
        raise RuntimeError(
            'upstream failed header=Bearer SuperSecret999 '
            'url=https://ops:TopSecretPass@api.example:8443/v1 '
            'dsn=mysql+pymysql://u:DbSecret42@10.0.0.5:2881/db'
        )
    except RuntimeError:
        import sys

        rec = logging.LogRecord(
            'preflight.test',
            logging.ERROR,
            __file__,
            1,
            'request failed api_key=RawKey777',
            (),
            sys.exc_info(),
        )
        formatted = formatter.format(rec)

    for secret in ('SuperSecret999', 'TopSecretPass', 'DbSecret42', 'RawKey777'):
        assert secret not in formatted, f'secret leaked in traceback: {secret}'
    assert 'header=Bearer ***' in formatted
    assert 'https://ops:***@api.example:8443/v1' in formatted
    assert 'mysql+pymysql://u:***@10.0.0.5:2881/db' in formatted
    assert 'api_key=***' in formatted
    # Non-credential URLs remain intact
    assert redact_secrets('https://api.example:8443/v1/healthz') == 'https://api.example:8443/v1/healthz'


def test_crlf_log_injection_sanitized_in_asgi_auth_v07_and_qa(caplog, tmp_path):
    # Direct ASGI scope injection into BearerAuthMiddleware
    async def ok_app(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'ok'})

    mw = BearerAuthMiddleware(
        ok_app,
        expected_token=b'tok',
        log_prefix='test',
    )
    scope = {
        'type': 'http',
        'method': 'GET\r\nFAKE_METHOD',
        'path': '/api/v1/test\r\nINFO forged_log_entry=1',
        'headers': [],
        'state': {'request_id': 'req-1\nINJECTED'},
    }

    async def noop_receive():
        return {'type': 'http.request', 'body': b'', 'more_body': False}

    async def noop_send(_msg):
        pass

    with caplog.at_level(logging.INFO, logger='preflight.api.auth'):
        asyncio.run(mw(scope, noop_receive, noop_send))

    assert caplog.records
    for rec in caplog.records:
        msg = rec.getMessage()
        assert '\r' not in msg and '\n' not in msg
        assert '\\r\\n' in msg or '\\n' in msg

    # v08_sender boot URL strips userinfo, query, fragment, and control chars
    assert _sanitize_boot_url('https://svc:Pass123@cb.example:8443/api/cb?token=abc#frag') == 'https://cb.example:8443/api/cb'
    sanitized_crlf = _sanitize_boot_url('https://cb.example/hook\r\nFAKE')
    assert '\r' not in sanitized_crlf and '\n' not in sanitized_crlf
    assert _sanitize_boot_url('') == '-'


# ── 6. Catch-All Envelopes, Resource Caps, Auth Isolation, Config & DDL ───────


def test_v07_and_qa_catch_all_handlers_nested_json_and_unhandled_500(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite:///{(tmp_path / "err.db").as_posix()}',
        service_token=SecretStr('sop-tok'),
        qa_enabled=True,
        qa_service_token=SecretStr('qa-tok'),
        qa_provider_token=SecretStr('prov-tok'),
    )

    class _ExplodingTurns(_StubTurns):
        def suggest(self, query):
            raise RuntimeError('internal db secret details')

    app = create_app(settings, qa=(_ExplodingTurns(), None))

    # Deeply nested JSON on SOP returns sanitized JSON problem envelope (no plain-text 500)
    nested_json = ('{"a":' * 5000) + '1' + ('}' * 5000)
    with TestClient(app) as client:
        resp = client.post(
            '/api/v1/sop/meetings/start',
            headers={'Authorization': 'Bearer sop-tok', 'Content-Type': 'application/json'},
            content=nested_json,
        )
        assert resp.status_code in (400, 422)
        body = resp.json()
        assert 'detail' not in body
        assert body['code'] in ('INVALID_REQUEST', 'INVALID_RULE')
        assert set(body) == {'code', 'message', 'meeting_id', 'request_id', 'next_expected_seq'}
        _assert_security_headers(resp.headers)

    # Unhandled RuntimeError on SOP and QA returns sanitized JSON 500 envelope + security headers
    def _boom_status(_task_id):
        raise RuntimeError('internal sop secret details')

    app.state.service.status = _boom_status
    with TestClient(app, raise_server_exceptions=False) as client:
        sop_500 = client.get('/api/v1/sop/tasks/t1', headers={'Authorization': 'Bearer sop-tok'})
        assert sop_500.status_code == 500
        assert sop_500.json()['code'] == 'SERVICE_UNAVAILABLE'
        assert set(sop_500.json()) == {'code', 'message', 'meeting_id', 'request_id', 'next_expected_seq'}
        assert 'internal sop secret details' not in sop_500.text
        _assert_security_headers(sop_500.headers)

        resp500 = client.post(
            '/api/v1/qa/suggestions',
            headers={'Authorization': 'Bearer qa-tok'},
            json={'query': 'test'},
        )
        assert resp500.status_code == 500
        assert resp500.json()['code'] == 'SERVICE_UNAVAILABLE'
        assert 'internal db secret details' not in resp500.text
        _assert_security_headers(resp500.headers)


def test_qa_sse_subscriber_caps_and_sync_batch_item_limit(tmp_path):
    # 1. Direct TurnStreamHub cap checks: default 8 per turn, 256 total
    async def _exercise_hub():
        hub = TurnStreamHub(_StubTurns(), poll_seconds=5.0)
        try:
            # Per-turn cap = 8
            slots = [hub.register(('sess-1', 'req-1')) for _ in range(8)]
            with pytest.raises(TurnError) as exc_per:
                hub.register(('sess-1', 'req-1'))
            assert exc_per.value.status == 429
            assert exc_per.value.code == 'RATE_LIMITED'
            for s in slots:
                hub.unregister(s)

            # Total cap = 256 across turns
            all_slots = [hub.register((f'sess-{i}', f'req-{i}')) for i in range(256)]
            with pytest.raises(TurnError) as exc_tot:
                hub.register(('sess-overflow', 'req-overflow'))
            assert exc_tot.value.status == 429
            assert exc_tot.value.code == 'RATE_LIMITED'
            for s in all_slots:
                hub.unregister(s)
        finally:
            hub.close()

    asyncio.run(_exercise_hub())

    # 2. HTTP /ask returns 429 when TurnStreamHub per-turn cap is saturated, and /sync/* rejects >500 items
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite:///{(tmp_path / "qa_caps.db").as_posix()}',
        qa_enabled=True,
        qa_service_token=SecretStr('qa-tok'),
        qa_provider_token=SecretStr('prov-tok'),
        qa_file_origin='https://files.example',
    )
    qa_app = create_qa_app(settings, _StubTurns(), None)
    hub = qa_app.state.turn_stream_hub
    # Saturate per-turn bucket for ('s1', 'r1')
    hub._subscribers[('s1', 'r1')] = {object() for _ in range(8)}  # type: ignore[misc]
    with TestClient(qa_app, headers={'Authorization': 'Bearer qa-tok'}) as client:
        r429 = client.post('/ask', json={'session_id': 's1', 'request_id': 'r1', 'question': '你好'})
        assert r429.status_code == 429
        assert r429.json()['code'] == 'RATE_LIMITED'
        _assert_security_headers(r429.headers)

        too_many_faqs = [{'faq_id': f'f{i}', 'version': 'v1', 'operation': 'enable'} for i in range(501)]
        r_faq = client.post('/sync/faqs', json={'items': too_many_faqs})
        assert r_faq.status_code == 422
        assert r_faq.json()['code'] == 'INVALID_REQUEST'

        too_many_docs = [{'document_id': f'd{i}', 'version': 'v1', 'operation': 'enable'} for i in range(501)]
        r_doc = client.post('/sync/documents', json={'items': too_many_docs})
        assert r_doc.status_code == 422
        assert r_doc.json()['code'] == 'INVALID_REQUEST'
    hub._subscribers.clear()


def test_embedding_and_rerank_streamed_response_size_caps(monkeypatch):
    assert qa_embedding._MAX_RESPONSE_BYTES == 16 * 1024 * 1024
    assert qa_rerank._MAX_RESPONSE_BYTES == 4 * 1024 * 1024

    # Use smaller patched limit to verify streaming abort without allocating 20 MB in CI
    monkeypatch.setattr(qa_embedding, '_MAX_RESPONSE_BYTES', 1024)
    monkeypatch.setattr(qa_rerank, '_MAX_RESPONSE_BYTES', 1024)

    class _OversizedStream(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(10):
                yield b'x' * 512

    def _huge_handler(_req):
        return httpx.Response(200, stream=_OversizedStream())

    emb = qa_embedding.EmbeddingClient(
        'https://embed.example/v1',
        'bge-m3',
        'k1',
        max_retries=0,
        transport=httpx.MockTransport(_huge_handler),
    )
    try:
        with pytest.raises(qa_embedding.EmbeddingError, match='size limit'):
            emb.embed(['hello'])
    finally:
        emb.close()

    rr = qa_rerank.Reranker(
        'https://rerank.example/v1',
        'bge-rerank',
        'k1',
        timeout=5.0,
        max_retries=0,
        transport=httpx.MockTransport(_huge_handler),
    )
    try:
        with pytest.raises(qa_rerank.RerankError):
            rr('hello', ['doc1'])
    finally:
        rr.close()


@pytest.mark.parametrize('outbound_field', ['sop_result_token', 'qa_provider_token', 'qa_file_token'])
def test_cross_token_reuse_fails_closed_503_on_v07_and_risk(tmp_path, outbound_field):
    shared = 'colliding-secret-token'
    sop_settings = Settings(
        _env_file=None,
        database_url=f'sqlite:///{(tmp_path / f"tok_{outbound_field}.db").as_posix()}',
        service_token=SecretStr(shared),
        **{outbound_field: SecretStr(shared)},
    )
    with TestClient(create_app(sop_settings)) as client:
        r = client.get('/api/v1/sop/tasks/t1', headers={'Authorization': f'Bearer {shared}'})
        assert r.status_code == 503
        assert r.json()['code'] == 'SERVICE_UNAVAILABLE'

    # Risk with explicit risk_service_token colliding with outbound token -> 503
    risk_explicit = Settings(
        _env_file=None,
        database_url='sqlite:///:memory:',
        service_token=SecretStr('sop-only'),
        risk_service_token=SecretStr(shared),
        risk_interpretation_enabled=True,
        risk_interpretation_record_history=False,
        **{outbound_field: SecretStr(shared)},
    )
    with TestClient(create_risk_app(risk_explicit)) as client:
        r = client.post('/interpret', json={}, headers={'Authorization': f'Bearer {shared}'})
        assert r.status_code == 503
        assert r.json()['code'] == 'SERVICE_UNAVAILABLE'

    # Risk with unset risk_service_token falling back to non-colliding service_token -> works (reaches 422)!
    risk_fallback = Settings(
        _env_file=None,
        database_url='sqlite:///:memory:',
        service_token=SecretStr('sop-clean'),
        risk_interpretation_enabled=True,
        risk_interpretation_record_history=False,
        **{outbound_field: SecretStr('distinct-outbound')},
    )
    with TestClient(create_risk_app(risk_fallback)) as client:
        r = client.post('/interpret', json={}, headers={'Authorization': 'Bearer sop-clean'})
        assert r.status_code == 422
        _assert_security_headers(r.headers)


def test_config_yaml_forbids_auth_disabled_true_and_tolerates_false(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv('AUTH_DISABLED', raising=False)

    bad_cfg = tmp_path / 'bad.yaml'
    bad_cfg.write_text(yaml.safe_dump({'project': {'auth_disabled': True}}), encoding='utf-8')
    with pytest.raises(ValueError, match='project.auth_disabled'):
        Settings(_env_file=None, config_file=bad_cfg)

    bad_str_cfg = tmp_path / 'bad_str.yaml'
    bad_str_cfg.write_text(yaml.safe_dump({'project': {'auth_disabled': 'true'}}), encoding='utf-8')
    with pytest.raises(ValueError, match='project.auth_disabled'):
        Settings(_env_file=None, config_file=bad_str_cfg)

    ok_cfg = tmp_path / 'ok.yaml'
    ok_cfg.write_text(yaml.safe_dump({'project': {'auth_disabled': False}}), encoding='utf-8')
    with caplog.at_level(logging.WARNING, logger='preflight.config'):
        s = Settings(_env_file=None, config_file=ok_cfg)
    assert s.auth_disabled is False
    assert any('deprecated' in rec.getMessage() for rec in caplog.records)

    # Env var AUTH_DISABLED=true still overrides when YAML has deprecated false
    monkeypatch.setenv('AUTH_DISABLED', 'true')
    s_env = Settings(_env_file=None, config_file=ok_cfg)
    assert s_env.auth_disabled is True


def test_ddl_identifier_validation_in_ensure_index_and_drop_stale_mysql_index():
    eng = create_engine('sqlite:///:memory:')
    try:
        with eng.connect() as conn:
            for bad_cols in ('', 'id; DROP TABLE x', 'id, bad-col', 'id) --'):
                with pytest.raises(ValueError, match='columns_sql'):
                    db_compat.ensure_index(conn, 'valid_tbl', 'idx_ok', bad_cols)
            with pytest.raises(ValueError, match='columns_sql'):
                db_compat.ensure_index(conn, 'valid_tbl', 'idx_ok', 'id', mysql_columns_sql='id; DROP TABLE x')
            for bad_where in ("status = 'ok'; DROP TABLE x", "1=1 OR 1=1", "status IN ('a') --"):
                with pytest.raises(ValueError, match='where_sql'):
                    db_compat.ensure_index(conn, 'valid_tbl', 'idx_ok', 'id', where_sql=bad_where)
    finally:
        eng.dispose()

    mysql_conn = SimpleNamespace(dialect=mysql_dialect.dialect(), execute=MagicMock())
    with pytest.raises(ValueError, match='table name'):
        _drop_stale_mysql_index(mysql_conn, 'tbl; DROP TABLE x', 'idx_ok', ('col1',))
    with pytest.raises(ValueError, match='index name'):
        _drop_stale_mysql_index(mysql_conn, 'valid_tbl', 'idx; DROP TABLE x', ('col1',))
    with pytest.raises(ValueError, match='column name'):
        _drop_stale_mysql_index(mysql_conn, 'valid_tbl', 'idx_ok', ('col1; DROP',))
