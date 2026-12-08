"""Exercise the replay HTTP client with synthetic requests only."""

import json
import ssl
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from threading import Thread
from urllib.request import HTTPHandler, HTTPSHandler
from urllib.response import addinfourl

import certifi
import pytest

from evals.sop_review.v08_replay import BASE, Client


APPROVED = 'https://replay.example.test:8443'
TOKEN = 'synthetic-replay-token'


@pytest.mark.parametrize(('approved', 'url', 'ca'), [
    (None, APPROVED, certifi.where()),
    (APPROVED, 'http://127.0.0.1:8000', certifi.where()),
    (APPROVED, 'https://other.example.test:8443', certifi.where()),
    (APPROVED, 'https://replay.example.test:8444', certifi.where()),
    (APPROVED, APPROVED + '/unapproved', certifi.where()),
    (APPROVED, APPROVED + '?', certifi.where()),
    (APPROVED, 'https://account@replay.example.test:8443', certifi.where()),
    (APPROVED, APPROVED, None),
])
def test_real_replay_requires_independent_origin_approval_and_explicit_ca(monkeypatch, approved, url, ca):
    monkeypatch.delenv('SOP_REPLAY_APPROVED_URL', raising=False)
    if approved:
        monkeypatch.setenv('SOP_REPLAY_APPROVED_URL', approved)
    with pytest.raises(ValueError):
        Client(url, ca, TOKEN, 1)


@pytest.fixture
def approved_transport(monkeypatch):
    monkeypatch.setenv('SOP_REPLAY_APPROVED_URL', APPROVED)
    monkeypatch.setenv('https_proxy', 'http://proxy.example.test:8000')
    monkeypatch.setenv('http_proxy', 'http://proxy.example.test:8000')
    monkeypatch.setenv('no_proxy', '')
    requests = []

    def intercept(handler, request):
        if isinstance(handler, HTTPSHandler):
            assert handler._context.verify_mode == ssl.CERT_REQUIRED
            assert handler._context.check_hostname
            assert handler._context.cert_store_stats()['x509_ca'] > 0
        requests.append(request)
        headers = Message()
        status = 200
        if len(requests) == 1 and request.selector.startswith(BASE + '/tasks/redirect-'):
            status = 302
            headers['Location'] = (
                '/healthz' if request.selector.endswith('-same') else 'http://127.0.0.1:1/healthz'
            )
        response = addinfourl(BytesIO(b'{"status":"ok"}'), headers, request.full_url, status)
        response.msg = 'synthetic response'
        return response

    monkeypatch.setattr(HTTPSHandler, 'https_open', intercept)
    monkeypatch.setattr(HTTPHandler, 'http_open', intercept)
    return requests


def test_only_fixed_replay_api_paths_can_carry_credentials_or_body(approved_transport):
    client = Client(APPROVED + '/', certifi.where(), TOKEN, 1)
    for path in ('/elsewhere', '//other.example.test', BASE + '/tasks/../transcripts', BASE + '/transcripts?extra=1'):
        with pytest.raises(ValueError):
            client.request('POST', path, 200, {'text': '合成句子'})
    assert not approved_transport
    assert client.request('POST', BASE + '/transcripts', 200, {'text': '合成句子'}) == {'status': 'ok'}
    request, = approved_transport
    assert request.host == 'replay.example.test:8443'
    assert request.selector == BASE + '/transcripts'
    assert request.get_header('Authorization') == f'Bearer {TOKEN}'
    assert json.loads(request.data) == {'text': '合成句子'}


@pytest.mark.parametrize('destination', ['same', 'downgrade'])
def test_redirect_is_never_followed_even_for_authorized_get(approved_transport, destination):
    client = Client(APPROVED, certifi.where(), TOKEN, 1)
    with pytest.raises(RuntimeError, match='302'):
        client.request('GET', BASE + '/tasks/redirect-' + destination, 200)
    assert len(approved_transport) == 1


def test_explicit_synthetic_mode_allows_only_loopback_http():
    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

    with ThreadingHTTPServer(('127.0.0.1', 0), Health) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = Client(f'http://127.0.0.1:{server.server_port}', None, TOKEN, 1, local_synthetic=True)
            assert client.request('GET', '/healthz', 200) == {'status': 'ok'}
        finally:
            server.shutdown()
            thread.join()
    with pytest.raises(ValueError):
        Client('http://remote.example.test:8000', None, TOKEN, 1, local_synthetic=True)
