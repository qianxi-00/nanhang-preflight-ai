from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import ssl
from threading import Thread

import httpx
import pytest

from evals.integration.components import local_model_tls


@pytest.mark.parametrize('base', ['http://unapproved.example/v1', 'http://user@127.0.0.1/v1',
                                 'http://127.0.0.1/v1?redirect=yes', 'http://127.0.0.1/other'])
def test_tls_relay_rejects_nonlocal_or_ambiguous_upstream_before_creating_files(base, tmp_path):
    folder = tmp_path / 'tls'
    with pytest.raises(ValueError):
        with local_model_tls(base, folder):
            pytest.fail('Unsafe upstream was accepted')
    assert not folder.exists()


def test_tls_relay_preserves_the_exact_upstream_body_and_does_not_retry(tmp_path):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append((self.path, self.headers.get('Authorization'),
                             json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
            payload = b'{"error":{"code":"synthetic_failure"}}'
            self.send_response(429)
            self.send_header('Content-Length', str(len(payload)))
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=upstream.serve_forever, daemon=True)
    thread.start()
    try:
        base = f'http://127.0.0.1:{upstream.server_port}/v1'
        with local_model_tls(base, tmp_path / 'tls') as binding:
            verify = ssl.create_default_context(cafile=binding['ca_file'])
            with httpx.Client(verify=verify, trust_env=False, follow_redirects=False) as client:
                body = {'model': 'synthetic', 'messages': [{'role': 'user', 'content': '合成测试'}]}
                response = client.post(binding['base'] + '/chat/completions', headers={
                    'Authorization': 'Bearer synthetic-local-test',
                }, json=body)
                assert response.status_code == 429
                assert response.json() == {'error': {'code': 'synthetic_failure'}}
                assert client.post(binding['base'] + '/workflows/run', json={}).status_code == 404
        assert received == [('/v1/chat/completions', 'Bearer synthetic-local-test', body)]
    finally:
        upstream.shutdown()
        upstream.server_close()
        thread.join(timeout=5)
