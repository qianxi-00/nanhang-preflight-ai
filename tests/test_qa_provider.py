from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest

from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_provider import ProviderError, QaProvider, TemporaryError, file_url, http_origin, http_origins


def settings(**overrides):
    defaults = {
        'qa_provider_base_url': 'https://business.example',
        'qa_file_origin': 'https://files.example',
        'qa_provider_token': 'provider-only',
    }
    return Settings(_env_file=None, **(defaults | overrides))


def test_business_snapshot_and_callback_use_provider_credential_only():
    observed = []

    def handler(request):
        observed.append(request)
        if request.url.path.endswith('/snapshot'):
            if request.headers.get('if-none-match'):
                return httpx.Response(304, headers={'ETag': '"one"'})
            return httpx.Response(200, headers={'ETag': '"one"'}, json={'faqs': []})
        return httpx.Response(204)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = QaProvider(settings(), client=client)
        assert provider.faq(None) == ('"one"', {'faqs': []})
        assert provider.faq('"one"') is None
        provider.document_status({'document_id': 'doc', 'version': 'v1', 'status': 'completed'})
    assert [(r.method, r.url.path, r.headers['authorization']) for r in observed] == [
        ('GET', '/api/v1/qa-provider/snapshot', 'Bearer provider-only'),
        ('GET', '/api/v1/qa-provider/snapshot', 'Bearer provider-only'),
        ('POST', '/api/v1/qa-provider/document-status', 'Bearer provider-only'),
    ]


def test_digest_free_download_uses_file_credential_and_requires_nonempty_200():
    observed = []

    def handler(request):
        observed.append((request.method, request.url.host, request.url.path, request.headers['authorization']))
        if request.url.path == '/empty':
            return httpx.Response(200, content=b'')
        if request.url.path == '/partial':
            return httpx.Response(206, content=b'doc')
        if request.url.path == '/fixed-v1':
            return httpx.Response(200, content=b'doc')
        return httpx.Response(204)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = QaProvider(settings(qa_file_token='file-only', qa_file_max_bytes=3), client=client)
        assert provider.file(url='https://files.example/fixed-v1') == b'doc'
        for path in ('/empty', '/partial'):
            with pytest.raises(ProviderError):
                provider.file('https://files.example' + path)
        provider.document_status({'document_id': 'doc', 'version': 'v1', 'status': 'completed'})
    assert observed == [
        ('GET', 'files.example', '/fixed-v1', 'Bearer file-only'),
        ('GET', 'files.example', '/empty', 'Bearer file-only'),
        ('GET', 'files.example', '/partial', 'Bearer file-only'),
        ('POST', 'business.example', '/api/v1/qa-provider/document-status', 'Bearer provider-only'),
    ]


def test_file_origin_hash_redirect_and_download_bounds():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == '/redirect':
            return httpx.Response(302, headers={'Location': 'https://elsewhere.example/file'})
        data = b'doc' if request.url.path == '/ok' else b'document over bound'
        return httpx.Response(200, content=data)

    known = 'https://files.example'
    good = sha256(b'doc').hexdigest()
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        provider = QaProvider(settings(qa_file_max_bytes=8), client=client)
        assert provider.file(known + '/ok', good) == b'doc'
        with pytest.raises(ProviderError):
            provider.file(known + '/ok', '0' * 64)
        for url in [known + '/large', known + '/redirect', 'https://other.example/ok',
                    'http://files.example/ok', 'https://u@files.example/ok', 'https://files.example:8443/ok']:
            with pytest.raises(ProviderError):
                provider.file(url)
    assert len(requests) == 4
    assert all('authorization' not in request.headers for request in requests)


def test_http_provider_uses_loopback_and_does_not_follow_redirects():
    requests = []

    class Business(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.command, self.path, self.headers.get('Authorization')))
            if self.path == '/moved':
                self.send_response(302)
                self.send_header('Location', '/v1?sig=sample')
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'doc')

        def do_POST(self):
            requests.append((self.command, self.path, self.headers.get('Authorization')))
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Business) as server:
        origin = f'http://127.0.0.1:{server.server_port}'
        provider = QaProvider(Settings(_env_file=None, qa_file_origin=origin, qa_provider_base_url=origin,
                                       qa_file_token='file-only', qa_provider_token='provider-only'))
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()
        try:
            assert provider.file(origin + '/v1?sig=sample') == b'doc'
            with pytest.raises(ProviderError):
                provider.file(origin + '/moved')
            with pytest.raises(ProviderError):
                provider.file(origin.replace('http:', 'https:') + '/v1')
            provider.document_status({'document_id': 'doc', 'version': 'v1', 'status': 'completed'})
        finally:
            provider.close()
            server.shutdown()
            thread.join()
    assert requests == [
        ('GET', '/v1?sig=sample', 'Bearer file-only'),
        ('GET', '/moved', 'Bearer file-only'),
        ('POST', '/api/v1/qa-provider/document-status', 'Bearer provider-only'),
    ]


def test_snapshot_rejects_weak_or_changed_etag_and_callback_requires_204():
    def handler(request):
        if request.method == 'POST':
            return httpx.Response(200)
        if request.headers.get('if-none-match'):
            return httpx.Response(304, headers={'ETag': '"different"'})
        return httpx.Response(200, headers={'ETag': 'W/"one"'}, json={'faqs': []})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = QaProvider(settings(), client=client)
        with pytest.raises(ProviderError):
            provider.faq(None)
        with pytest.raises(ProviderError):
            provider.faq('"one"')
        with pytest.raises(ProviderError):
            provider.document_status({'document_id': 'doc', 'version': 'v1', 'status': 'completed'})


@pytest.mark.parametrize('outcome, temporary', [
    (httpx.Response(503), True), (httpx.Response(429), True), (httpx.Response(404), False),
    (httpx.Response(403), False), (httpx.ConnectError('refused'), True), (httpx.ReadTimeout('slow'), True),
])
def test_file_failures_after_which_a_retry_may_succeed_are_temporary(outcome, temporary):
    def handler(request):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ProviderError) as failure:
            QaProvider(settings(), client=client).file('https://files.example/v1.pdf')
    assert isinstance(failure.value, TemporaryError) is temporary


def test_file_download_uses_qa_file_timeout_seconds_separately_from_provider_timeout():
    seen = []

    def handler(request):
        seen.append((request.url.path, request.extensions.get('timeout')))
        if request.url.path.endswith('/snapshot'):
            return httpx.Response(200, headers={'ETag': '"v1"'}, json={'faqs': []})
        return httpx.Response(200, content=b'pdf-bytes')

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = QaProvider(
            settings(qa_provider_timeout_seconds=12.0, qa_file_timeout_seconds=245.0),
            client=client,
        )
        assert provider.faq(None) == ('"v1"', {'faqs': []})
        assert provider.file('https://files.example/manual.pdf') == b'pdf-bytes'

    assert seen[0][0] == '/api/v1/qa-provider/snapshot'
    assert seen[0][1]['read'] == 12.0
    assert seen[1][0] == '/manual.pdf'
    assert seen[1][1]['read'] == 245.0


def test_file_origin_multi_origin_allowlist_and_ssrf_rejection():
    allowlist = 'http://192.168.16.102:8088,http://test-console:18118'
    parsed = http_origins(allowlist)
    assert [(u.scheme, u.host, u.port) for u in parsed] == [
        ('http', '192.168.16.102', 8088),
        ('http', 'test-console', 18118),
    ]
    # Single origin continues to work identically.
    assert file_url('http://192.168.16.102:8088/doc.pdf', 'http://192.168.16.102:8088').host == '192.168.16.102'

    # Whitespace around commas is tolerated; both listed origins are accepted.
    spaced = 'http://192.168.16.102:8088, http://test-console:18118'
    observed = []

    def handler(request):
        observed.append((request.url.scheme, request.url.host, request.url.port, request.url.path))
        return httpx.Response(200, content=b'ok-bytes')

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = QaProvider(settings(qa_file_origin=spaced), client=client)
        assert provider.file('http://192.168.16.102:8088/files/a.pdf') == b'ok-bytes'
        assert provider.file('http://test-console:18118/files/b.docx') == b'ok-bytes'
        for forbidden_url in (
            'http://192.168.16.102:8089/files/a.pdf',
            'https://192.168.16.102:8088/files/a.pdf',
            'http://test-console:18119/files/b.docx',
            'https://test-console:18118/files/b.docx',
            'http://169.254.169.254/latest/meta-data/',
            'http://evil.example/files/a.pdf',
            'http://user@test-console:18118/files/b.docx',
        ):
            with pytest.raises(ProviderError):
                provider.file(forbidden_url)

    assert observed == [
        ('http', '192.168.16.102', 8088, '/files/a.pdf'),
        ('http', 'test-console', 18118, '/files/b.docx'),
    ]


@pytest.mark.parametrize('bad_origin', [
    '',
    '   ',
    ',',
    'http://192.168.16.102:8088,',
    ',http://test-console:18118',
    'http://192.168.16.102:8088,,http://test-console:18118',
    'http://192.168.16.102:8088, ,http://test-console:18118',
    '*',
    'http://*',
    'http://*.example.com',
    'http://192.168.16.102:8088,http://*.example.com',
    'http://192.168.16.102:8088/prefix,http://test-console:18118',
    'http://user@192.168.16.102:8088,http://test-console:18118',
    'http://192.168.16.102:8088?a=1,http://test-console:18118',
    'http://192.168.16.102:8088#frag,http://test-console:18118',
    'ftp://192.168.16.102:8088,http://test-console:18118',
])
def test_http_origins_rejects_invalid_and_wildcard_entries(bad_origin):
    with pytest.raises(ProviderError):
        http_origins(bad_origin)
    with pytest.raises(ProviderError):
        file_url('http://192.168.16.102:8088/a.pdf', bad_origin)


def test_http_origin_rejects_comma_and_wildcard():
    for bad in ('http://*', 'http://*.example.com', 'http://a.example,http://b.example'):
        with pytest.raises(ProviderError):
            http_origin(bad)
