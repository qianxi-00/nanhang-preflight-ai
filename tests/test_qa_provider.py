from hashlib import sha256

import httpx
import pytest

from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_provider import ProviderError, QaProvider


def settings(**overrides):
    return Settings(_env_file=None, qa_provider_base_url='https://business.example',
                    qa_file_origin='https://files.example', qa_provider_token='provider-only', **overrides)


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
