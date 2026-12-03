import json
import re
import ssl
from hashlib import sha256
from time import monotonic

import httpx


_STRONG_ETAG = re.compile(r'"[!\x23-\x7e]+"')
_SNAPSHOT_MAX_BYTES = 8_000_000
# After these statuses the same request may succeed, as after a gateway restart or rate limiting.
_TEMPORARY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


class ProviderError(RuntimeError):
    pass


class TemporaryError(Exception):
    """Marks a failure after which the same request may succeed."""


class ProviderUnavailable(ProviderError, TemporaryError):
    pass


def http_url(value: str) -> httpx.URL:
    # Reject ambiguous spellings before httpx normalizes the URL.
    if re.fullmatch(r'https?://[^/?#@\\\s\x00-\x1f\x7f]+(?:[/?][^#\\\s\x00-\x1f\x7f]*)?', value):
        try:
            url = httpx.URL(value)
            if url.host and (url.port is None or 0 < url.port <= 65535):
                return url
        except (httpx.InvalidURL, ValueError):
            pass
    raise ProviderError('需要有效的 HTTP 或 HTTPS 地址。')


def http_origin(value: str) -> httpx.URL:
    origin = http_url(value)
    if not re.fullmatch(r'https?://[^/?*,]+/?', value) or '*' in origin.host or ',' in origin.host:
        raise ProviderError('服务源地址只能包含协议、主机和端口。')
    return origin


def http_origins(value: str) -> tuple[httpx.URL, ...]:
    if not isinstance(value, str) or not value.strip():
        raise ProviderError('需要有效的 HTTP 或 HTTPS 地址。')
    origins = []
    for part in value.split(','):
        item = part.strip()
        if not item:
            raise ProviderError('服务源地址只能包含协议、主机和端口。')
        origins.append(http_origin(item))
    return tuple(origins)


def file_url(value: str, allowed_origin: str) -> httpx.URL:
    url = http_url(value)
    origins = http_origins(allowed_origin)
    if not any((url.scheme, url.host, url.port) == (origin.scheme, origin.host, origin.port) for origin in origins):
        raise ProviderError('原件不在配置的文件服务范围内。')
    return url


def _body(response, maximum, deadline):
    data = bytearray()
    for chunk in response.iter_bytes():
        if len(data) + len(chunk) > maximum:
            raise ProviderError('业务响应超过读取限制。')
        if monotonic() > deadline:
            raise ProviderUnavailable('业务响应超过读取限制。')
        data.extend(chunk)
    return bytes(data)


class QaProvider:
    def __init__(self, settings, *, client=None):
        self.settings = settings
        self.owns_client = client is None
        self.client = client or httpx.Client(
            trust_env=False,
            verify=ssl.create_default_context(cafile=settings.qa_provider_ca_file or None),
        )

    def close(self):
        if self.owns_client:
            self.client.close()

    def _endpoint(self, endpoint):
        base = http_origin(self.settings.qa_provider_base_url)
        token = self.settings.qa_provider_token.get_secret_value()
        if not token:
            raise ProviderError('业务端地址或凭证尚未配置。')
        return base.copy_with(path='/api/v1/qa-provider/' + endpoint), {'Authorization': 'Bearer ' + token}

    def faq(self, etag):
        """Read a legacy snapshot for migration only."""
        url, headers = self._endpoint('snapshot')
        if etag is not None:
            if not _STRONG_ETAG.fullmatch(etag):
                raise ProviderError('快照版本无效。')
            headers['If-None-Match'] = etag
        timeout = self.settings.qa_provider_timeout_seconds
        deadline = monotonic() + timeout
        try:
            with self.client.stream('GET', url, headers=headers, timeout=timeout, follow_redirects=False) as response:
                tag = response.headers.get('etag', '')
                if not _STRONG_ETAG.fullmatch(tag):
                    raise ProviderError('快照缺少有效的强 ETag。')
                if response.status_code == 304 and etag == tag:
                    return None
                if response.status_code != 200:
                    raise ProviderError('标准问答快照暂不可用。')
                return tag, json.loads(_body(response, _SNAPSHOT_MAX_BYTES, deadline))
        except (httpx.HTTPError, ValueError):
            raise ProviderError('标准问答快照暂不可用。') from None

    def document_status(self, payload):
        url, headers = self._endpoint('document-status')
        try:
            with self.client.stream('POST', url, json=payload, headers=headers, follow_redirects=False,
                                    timeout=self.settings.qa_provider_timeout_seconds) as response:
                if response.status_code == 204:
                    return
        except httpx.HTTPError:
            pass
        raise ProviderError('业务端未确认文档状态。')

    def file(self, url, digest=None):
        """Fetch a fixed version. The optional digest supports migration callers."""
        url = file_url(url, self.settings.qa_file_origin)
        token = self.settings.qa_file_token.get_secret_value()
        headers = {'Authorization': 'Bearer ' + token} if token else {}
        timeout = self.settings.qa_file_timeout_seconds
        deadline = monotonic() + timeout
        try:
            with self.client.stream('GET', url, headers=headers, timeout=timeout, follow_redirects=False) as response:
                if response.status_code != 200:
                    temporary = response.status_code in _TEMPORARY_STATUS
                    raise (ProviderUnavailable if temporary else ProviderError)('文档原件暂不可用。')
                data = _body(response, self.settings.qa_file_max_bytes, deadline)
                if not data:
                    raise ProviderError('文档原件为空。')
                if digest is not None and sha256(data).hexdigest() != digest:
                    raise ProviderError('文档原件摘要不一致。')
                return data
        except httpx.TransportError:
            raise ProviderUnavailable('文档原件暂不可用。') from None
        except httpx.HTTPError:
            raise ProviderError('文档原件暂不可用。') from None
