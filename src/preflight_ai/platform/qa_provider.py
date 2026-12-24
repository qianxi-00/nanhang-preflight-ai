import ipaddress
import json
import logging
from math import isfinite
import re
import ssl
from hashlib import sha256
from time import monotonic
from urllib.parse import unquote

import httpx

from preflight_ai.platform.retry import (
    RetryPolicy,
    is_retryable_http_status,
    parse_retry_after,
    run_with_retry,
)


log = logging.getLogger(__name__)
_FILE_FETCH_MAX_RETRIES = 2


_STRONG_ETAG = re.compile(r'"[!\x23-\x7e]+"')
_SNAPSHOT_MAX_BYTES = 8_000_000
# After these statuses the same request may succeed, as after a gateway restart or rate limiting.
_TEMPORARY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
_BLOCKED_METADATA_HOSTS = frozenset({
    'metadata.google.internal',
    'metadata.goog',
    'instance-data',
    '169.254.169.254',
    '100.100.100.200',
})
_BLOCKED_IP_NETWORKS = (
    ipaddress.ip_network('169.254.0.0/16'),
    ipaddress.ip_network('100.100.100.200/32'),
    ipaddress.ip_network('0.0.0.0/8'),
    ipaddress.ip_network('fe80::/10'),
    ipaddress.ip_network('fd00:ec2::254/128'),
    ipaddress.ip_network('::/128'),
)
_NUMERIC_IPV4_LABEL_RE = re.compile(r'^(?:\d+|0x[0-9a-f]+)$')
_MAX_PATH_UNQUOTE_ROUNDS = 5


class ProviderError(RuntimeError):
    pass


class TemporaryError(Exception):
    """Marks a failure after which the same request may succeed."""


class ProviderUnavailable(ProviderError, TemporaryError):
    pass


def _is_non_canonical_numeric_ipv4(normalized: str) -> bool:
    """Detect decimal-integer, hex (0x), octal (leading zero), or shorthand (<4 segments) IPv4 forms."""
    labels = normalized.split('.')
    if not (1 <= len(labels) <= 4):
        return False
    if not all(_NUMERIC_IPV4_LABEL_RE.fullmatch(part) for part in labels):
        return False
    if len(labels) != 4:
        return True
    for part in labels:
        if not (part.isascii() and part.isdigit()):
            return True
        if len(part) > 1 and part.startswith('0'):
            return True
        if int(part) > 255:
            return True
    return False


def _is_forbidden_host(host: str) -> bool:
    normalized = host.strip()
    if normalized.startswith('[') and normalized.endswith(']'):
        normalized = normalized[1:-1].strip()
    normalized = normalized.rstrip('.').lower()
    if not normalized or '%' in normalized or normalized in _BLOCKED_METADATA_HOSTS:
        return True
    if _is_non_canonical_numeric_ipv4(normalized):
        return True
    try:
        ip = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    # Block cloud metadata / link-local / unspecified / multicast literals; allow canonical loopback & LAN allowlists.
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        return True
    return any(ip in net for net in _BLOCKED_IP_NETWORKS if ip.version == net.version)


def _has_unsafe_path(raw_url: str) -> bool:
    if not raw_url:
        return False
    # Inspect the raw path before httpx.URL normalizes away dot-segments like /../../etc/passwd.
    after_scheme = raw_url.split('://', 1)[-1]
    slash_idx = after_scheme.find('/')
    if slash_idx < 0:
        return False
    path_only = after_scheme[slash_idx:].split('?', 1)[0]
    decoded = path_only
    for _ in range(_MAX_PATH_UNQUOTE_ROUNDS):
        if '\x00' in decoded or '\\' in decoded or any(segment == '..' for segment in decoded.split('/')):
            return True
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    return '\x00' in decoded or '\\' in decoded or any(segment == '..' for segment in decoded.split('/'))


def http_url(value: str) -> httpx.URL:
    # Reject ambiguous spellings before httpx normalizes the URL.
    if re.fullmatch(r'https?://[^/?#@\\\s\x00-\x1f\x7f]+(?:[/?][^#\\\s\x00-\x1f\x7f]*)?', value):
        if _has_unsafe_path(value):
            raise ProviderError('需要有效的 HTTP 或 HTTPS 地址。')
        try:
            url = httpx.URL(value)
            if (url.host and not _is_forbidden_host(url.host)
                    and (url.port is None or 0 < url.port <= 65535)):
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


def _origin_key(url: httpx.URL) -> tuple[str, str, int | None]:
    return (url.scheme, url.host, url.port)


def file_url(value: str, allowed_origin: str) -> httpx.URL:
    url = http_url(value)
    origins = http_origins(allowed_origin)
    target_key = _origin_key(url)
    if not any(target_key == _origin_key(origin) for origin in origins):
        raise ProviderError('原件不在配置的文件服务范围内。')
    return url


def _retry_after_seconds(response: httpx.Response) -> float | None:
    return parse_retry_after(response)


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
        origins = http_origins(self.settings.qa_file_origin)
        url = file_url(url, self.settings.qa_file_origin)
        token = self.settings.qa_file_token.get_secret_value()
        # Isolate the file bearer token to the primary configured origin only; never leak it to secondary origins.
        headers = {'Authorization': 'Bearer ' + token} if token and _origin_key(url) == _origin_key(origins[0]) else {}
        timeout = self.settings.qa_file_timeout_seconds
        deadline = monotonic() + timeout
        policy = RetryPolicy(
            max_retries=_FILE_FETCH_MAX_RETRIES,
            base_delay=0.5,
            max_delay=2.0,
            min_remaining_seconds=0.5,
        )
        attempt_num = 0

        def _once():
            nonlocal attempt_num
            if attempt_num == 0:
                req_timeout = timeout
            else:
                left = deadline - monotonic()
                if left <= 0:
                    raise ProviderUnavailable('文档原件暂不可用。')
                req_timeout = min(timeout, left)
            attempt_num += 1
            try:
                with self.client.stream('GET', url, headers=headers, timeout=req_timeout, follow_redirects=False) as response:
                    if _origin_key(response.url) != _origin_key(url):
                        raise ProviderError('原件不在配置的文件服务范围内。')
                    if response.status_code != 200:
                        if response.status_code in _TEMPORARY_STATUS or is_retryable_http_status(response.status_code):
                            exc = ProviderUnavailable('文档原件暂不可用。')
                            exc.retry_after = _retry_after_seconds(response)
                            raise exc
                        raise ProviderError('文档原件暂不可用。')
                    data = _body(response, self.settings.qa_file_max_bytes, deadline)
                    if not data:
                        raise ProviderError('文档原件为空。')
                    if digest is not None and sha256(data).hexdigest() != digest:
                        raise ProviderError('文档原件摘要不一致。')
                    return data
            except ProviderError:
                raise
            except (httpx.TransportError, httpx.TimeoutException):
                raise ProviderUnavailable('文档原件暂不可用。') from None
            except httpx.HTTPError:
                raise ProviderError('文档原件暂不可用。') from None

        def _on_retry(attempt: int, delay: float, exc: Exception) -> None:
            log.warning(
                'qa_file_fetch_retry attempt=%d delay=%.2f host=%s error=%s',
                attempt, delay, url.host, type(exc).__name__,
            )

        return run_with_retry(
            _once,
            policy=policy,
            is_retryable=lambda exc: isinstance(exc, ProviderUnavailable),
            remaining_fn=lambda: max(0.0, deadline - monotonic()),
            on_retry=_on_retry,
        )
