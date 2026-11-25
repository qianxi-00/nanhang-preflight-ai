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
        for url, digest in [(known + '/ok', '0' * 64), (known + '/large', good), (known + '/redirect', good),
                            ('https://other.example/ok', good), ('http://files.example/ok', good),
                            ('https://u@files.example/ok', good), ('https://files.example:8443/ok', good)]:
            with pytest.raises(ProviderError):
                provider.file(url, digest)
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
