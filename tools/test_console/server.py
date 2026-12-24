"""FastAPI BFF for the unified Preflight AI Test Console (Meeting Flow + QA)."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
from threading import Lock
from time import monotonic, time as wall_time
from typing import Any, Callable, Literal
from urllib.parse import quote, urlsplit
from uuid import uuid4

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
import httpx
from sqlalchemy.exc import SQLAlchemyError
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
import yaml

from .asr_client import (
    ALLOWED_AUDIO_EXTENSIONS,
    AsrClientError,
    cancel_asr_task,
    create_asr_upload_task,
    get_asr_task_status,
    normalize_asr_base_url,
    probe_asr_health,
)
from .db_reader import DEFAULT_CHUNK_MAX_CHARS, DatabaseReader
from .history_store import (
    HistoryStore,
    QaHistoryStore,
    RiskHistoryStore,
    SnapshotTooLargeError,
    parse_iso_timestamp,
    summarize_qa_snapshot,
    summarize_risk_snapshot,
    summarize_snapshot,
)
from .parsers import parse_transcript
from .presets import get_qa_presets, get_risk_presets, load_sop_presets
from .storage import (
    DEFAULT_MAX_UPLOAD_BYTES,
    UploadError,
    UploadStorage,
    extract_extension,
    parse_multipart_request,
    sanitize_display_filename,
)

log = logging.getLogger('test_console.server')

_WEB_DIR = Path(__file__).resolve().with_name('web')
_REPO_ROOT = Path(__file__).resolve().parents[2]
_COOKIE_NAME = 'console_session'
_IDENTIFIER_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$')
_SAFE_PATH_ID_RE = re.compile(r'^[A-Za-z0-9._:@-]{1,256}$')
_VERSION_RE = re.compile(r'^v[1-9][0-9]{0,8}$')
_ASSET_MIME: dict[str, str] = {
    '.html': 'text/html; charset=utf-8',
    '.css': 'text/css; charset=utf-8',
    '.mjs': 'text/javascript; charset=utf-8',
    '.js': 'text/javascript; charset=utf-8',
    '.json': 'application/json; charset=utf-8',
    '.svg': 'image/svg+xml',
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.ico': 'image/x-icon',
    '.woff2': 'font/woff2',
}
_SAFE_CALLBACK_HEADERS = frozenset(
    {
        'content-type',
        'content-length',
        'user-agent',
        'x-request-id',
        'x-event-id',
        'x-delivery-id',
        'x-signature-timestamp',
        'x-sop-event',
        'x-qa-event',
    }
)
_AUTH_EXEMPT_PREFIXES = ('/api/auth/',)
_AUTH_EXEMPT_PATHS = frozenset({'/api/config', '/api/callbacks/sop', '/api/callbacks/qa'})
_CSRF_EXEMPT_PATHS = frozenset({'/api/callbacks/sop', '/api/callbacks/qa'})
_MUTATING_METHODS = frozenset({'POST', 'PUT', 'PATCH', 'DELETE'})
_BLOCKED_METADATA_HOSTS = frozenset({
    '169.254.169.254',
    '100.100.100.200',
    'fd00:ec2::254',
    'metadata.google.internal',
    'metadata.goog',
    'metadata',
})
_BLOCKED_IP_NETWORKS = (
    ipaddress.ip_network('0.0.0.0/8'),
    ipaddress.ip_network('127.0.0.0/8'),
    ipaddress.ip_network('169.254.0.0/16'),
    ipaddress.ip_network('100.100.100.200/32'),
    ipaddress.ip_network('224.0.0.0/4'),
    ipaddress.ip_network('::/128'),
    ipaddress.ip_network('::1/128'),
    ipaddress.ip_network('fe80::/10'),
    ipaddress.ip_network('fd00:ec2::254/128'),
    ipaddress.ip_network('ff00::/8'),
)
_SESSION_TTL_SECONDS = 12 * 3600.0
_SESSION_MAX_ENTRIES = 1000
_LOGIN_RATE_WINDOW_SECONDS = 60.0
_LOGIN_MAX_FAILURES = 10
_LOGIN_MAX_BUCKETS = 4096
_MAX_JSON_BODY_BYTES = 10 * 1024 * 1024
_MAX_CALLBACK_BODY_BYTES = 64 * 1024
_MAX_CALLBACK_STORE_BYTES = 8 * 1024 * 1024
_CALLBACK_MAX_SKEW_SECONDS = 300.0
_DEFAULT_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
    "base-uri 'none'; frame-ancestors 'none'"
)
_ASSET_CACHE_CONTROL = 'public, max-age=60, must-revalidate'
_STATIC_SOP_CACHE_LOCK = Lock()
_STATIC_SOP_CACHE: dict[str, tuple[tuple[int, int], bytes]] = {}


def _resolve_chunk_max_chars_from_env() -> int:
    raw_env = os.environ.get('QA_CHUNK_MAX_CHARS', '').strip()
    if raw_env:
        try:
            val = int(raw_env)
            if val > 0:
                return val
        except ValueError:
            pass
    cfg_path_raw = os.environ.get('CONFIG_FILE', '').strip()
    candidates = [Path(cfg_path_raw)] if cfg_path_raw else [Path('config.yaml')]
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            parsed = yaml.safe_load(candidate.read_text(encoding='utf-8'))
            qa_sec = parsed.get('qa') if isinstance(parsed, dict) else None
            raw_val = qa_sec.get('chunk_max_chars') if isinstance(qa_sec, dict) else None
            if isinstance(raw_val, int) and not isinstance(raw_val, bool) and raw_val > 0:
                return raw_val
        except (OSError, ValueError, yaml.YAMLError):
            continue
    return DEFAULT_CHUNK_MAX_CHARS


def _etag_matches(if_none_match: str, etag: str) -> bool:
    if not if_none_match:
        return False
    norm_etag = etag.strip()
    if norm_etag.startswith('W/'):
        norm_etag = norm_etag[2:].strip()
    for candidate in if_none_match.split(','):
        token = candidate.strip()
        if token == '*':
            return True
        if token.startswith('W/'):
            token = token[2:].strip()
        if token == norm_etag:
            return True
    return False


def _parse_bool(raw: str | None, *, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in ('1', 'true', 'yes', 'on'):
        return True
    if val in ('0', 'false', 'no', 'off'):
        return False
    return default


def _default_upload_dir() -> str:
    container_root = Path('/var/lib/test-console')
    if container_root.exists() and container_root.is_dir():
        return str(container_root / 'uploads')
    return str(Path('.runtime') / 'console-uploads')


def _resolve_static_sop_path(configured: str) -> Path:
    if configured.strip():
        return Path(configured.strip())
    candidates = (
        _REPO_ROOT / 'docs' / '静态SOP.json',
        Path.cwd() / 'docs' / '静态SOP.json',
        Path('/app/docs/静态SOP.json'),
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def normalize_origin(raw: str) -> str:
    """Validate and normalize an http(s) origin (scheme://host[:port])."""
    value = (raw or '').strip()
    if not value:
        raise ValueError('目标地址不能为空。')
    parts = urlsplit(value)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        raise ValueError('目标地址必须为合法的 http:// 或 https:// 地址。')
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError('目标地址不能包含认证信息、查询参数或片段。')
    if parts.path not in ('', '/'):
        raise ValueError('目标地址仅填写服务 Origin（如 https://192.168.16.69:18117），不要包含接口路径。')
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError('目标地址端口号无效。') from exc
    host = f'[{parts.hostname}]' if ':' in parts.hostname else parts.hostname
    suffix = f':{port}' if port is not None else ''
    return f'{parts.scheme}://{host}{suffix}'


class TargetNotAllowedError(ValueError):
    """Raised when a custom target origin or TLS downgrade violates security policy."""


def _safe_compare(a: str, b: str) -> bool:
    """Constant-time string comparison safe for arbitrary Unicode inputs."""
    return hmac.compare_digest(a.encode('utf-8'), b.encode('utf-8'))


def _validate_target_token(header_name: str, raw: str) -> str:
    if not raw:
        return ''
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in raw):
        raise ValueError(f'{header_name} 包含非法字符（仅允许可见 ASCII 字符，禁止空白或控制字符）。')
    return raw


def _is_loopback_client(request: Request) -> bool:
    host = (request.client.host if request.client else '').strip().lower()
    if host.startswith('::ffff:'):
        host = host[7:]
    return host in ('127.0.0.1', '::1')


def _is_numeric_ipv4_part(part: str) -> bool:
    if not part:
        return False
    if part.startswith(('0x', '0X')):
        return len(part) > 2 and all(ch in '0123456789abcdefABCDEF' for ch in part[2:])
    return part.isdigit()


def _is_non_canonical_numeric_ipv4(host: str) -> bool:
    """Detect non-canonical numeric IPv4 literals (pure int, hex, octal leading-0, <4 parts)."""
    if ':' in host:
        return False
    parts = host.split('.')
    if not (1 <= len(parts) <= 4):
        return False
    if not all(_is_numeric_ipv4_part(part) for part in parts):
        return False
    if len(parts) != 4:
        return True
    for part in parts:
        if part.startswith(('0x', '0X')):
            return True
        if len(part) > 1 and part.startswith('0'):
            return True
        if int(part) > 255:
            return True
    return False


def _is_dangerous_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip.sixtofour is not None and _is_dangerous_ip(ip.sixtofour):
            return True
        elif ip.teredo is not None and (_is_dangerous_ip(ip.teredo[0]) or _is_dangerous_ip(ip.teredo[1])):
            return True
    if ip.is_link_local or ip.is_loopback or ip.is_unspecified or ip.is_multicast:
        return True
    return any(ip in net for net in _BLOCKED_IP_NETWORKS)


def _is_dangerous_target_host(hostname: str) -> bool:
    host = hostname.strip().rstrip('.').lower()
    if host.startswith('[') and host.endswith(']'):
        host = host[1:-1]
    if not host or '%' in host:
        return True
    if host in _BLOCKED_METADATA_HOSTS or host in ('localhost', 'ip6-localhost', 'ip6-loopback'):
        return True
    if host.endswith('.localhost'):
        return True
    if _is_non_canonical_numeric_ipv4(host):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except OSError:
            return False
        for info in infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            raw_ip = str(sockaddr[0]).split('%', 1)[0]
            try:
                resolved = ipaddress.ip_address(raw_ip)
            except ValueError:
                continue
            if _is_dangerous_ip(resolved):
                return True
        return False
    return _is_dangerous_ip(ip)


def validate_target_origin(
    raw: str,
    *,
    allowed_origins: tuple[str, ...] = (),
    default_origin: str = '',
) -> str:
    """Normalize and validate an X-Target-Url / X-Target-Asr-Url origin with default-deny SSRF guardrails."""
    origin = normalize_origin(raw)
    if default_origin and origin == default_origin:
        return origin
    if not allowed_origins:
        raise TargetNotAllowedError(
            '默认禁止自定义目标地址；如需切换目标环境，请先配置 CONSOLE_ALLOWED_TARGET_ORIGINS 白名单。'
        )
    if origin not in allowed_origins:
        raise TargetNotAllowedError('目标地址不在控制台允许的目标白名单（CONSOLE_ALLOWED_TARGET_ORIGINS）内。')
    hostname = urlsplit(origin).hostname or ''
    if _is_dangerous_target_host(hostname):
        raise TargetNotAllowedError('目标地址命中安全拦截策略（禁止访问本机回环、链路本地、保留地址或云元数据地址）。')
    return origin


class _SessionStore:
    """In-memory random expirable session token store for console authentication."""

    def __init__(self, *, ttl_seconds: float = _SESSION_TTL_SECONDS, max_entries: int = _SESSION_MAX_ENTRIES):
        self._ttl = max(60.0, float(ttl_seconds))
        self._max = max(16, int(max_entries))
        self._lock = Lock()
        self._sessions: dict[str, float] = {}

    def create(self) -> str:
        now = monotonic()
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._prune_locked(now)
            if len(self._sessions) >= self._max:
                oldest = min(self._sessions.items(), key=lambda item: item[1])[0]
                del self._sessions[oldest]
            self._sessions[token] = now + self._ttl
        return token

    def is_valid(self, token: str) -> bool:
        if not token:
            return False
        now = monotonic()
        with self._lock:
            exp = self._sessions.get(token)
            if exp is None:
                return False
            if exp <= now:
                del self._sessions[token]
                return False
            return True

    def revoke(self, token: str) -> None:
        if not token:
            return
        with self._lock:
            self._sessions.pop(token, None)

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, exp in self._sessions.items() if exp <= now]
        for key in expired:
            del self._sessions[key]


class _LoginRateLimiter:
    """Sliding-window failed-login rate limiter keyed by client IP with stale bucket cleanup."""

    def __init__(
        self,
        *,
        window_seconds: float = _LOGIN_RATE_WINDOW_SECONDS,
        max_failures: int = _LOGIN_MAX_FAILURES,
        max_buckets: int = _LOGIN_MAX_BUCKETS,
    ):
        self._window = max(1.0, float(window_seconds))
        self._max = max(1, int(max_failures))
        self._max_buckets = max(1, int(max_buckets))
        self._lock = Lock()
        self._buckets: dict[str, deque[float]] = {}
        self._last_prune = monotonic()

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self._window
        stale_keys: list[str] = []
        for k, bucket in self._buckets.items():
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                stale_keys.append(k)
        for k in stale_keys:
            del self._buckets[k]
        if len(self._buckets) > self._max_buckets:
            # Drop oldest IP buckets by most recent failure timestamp to bound memory.
            ordered = sorted(self._buckets.items(), key=lambda item: item[1][-1] if item[1] else 0.0)
            for k, _ in ordered[: len(self._buckets) - self._max_buckets]:
                del self._buckets[k]
        self._last_prune = now

    def check_blocked(self, key: str) -> int:
        now = monotonic()
        cutoff = now - self._window
        with self._lock:
            if now - self._last_prune >= self._window or len(self._buckets) > self._max_buckets:
                self._prune_locked(now)
            bucket = self._buckets.get(key)
            if not bucket:
                return 0
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                self._buckets.pop(key, None)
                return 0
            if len(bucket) >= self._max:
                return max(1, int(self._window - (now - bucket[0])) + 1)
            return 0

    def record_failure(self, key: str) -> None:
        now = monotonic()
        cutoff = now - self._window
        with self._lock:
            bucket = self._buckets.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            bucket.append(now)
            if now - self._last_prune >= self._window or len(self._buckets) > self._max_buckets:
                self._prune_locked(now)

    def clear(self, key: str) -> None:
        with self._lock:
            self._buckets.pop(key, None)


def _is_same_origin_request(request: Request, *, trust_proxy_headers: bool = False) -> bool:
    origin = (request.headers.get('origin') or '').strip()
    if not origin:
        return True
    if origin.lower() == 'null':
        return False
    try:
        origin_parts = urlsplit(origin)
        origin_host = (origin_parts.hostname or '').lower()
        origin_port = origin_parts.port
        origin_scheme = origin_parts.scheme.lower()
    except ValueError:
        return False
    if origin_scheme not in ('http', 'https') or not origin_host:
        return False

    if trust_proxy_headers:
        raw_host = (request.headers.get('x-forwarded-host') or request.headers.get('host') or '').split(',')[0].strip()
        req_scheme = (
            request.headers.get('x-forwarded-proto', '').split(',')[0].strip().lower()
            or request.url.scheme.lower()
        )
    else:
        raw_host = (request.headers.get('host') or '').split(',')[0].strip()
        req_scheme = request.url.scheme.lower()
    if not raw_host or req_scheme not in ('http', 'https'):
        return False
    try:
        req_parts = urlsplit(f'{req_scheme}://{raw_host}')
        req_host = (req_parts.hostname or '').lower()
        req_port = req_parts.port
    except ValueError:
        return False
    default_ports = {'http': 80, 'https': 443}
    norm_origin_port = origin_port if origin_port is not None else default_ports.get(origin_scheme)
    norm_req_port = req_port if req_port is not None else default_ports.get(req_scheme)
    return origin_scheme == req_scheme and origin_host == req_host and norm_origin_port == norm_req_port


def _verify_callback_signature(
    secret: str,
    raw_body: bytes,
    headers: Any,
    *,
    now: float | None = None,
) -> bool:
    sig_header = (headers.get('x-signature') or '').strip()
    ts = (headers.get('x-signature-timestamp') or '').strip()
    if not sig_header or not ts:
        return False
    try:
        ts_val = float(ts)
    except ValueError:
        return False
    if not math.isfinite(ts_val):
        return False
    current_ts = wall_time() if now is None else float(now)
    if abs(current_ts - ts_val) > _CALLBACK_MAX_SKEW_SECONDS:
        return False
    provided = sig_header[7:] if sig_header.lower().startswith('sha256=') else sig_header
    signed_payload = ts.encode('utf-8') + b'.' + raw_body
    expected = hmac.new(secret.encode('utf-8'), signed_payload, hashlib.sha256).hexdigest()
    return _safe_compare(provided.lower(), expected)


async def _read_json_body(
    request: Request,
    *,
    max_bytes: int = _MAX_JSON_BODY_BYTES,
) -> tuple[Any, JSONResponse | None]:
    content_length = request.headers.get('content-length')
    if content_length is not None:
        if not re.fullmatch(r'[0-9]{1,15}', content_length.strip()):
            return None, _problem(400, 'INVALID_CONTENT_LENGTH', '无效的 Content-Length 请求头。')
        if int(content_length.strip()) > max_bytes:
            return None, _problem(413, 'PAYLOAD_TOO_LARGE', f'JSON 请求体超过上限（{max_bytes} 字节）。')
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > max_bytes:
            return None, _problem(413, 'PAYLOAD_TOO_LARGE', f'JSON 请求体超过上限（{max_bytes} 字节）。')
        raw.extend(chunk)
    try:
        return json.loads(raw.decode('utf-8')), None
    except (UnicodeDecodeError, ValueError):
        return None, _problem(400, 'INVALID_JSON', '请求体须为合法 JSON。')


@dataclass(frozen=True)
class ConsoleConfig:
    api_base_url: str = ''
    sop_token: str = ''
    qa_token: str = ''
    risk_token: str = ''
    api_ca_file: str = ''
    api_verify_tls: bool = True
    database_url: str = ''
    file_host_origin: str = ''
    file_token: str = ''
    upload_dir: str = ''
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES
    hiagent_mock_url: str = ''
    hiagent_mock_api_key: str = ''
    asr_base_url: str = ''
    asr_hotword_id: str = ''
    access_password: str = ''
    allow_anonymous: bool = False
    allow_insecure_tls: bool = False
    trust_proxy_headers: bool = False
    listen_port: int = 18118
    static_sop_path: str = ''
    web_dir: str = ''
    history_dir: Path | str | None = None
    allowed_target_origins: tuple[str, ...] = ()
    callback_secret: str = ''
    sop_presets_file: str = ''
    qa_chunk_max_chars: int = DEFAULT_CHUNK_MAX_CHARS

    def __post_init__(self) -> None:
        if self.history_dir is None or (isinstance(self.history_dir, str) and not self.history_dir.strip()):
            resolved = self.effective_upload_dir.parent / 'history'
        else:
            resolved = Path(self.history_dir)
        object.__setattr__(self, 'history_dir', resolved)
        if self.asr_base_url:
            try:
                object.__setattr__(self, 'asr_base_url', normalize_asr_base_url(self.asr_base_url))
            except ValueError:
                pass

    @property
    def effective_qa_token(self) -> str:
        return self.qa_token or self.sop_token

    @property
    def effective_risk_token(self) -> str:
        return self.risk_token or self.sop_token

    @property
    def effective_upload_dir(self) -> Path:
        return Path(self.upload_dir or _default_upload_dir())

    @property
    def effective_history_dir(self) -> Path:
        return Path(self.history_dir) if self.history_dir else (self.effective_upload_dir.parent / 'history')

    @property
    def effective_web_dir(self) -> Path:
        return Path(self.web_dir).resolve() if self.web_dir else _WEB_DIR

    @property
    def effective_static_sop_path(self) -> Path:
        return _resolve_static_sop_path(self.static_sop_path)

    @classmethod
    def from_env(cls) -> ConsoleConfig:
        max_bytes_raw = os.environ.get('CONSOLE_MAX_UPLOAD_BYTES', str(DEFAULT_MAX_UPLOAD_BYTES)).strip()
        try:
            max_upload_bytes = max(1, int(max_bytes_raw))
        except ValueError:
            max_upload_bytes = DEFAULT_MAX_UPLOAD_BYTES
        upload_dir = os.environ.get('CONSOLE_UPLOAD_DIR', '').strip()
        effective_upload = Path(upload_dir or _default_upload_dir())
        history_dir_raw = os.environ.get('CONSOLE_HISTORY_DIR', '').strip()
        history_dir = Path(history_dir_raw) if history_dir_raw else (effective_upload.parent / 'history')
        raw_allowed = os.environ.get('CONSOLE_ALLOWED_TARGET_ORIGINS', '').strip()
        allowed_origins: list[str] = []
        if raw_allowed:
            for item in raw_allowed.split(','):
                cleaned = item.strip()
                if not cleaned:
                    continue
                try:
                    norm = normalize_origin(cleaned)
                    if norm not in allowed_origins:
                        allowed_origins.append(norm)
                except ValueError:
                    log.warning('ignoring invalid CONSOLE_ALLOWED_TARGET_ORIGINS entry')
        raw_port = os.environ.get('CONSOLE_PORT', '18118').strip()
        try:
            listen_port = int(raw_port)
            if not (1 <= listen_port <= 65535):
                listen_port = 18118
        except ValueError:
            listen_port = 18118
        return cls(
            api_base_url=os.environ.get('CONSOLE_API_BASE_URL', '').strip(),
            sop_token=os.environ.get('CONSOLE_SOP_TOKEN', '').strip(),
            qa_token=os.environ.get('CONSOLE_QA_TOKEN', '').strip(),
            risk_token=os.environ.get('CONSOLE_RISK_TOKEN', '').strip(),
            api_ca_file=os.environ.get('CONSOLE_API_CA_FILE', '').strip(),
            api_verify_tls=_parse_bool(os.environ.get('CONSOLE_API_VERIFY_TLS'), default=True),
            database_url=os.environ.get('CONSOLE_DATABASE_URL', '').strip(),
            file_host_origin=os.environ.get('CONSOLE_FILE_HOST_ORIGIN', '').strip(),
            file_token=os.environ.get('CONSOLE_FILE_TOKEN', '').strip(),
            upload_dir=upload_dir,
            max_upload_bytes=max_upload_bytes,
            hiagent_mock_url=os.environ.get('CONSOLE_HIAGENT_MOCK_URL', '').strip(),
            hiagent_mock_api_key=os.environ.get('CONSOLE_HIAGENT_MOCK_API_KEY', '').strip(),
            asr_base_url=os.environ.get('CONSOLE_ASR_BASE_URL', '').strip(),
            asr_hotword_id=os.environ.get('CONSOLE_ASR_HOTWORD_ID', '').strip(),
            access_password=os.environ.get('CONSOLE_ACCESS_PASSWORD', '').strip(),
            allow_anonymous=_parse_bool(os.environ.get('CONSOLE_ALLOW_ANONYMOUS'), default=False),
            allow_insecure_tls=_parse_bool(os.environ.get('CONSOLE_ALLOW_INSECURE_TLS'), default=False),
            trust_proxy_headers=_parse_bool(os.environ.get('CONSOLE_TRUST_PROXY_HEADERS'), default=False),
            listen_port=listen_port,
            static_sop_path=os.environ.get('CONSOLE_STATIC_SOP_PATH', '').strip(),
            history_dir=history_dir,
            allowed_target_origins=tuple(allowed_origins),
            callback_secret=os.environ.get('CONSOLE_CALLBACK_SECRET', '').strip(),
            sop_presets_file=os.environ.get('CONSOLE_SOP_PRESETS_FILE', '').strip(),
            qa_chunk_max_chars=_resolve_chunk_max_chars_from_env(),
        )


@dataclass(frozen=True)
class TargetContext:
    base_url: str
    sop_token: str
    qa_token: str
    verify_tls: bool
    is_default: bool
    risk_token: str = ''


class CallbackStore:
    """Bounded in-memory recorder for SOP and QA callbacks with total serialized byte cap."""

    def __init__(self, maxlen: int = 200, *, max_total_bytes: int = _MAX_CALLBACK_STORE_BYTES):
        self._maxlen = max(1, int(maxlen))
        self._max_total_bytes = max(1024, int(max_total_bytes))
        self._lock = Lock()
        self._seq = 0
        self._total_bytes = 0
        # Each item is (seq, serialized_bytes, entry) newest-left.
        self._buckets: dict[str, deque[tuple[int, int, dict[str, Any]]]] = {
            'sop': deque(),
            'qa': deque(),
        }

    def record(self, kind: Literal['sop', 'qa'], headers: dict[str, str], payload: Any) -> dict[str, Any]:
        safe_headers = {
            k.lower(): v for k, v in headers.items() if k.lower() in _SAFE_CALLBACK_HEADERS
        }
        if 'x-signature' in {k.lower() for k in headers}:
            safe_headers['has_signature'] = 'true'
        entry = {
            'id': f'cb-{uuid4().hex[:12]}',
            'kind': kind,
            'received_at': datetime.now(timezone.utc).isoformat(),
            'headers': safe_headers,
            'payload': payload,
        }
        entry_bytes = len(json.dumps(entry, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
        with self._lock:
            self._seq += 1
            bucket = self._buckets[kind]
            while len(bucket) >= self._maxlen:
                _, popped_bytes, _ = bucket.pop()
                self._total_bytes = max(0, self._total_bytes - popped_bytes)
            bucket.appendleft((self._seq, entry_bytes, entry))
            self._total_bytes += entry_bytes
            while self._total_bytes > self._max_total_bytes:
                oldest_kind: str | None = None
                oldest_seq: int | None = None
                for bk_name, bk in self._buckets.items():
                    if not bk:
                        continue
                    tail_seq = bk[-1][0]
                    if oldest_seq is None or tail_seq < oldest_seq:
                        oldest_seq = tail_seq
                        oldest_kind = bk_name
                if oldest_kind is None:
                    break
                _, popped_bytes, _ = self._buckets[oldest_kind].pop()
                self._total_bytes = max(0, self._total_bytes - popped_bytes)
        return entry

    def list(self, kind: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if kind in self._buckets:
                return [entry for _, _, entry in self._buckets[kind]]
            merged = list(self._buckets['sop']) + list(self._buckets['qa'])
        merged.sort(key=lambda item: (item[2]['received_at'], item[0]), reverse=True)
        return [entry for _, _, entry in merged[:200]]


def _problem(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({'code': code, 'message': message}, status_code=status_code)


def _decode_response_body(response: httpx.Response) -> Any:
    if not response.content:
        return None
    ctype = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
    if 'json' in ctype:
        try:
            return response.json()
        except ValueError:
            pass
    text = response.text
    try:
        return json.loads(text)
    except ValueError:
        return text


def _build_verify_param(ca_file: str, verify_tls: bool) -> ssl.SSLContext | bool:
    if not verify_tls:
        return False
    if ca_file:
        return ssl.create_default_context(cafile=ca_file)
    return True


def _has_custom_target(request: Request) -> bool:
    return bool(request.headers.get('x-target-url', '').strip())


def create_app(
    config: ConsoleConfig | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    cfg = config or ConsoleConfig.from_env()
    storage = UploadStorage(cfg.effective_upload_dir, max_upload_bytes=cfg.max_upload_bytes)
    history_store = HistoryStore(cfg.effective_history_dir)
    qa_history_store = QaHistoryStore(cfg.effective_history_dir / 'qa')
    risk_history_store = RiskHistoryStore(cfg.effective_history_dir / 'risk')
    callbacks = CallbackStore(maxlen=200)
    db_reader: DatabaseReader | None = None
    db_init_error: str | None = None
    if cfg.database_url:
        try:
            db_reader = DatabaseReader(cfg.database_url, chunk_max_chars=cfg.qa_chunk_max_chars)
        except ValueError as exc:
            db_init_error = str(exc)

    default_api_url = ''
    if cfg.api_base_url:
        try:
            default_api_url = normalize_origin(cfg.api_base_url)
        except ValueError:
            default_api_url = cfg.api_base_url.rstrip('/')

    default_file_origin = ''
    if cfg.file_host_origin:
        try:
            default_file_origin = normalize_origin(cfg.file_host_origin)
        except ValueError:
            default_file_origin = cfg.file_host_origin.rstrip('/')

    hiagent_url = ''
    if cfg.hiagent_mock_url:
        try:
            hiagent_url = normalize_origin(cfg.hiagent_mock_url)
        except ValueError:
            hiagent_url = cfg.hiagent_mock_url.rstrip('/')

    asr_url = ''
    asr_config_error = ''
    if cfg.asr_base_url:
        try:
            asr_url = normalize_asr_base_url(cfg.asr_base_url)
        except ValueError as exc:
            asr_config_error = str(exc)
            log.warning('ignoring invalid CONSOLE_ASR_BASE_URL: %s', exc)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        client_verified = httpx.AsyncClient(
            verify=_build_verify_param(cfg.api_ca_file, True),
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(60.0, connect=5.0),
            transport=transport,
        )
        client_insecure = httpx.AsyncClient(
            verify=False,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(60.0, connect=5.0),
            transport=transport,
        )
        app.state.client_verified = client_verified
        app.state.client_insecure = client_insecure
        try:
            yield
        finally:
            await client_verified.aclose()
            await client_insecure.aclose()
            if db_reader is not None:
                db_reader.close()

    app = FastAPI(
        title='航前协作 AI 测试控制台 BFF',
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.config = cfg
    app.state.storage = storage
    app.state.history_store = history_store
    app.state.qa_history_store = qa_history_store
    app.state.risk_history_store = risk_history_store
    app.state.callbacks = callbacks
    app.state.db_reader = db_reader

    sessions = _SessionStore()
    login_limiter = _LoginRateLimiter()
    normalized_allowed_origins: list[str] = []
    for raw_orig in cfg.allowed_target_origins:
        try:
            norm = normalize_origin(raw_orig)
            if norm not in normalized_allowed_origins:
                normalized_allowed_origins.append(norm)
        except ValueError:
            pass
    allowed_origins_tuple = tuple(normalized_allowed_origins)

    def _client_ip(request: Request) -> str:
        return (request.client.host if request.client else '') or 'unknown'

    def _is_https_request(request: Request) -> bool:
        if request.url.scheme == 'https':
            return True
        if cfg.trust_proxy_headers:
            return request.headers.get('x-forwarded-proto', '').split(',')[0].strip().lower() == 'https'
        return False

    def _apply_security_headers(response: Response, path: str) -> Response:
        if path == '/' or path.startswith('/api/'):
            response.headers.setdefault('Cache-Control', 'no-store')
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        response.headers.setdefault('X-Frame-Options', 'DENY')
        response.headers.setdefault('Referrer-Policy', 'no-referrer')
        response.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
        response.headers.setdefault('Content-Security-Policy', _DEFAULT_CSP)
        return response

    def _authenticate_request(request: Request) -> tuple[bool, JSONResponse | None]:
        if not cfg.access_password:
            return True, None
        header_pass = request.headers.get('x-console-passcode', '')
        if header_pass:
            client_ip = _client_ip(request)
            retry_after = login_limiter.check_blocked(client_ip)
            if retry_after > 0:
                return False, JSONResponse(
                    {'code': 'RATE_LIMITED', 'message': '认证失败次数过多，请稍后再试。'},
                    status_code=429,
                    headers={'Retry-After': str(retry_after)},
                )
            if _safe_compare(header_pass, cfg.access_password):
                login_limiter.clear(client_ip)
                return True, None
            login_limiter.record_failure(client_ip)
            return False, None
        cookie_val = request.cookies.get(_COOKIE_NAME, '')
        return sessions.is_valid(cookie_val), None

    @app.middleware('http')
    async def auth_and_headers(request: Request, call_next):
        path = request.url.path
        if path.startswith('/api/'):
            if (
                request.method in _MUTATING_METHODS
                and path not in _CSRF_EXEMPT_PATHS
                and not _is_same_origin_request(request, trust_proxy_headers=cfg.trust_proxy_headers)
            ):
                return _apply_security_headers(_problem(403, 'CSRF_REJECTED', '跨站请求被拒绝。'), path)
            if cfg.access_password:
                exempt = path in _AUTH_EXEMPT_PATHS or path.startswith(_AUTH_EXEMPT_PREFIXES)
                if not exempt:
                    authed, rate_limit_resp = _authenticate_request(request)
                    if rate_limit_resp is not None:
                        return _apply_security_headers(rate_limit_resp, path)
                    if not authed:
                        return _apply_security_headers(
                            _problem(401, 'CONSOLE_AUTH_REQUIRED', '请先输入控制台访问密码。'),
                            path,
                        )
        response = await call_next(request)
        return _apply_security_headers(response, path)

    def _http_client(verify_tls: bool) -> httpx.AsyncClient:
        return app.state.client_verified if verify_tls else app.state.client_insecure

    def _origin_of(url: str) -> str:
        parts = urlsplit(url)
        if not parts.scheme or not parts.hostname:
            return ''
        host = f'[{parts.hostname}]' if ':' in parts.hostname else parts.hostname
        suffix = f':{parts.port}' if parts.port is not None else ''
        return f'{parts.scheme}://{host}{suffix}'

    default_asr_origin = _origin_of(asr_url) if asr_url else ''

    def _resolve_asr_url(request: Request) -> str:
        override_asr = request.headers.get('x-target-asr-url', '').strip()
        if override_asr:
            normalized = normalize_asr_base_url(override_asr)
            origin = _origin_of(normalized)
            validate_target_origin(
                origin,
                allowed_origins=allowed_origins_tuple,
                default_origin=default_asr_origin,
            )
            return normalized
        return asr_url

    def _resolve_target(request: Request) -> TargetContext:
        override_url = request.headers.get('x-target-url', '').strip()
        override_sop = _validate_target_token('X-Target-Sop-Token', request.headers.get('x-target-sop-token', ''))
        override_qa = _validate_target_token('X-Target-Qa-Token', request.headers.get('x-target-qa-token', ''))
        override_risk = _validate_target_token('X-Target-Risk-Token', request.headers.get('x-target-risk-token', ''))
        override_tls = request.headers.get('x-target-verify-tls')

        if override_tls is not None and not _parse_bool(override_tls, default=True) and not cfg.allow_insecure_tls:
            raise TargetNotAllowedError(
                '安全策略禁止通过请求头关闭 TLS 证书校验（需服务端显式设置 CONSOLE_ALLOW_INSECURE_TLS=true）。'
            )

        if override_url:
            base_url = validate_target_origin(
                override_url,
                allowed_origins=allowed_origins_tuple,
                default_origin=default_api_url,
            )
            sop_tok = override_sop
            qa_tok = override_qa or override_sop
            risk_tok = override_risk or override_sop
            if cfg.allow_insecure_tls:
                verify_tls = _parse_bool(override_tls, default=cfg.api_verify_tls)
            else:
                verify_tls = True
            return TargetContext(
                base_url=base_url,
                sop_token=sop_tok,
                qa_token=qa_tok,
                risk_token=risk_tok,
                verify_tls=verify_tls,
                is_default=False,
            )

        if not default_api_url:
            raise ValueError('未配置默认目标 API 地址（CONSOLE_API_BASE_URL），请在右上角切换自定义目标环境。')
        base_url = normalize_origin(default_api_url)
        sop_tok = override_sop or cfg.sop_token
        qa_tok = override_qa or (override_sop if override_sop else cfg.effective_qa_token)
        risk_tok = override_risk or (override_sop if override_sop else cfg.effective_risk_token)
        # Never allow X-Target-Verify-Tls header to downgrade TLS verification for the default target.
        verify_tls = cfg.api_verify_tls
        return TargetContext(
            base_url=base_url,
            sop_token=sop_tok,
            qa_token=qa_tok,
            risk_token=risk_tok,
            verify_tls=verify_tls,
            is_default=True,
        )

    async def _proxy_json(
        request: Request,
        method: str,
        upstream_path: str,
        *,
        token_kind: Literal['sop', 'qa'],
        request_body: Any = None,
        include_request_body: bool = True,
        timeout_seconds: float = 60.0,
    ) -> JSONResponse:
        try:
            target = _resolve_target(request)
        except TargetNotAllowedError as exc:
            return _problem(403, 'TARGET_NOT_ALLOWED', str(exc))
        except ValueError as exc:
            return _problem(400, 'INVALID_TARGET', str(exc))

        token = target.sop_token if token_kind == 'sop' else target.qa_token
        headers: dict[str, str] = {'Accept': 'application/json'}
        if token:
            headers['Authorization'] = f'Bearer {token}'
        if method != 'GET':
            headers['Content-Type'] = 'application/json'

        client = _http_client(target.verify_tls)
        url = target.base_url + upstream_path
        started = monotonic()
        try:
            if method == 'GET':
                resp = await client.get(url, headers=headers, timeout=httpx.Timeout(timeout_seconds, connect=5.0))
            else:
                resp = await client.request(
                    method,
                    url,
                    json=request_body,
                    headers=headers,
                    timeout=httpx.Timeout(timeout_seconds, connect=5.0),
                )
        except httpx.HTTPError as exc:
            latency_ms = round((monotonic() - started) * 1000, 1)
            payload: dict[str, Any] = {
                'status_code': 502,
                'latency_ms': latency_ms,
                'response_body': {
                    'code': 'UPSTREAM_UNREACHABLE',
                    'message': f'无法连接目标服务：{type(exc).__name__}',
                },
            }
            if include_request_body:
                payload['request_body'] = request_body
            return JSONResponse(payload, status_code=200)

        latency_ms = round((monotonic() - started) * 1000, 1)
        result: dict[str, Any] = {
            'status_code': resp.status_code,
            'latency_ms': latency_ms,
            'response_body': _decode_response_body(resp),
        }
        if include_request_body:
            result['request_body'] = request_body
        return JSONResponse(result, status_code=200)

    # ── Static UI & Health ────────────────────────────────────────────────

    @app.get('/healthz')
    async def healthz() -> dict[str, str]:
        return {'status': 'ok'}

    @app.get('/')
    async def index() -> Response:
        index_file = cfg.effective_web_dir / 'index.html'
        if not index_file.is_file():
            return _problem(404, 'UI_NOT_FOUND', '未找到前端入口文件 index.html。')
        return FileResponse(index_file, media_type='text/html; charset=utf-8', headers={'Cache-Control': 'no-store'})

    @app.get('/assets/{asset_path:path}')
    async def asset(asset_path: str, request: Request) -> Response:
        if not asset_path or '\\' in asset_path or asset_path.startswith('/'):
            return _problem(404, 'ASSET_NOT_FOUND', '资源不存在。')
        parts = Path(asset_path).parts
        if any(not part or part.startswith('.') for part in parts):
            return _problem(404, 'ASSET_NOT_FOUND', '资源不存在。')
        web_root = cfg.effective_web_dir
        candidate = (web_root / asset_path).resolve()
        try:
            candidate.relative_to(web_root)
        except ValueError:
            return _problem(404, 'ASSET_NOT_FOUND', '资源不存在。')
        mime = _ASSET_MIME.get(candidate.suffix.lower())
        if mime is None:
            return _problem(404, 'ASSET_NOT_FOUND', '资源不存在。')
        if not candidate.is_file():
            return _problem(404, 'ASSET_NOT_FOUND', '资源不存在。')
        try:
            st = await run_in_threadpool(candidate.stat)
        except OSError:
            return _problem(404, 'ASSET_NOT_FOUND', '资源不存在。')
        etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
        headers = {'ETag': etag, 'Cache-Control': _ASSET_CACHE_CONTROL}
        if _etag_matches(request.headers.get('if-none-match', ''), etag):
            return Response(status_code=304, headers=headers)
        return FileResponse(candidate, media_type=mime, headers=headers)

    # ── Config, Auth, Env Health, HiAgent Logs ───────────────────────────

    @app.get('/api/config')
    async def api_config(request: Request) -> Response:
        authed, rate_limit_resp = _authenticate_request(request)
        if rate_limit_resp is not None:
            return rate_limit_resp
        expose_internal = authed or not cfg.access_password
        return JSONResponse(
            {
                'auth_required': bool(cfg.access_password),
                'authenticated': authed,
                'qa_chunk_max_chars': cfg.qa_chunk_max_chars,
                'default_env': {
                    'api_base_url': default_api_url if expose_internal else '',
                    'has_sop_token': bool(cfg.sop_token),
                    'has_qa_token': bool(cfg.effective_qa_token),
                    'has_risk_token': bool(cfg.effective_risk_token),
                    'has_db': db_reader is not None,
                    'has_file_host': bool(default_file_origin),
                    'file_host_origin': default_file_origin if expose_internal else '',
                    'has_hiagent_mock': bool(hiagent_url),
                    'has_asr': bool(asr_url),
                    'asr_base_url': asr_url if expose_internal else '',
                    'qa_chunk_max_chars': cfg.qa_chunk_max_chars,
                },
            }
        )

    @app.post('/api/auth/login')
    async def api_auth_login(request: Request) -> JSONResponse:
        client_ip = _client_ip(request)
        retry_after = login_limiter.check_blocked(client_ip)
        if retry_after > 0:
            return JSONResponse(
                {'code': 'RATE_LIMITED', 'message': '登录失败次数过多，请稍后再试。'},
                status_code=429,
                headers={'Retry-After': str(retry_after)},
            )
        body, body_err = await _read_json_body(request)
        if body_err is not None:
            return body_err
        passcode = body.get('passcode', '') if isinstance(body, dict) else ''
        if not isinstance(passcode, str):
            return _problem(400, 'INVALID_REQUEST', 'passcode 须为字符串。')
        if not cfg.access_password:
            return JSONResponse({'ok': True, 'auth_required': False, 'authenticated': True})
        if not _safe_compare(passcode, cfg.access_password):
            login_limiter.record_failure(client_ip)
            return _problem(401, 'INVALID_PASSCODE', '访问密码不正确。')
        login_limiter.clear(client_ip)
        old_cookie = request.cookies.get(_COOKIE_NAME, '')
        if old_cookie:
            sessions.revoke(old_cookie)
        token = sessions.create()
        is_https = _is_https_request(request)
        resp = JSONResponse({'ok': True, 'auth_required': True, 'authenticated': True})
        resp.set_cookie(
            key=_COOKIE_NAME,
            value=token,
            httponly=True,
            secure=is_https,
            samesite='lax',
            max_age=int(_SESSION_TTL_SECONDS),
            path='/',
        )
        return resp

    @app.post('/api/auth/logout')
    async def api_auth_logout(request: Request) -> JSONResponse:
        cookie_val = request.cookies.get(_COOKIE_NAME, '')
        sessions.revoke(cookie_val)
        resp = JSONResponse({'ok': True, 'authenticated': not bool(cfg.access_password)})
        resp.delete_cookie(
            key=_COOKIE_NAME,
            path='/',
            httponly=True,
            samesite='lax',
            secure=_is_https_request(request),
        )
        return resp

    @app.post('/api/env/health')
    async def api_env_health(request: Request) -> dict[str, Any]:
        is_default_env = not _has_custom_target(request)

        async def _check_api() -> dict[str, Any]:
            try:
                target = _resolve_target(request)
            except ValueError as exc:
                return {'ok': False, 'status': None, 'latency_ms': 0.0, 'detail': str(exc)}
            client = _http_client(target.verify_tls)
            started = monotonic()
            try:
                resp = await client.get(target.base_url + '/healthz', timeout=httpx.Timeout(5.0, connect=3.0))
                latency_ms = round((monotonic() - started) * 1000, 1)
                return {
                    'ok': 200 <= resp.status_code < 300,
                    'status': resp.status_code,
                    'latency_ms': latency_ms,
                    'detail': 'ok' if 200 <= resp.status_code < 300 else f'HTTP {resp.status_code}',
                }
            except httpx.HTTPError as exc:
                return {
                    'ok': False,
                    'status': None,
                    'latency_ms': round((monotonic() - started) * 1000, 1),
                    'detail': f'连接失败（{type(exc).__name__}）',
                }

        async def _check_db() -> dict[str, Any]:
            if not is_default_env:
                return {'ok': False, 'detail': '自定义目标环境不直连本地只读数据库'}
            if db_reader is not None:
                return await run_in_threadpool(db_reader.check_health)
            if db_init_error:
                return {'ok': False, 'detail': f'数据库配置无效（{db_init_error}）'}
            return {'ok': False, 'detail': '未配置 CONSOLE_DATABASE_URL'}

        async def _check_hiagent() -> dict[str, Any]:
            if not hiagent_url:
                return {'ok': False, 'latency_ms': None, 'detail': '未配置 CONSOLE_HIAGENT_MOCK_URL'}
            headers = {'Apikey': cfg.hiagent_mock_api_key} if cfg.hiagent_mock_api_key else {}
            client = _http_client(True)
            started = monotonic()
            try:
                resp = await client.get(
                    hiagent_url + '/healthz',
                    headers=headers,
                    timeout=httpx.Timeout(5.0, connect=3.0),
                )
                latency_ms = round((monotonic() - started) * 1000, 1)
                return {
                    'ok': 200 <= resp.status_code < 300,
                    'latency_ms': latency_ms,
                    'detail': 'ok' if 200 <= resp.status_code < 300 else f'HTTP {resp.status_code}',
                }
            except httpx.HTTPError as exc:
                return {
                    'ok': False,
                    'latency_ms': round((monotonic() - started) * 1000, 1),
                    'detail': f'连接失败（{type(exc).__name__}）',
                }

        async def _check_asr() -> dict[str, Any]:
            try:
                effective_asr_url = _resolve_asr_url(request)
            except ValueError as exc:
                return {'ok': False, 'latency_ms': None, 'detail': f'ASR 地址无效：{exc}'}
            if not effective_asr_url:
                detail = f'ASR 配置无效（{asr_config_error}）' if asr_config_error else '未配置公司 ASR 服务地址（可在上方设置或配置 CONSOLE_ASR_BASE_URL）'
                return {'ok': False, 'latency_ms': None, 'detail': detail}
            res = await probe_asr_health(_http_client(True), effective_asr_url)
            res['url'] = effective_asr_url
            return res

        api_health, db_health, hiagent_health, asr_health = await asyncio.gather(
            _check_api(),
            _check_db(),
            _check_hiagent(),
            _check_asr(),
        )
        return {'api': api_health, 'db': db_health, 'hiagent_mock': hiagent_health, 'asr': asr_health}

    @app.get('/api/hiagent/logs')
    async def api_hiagent_logs(
        limit: int = Query(50, ge=1, le=500),
        capability: str = Query(''),
        status: str = Query(''),
    ) -> Response:
        if not hiagent_url:
            return _problem(503, 'HIAGENT_MOCK_UNCONFIGURED', '未配置 HiAgent Mock 代理地址（CONSOLE_HIAGENT_MOCK_URL）。')
        params: dict[str, Any] = {'limit': limit}
        if capability.strip():
            params['capability'] = capability.strip()
        if status.strip():
            params['status'] = status.strip()
        headers: dict[str, str] = {'Accept': 'application/json'}
        if cfg.hiagent_mock_api_key:
            headers['Apikey'] = cfg.hiagent_mock_api_key
        client = _http_client(True)
        try:
            resp = await client.get(
                hiagent_url + '/admin/logs',
                params=params,
                headers=headers,
                timeout=httpx.Timeout(10.0, connect=3.0),
            )
        except httpx.HTTPError as exc:
            return _problem(502, 'HIAGENT_MOCK_UNREACHABLE', f'无法读取 HiAgent 代理日志：{type(exc).__name__}')
        return JSONResponse(_decode_response_body(resp), status_code=resp.status_code)

    # ── SOP & Meeting Minutes ────────────────────────────────────────────

    def _load_static_sop_json_bytes(path: Path) -> tuple[bytes | None, tuple[int, str, str] | None]:
        resolved = str(path.resolve())
        try:
            if not path.is_file():
                with _STATIC_SOP_CACHE_LOCK:
                    _STATIC_SOP_CACHE.pop(resolved, None)
                return None, (404, 'STATIC_SOP_NOT_FOUND', f'未找到静态 SOP 规则文件：{path.name}')
            st = path.stat()
        except OSError as exc:
            return None, (500, 'STATIC_SOP_INVALID', f'读取静态 SOP 规则失败：{type(exc).__name__}')

        sig = (st.st_mtime_ns, st.st_size)
        with _STATIC_SOP_CACHE_LOCK:
            cached = _STATIC_SOP_CACHE.get(resolved)
            if cached is not None and cached[0] == sig:
                return cached[1], None

        try:
            raw = path.read_text(encoding='utf-8')
            rules = json.loads(raw)
        except (OSError, ValueError) as exc:
            with _STATIC_SOP_CACHE_LOCK:
                _STATIC_SOP_CACHE.pop(resolved, None)
            return None, (500, 'STATIC_SOP_INVALID', f'读取静态 SOP 规则失败：{type(exc).__name__}')
        if not isinstance(rules, list):
            return None, (500, 'STATIC_SOP_INVALID', '静态 SOP 规则文件格式须为数组。')

        encoded = json.dumps(
            {'rules': rules, 'count': len(rules), 'source': path.name},
            ensure_ascii=False,
        ).encode('utf-8')
        with _STATIC_SOP_CACHE_LOCK:
            if len(_STATIC_SOP_CACHE) >= 16:
                _STATIC_SOP_CACHE.clear()
            _STATIC_SOP_CACHE[resolved] = (sig, encoded)
        return encoded, None

    @app.get('/api/sop/rules/default')
    async def api_sop_rules_default() -> Response:
        path = cfg.effective_static_sop_path
        encoded, err = await run_in_threadpool(_load_static_sop_json_bytes, path)
        if err is not None or encoded is None:
            status_code, code, message = err or (500, 'STATIC_SOP_INVALID', '读取静态 SOP 规则失败。')
            return _problem(status_code, code, message)
        return Response(content=encoded, media_type='application/json')

    @app.get('/api/sop/presets')
    async def api_sop_presets() -> dict[str, Any]:
        presets = await run_in_threadpool(
            load_sop_presets,
            presets_file=cfg.sop_presets_file or None,
            history_store=history_store,
            copy=False,
        )
        return {'presets': presets}

    @app.post('/api/sop/parse-transcript')
    async def api_sop_parse_transcript(request: Request) -> Response:
        ctype = request.headers.get('content-type', '').lower()
        start_seq = 1
        text_content = ''

        if ctype.startswith('multipart/form-data'):
            try:
                async with parse_multipart_request(
                    request,
                    staging_dir=storage.root,
                    max_file_bytes=min(storage.max_upload_bytes, 20_000_000),
                    file_field_name=None,
                ) as parsed:
                    if 'start_seq' in parsed.fields and parsed.fields['start_seq'].strip():
                        try:
                            start_seq = int(parsed.fields['start_seq'].strip())
                        except ValueError:
                            return _problem(422, 'INVALID_START_SEQ', 'start_seq 须为正整数。')
                    if parsed.file is not None:
                        raw_bytes = await run_in_threadpool(parsed.file.temp_path.read_bytes)
                        try:
                            text_content = raw_bytes.decode('utf-8-sig')
                        except UnicodeDecodeError:
                            text_content = raw_bytes.decode('gb18030', errors='replace')
                    elif 'text' in parsed.fields:
                        text_content = parsed.fields['text']
                    else:
                        return _problem(422, 'MISSING_TRANSCRIPT', '请上传转写文件或提供 text 字段。')
            except UploadError as exc:
                return _problem(exc.status_code, exc.code, exc.message)
        else:
            body, body_err = await _read_json_body(request)
            if body_err is not None:
                return body_err
            if not isinstance(body, dict) or not isinstance(body.get('text'), str):
                return _problem(422, 'MISSING_TRANSCRIPT', 'JSON 请求体须包含字符串字段 text。')
            text_content = body['text']
            if 'start_seq' in body and body['start_seq'] is not None:
                if isinstance(body['start_seq'], bool) or not isinstance(body['start_seq'], int):
                    return _problem(422, 'INVALID_START_SEQ', 'start_seq 须为正整数。')
                start_seq = body['start_seq']

        try:
            result = await run_in_threadpool(parse_transcript, text_content, start_seq=start_seq)
        except ValueError as exc:
            return _problem(422, 'INVALID_TRANSCRIPT', str(exc))
        return JSONResponse(result)

    @app.post('/api/sop/asr/tasks')
    async def api_sop_asr_create_task(request: Request) -> Response:
        try:
            effective_asr_url = _resolve_asr_url(request)
        except TargetNotAllowedError as exc:
            return _problem(403, 'TARGET_NOT_ALLOWED', str(exc))
        except ValueError as exc:
            return _problem(400, 'INVALID_ASR_URL', str(exc))
        if not effective_asr_url:
            return _problem(503, 'ASR_UNCONFIGURED', '未配置公司 ASR 服务地址（请在右上角环境设置填写，或配置 CONSOLE_ASR_BASE_URL）。')
        try:
            async with parse_multipart_request(
                request,
                staging_dir=storage.root,
                max_file_bytes=storage.max_upload_bytes,
                file_field_name=None,
            ) as parsed:
                if parsed.file is None:
                    return _problem(422, 'MISSING_AUDIO_FILE', '请上传会议音频文件。')
                ext = extract_extension(parsed.file.filename)
                if ext not in ALLOWED_AUDIO_EXTENSIONS:
                    supported = ', '.join(sorted(ALLOWED_AUDIO_EXTENSIONS))
                    return _problem(422, 'UNSUPPORTED_AUDIO_FORMAT', f'不支持的音频格式，仅支持：{supported}。')
                if parsed.file.size <= 0:
                    return _problem(422, 'EMPTY_AUDIO', '上传的音频文件为空。')
                if 'start_seq' in parsed.fields and parsed.fields['start_seq'].strip():
                    try:
                        parsed_seq = int(parsed.fields['start_seq'].strip())
                    except ValueError:
                        return _problem(422, 'INVALID_START_SEQ', 'start_seq 须为正整数。')
                    if parsed_seq < 1:
                        return _problem(422, 'INVALID_START_SEQ', 'start_seq 须为正整数。')
                hotword_id = parsed.fields.get('hotword_id', '').strip() or cfg.asr_hotword_id
                display_name = sanitize_display_filename(None, parsed.file.filename, ext)
                with open(parsed.file.temp_path, 'rb') as audio_fh:
                    created = await create_asr_upload_task(
                        _http_client(True),
                        effective_asr_url,
                        audio_fh,
                        display_name,
                        hotword_id=hotword_id,
                        content_length=parsed.file.size,
                    )
        except UploadError as exc:
            return _problem(exc.status_code, exc.code, exc.message)
        except AsrClientError as exc:
            return _problem(exc.status_code, exc.code, exc.message)

        return JSONResponse(
            {
                'task_id': created['task_id'],
                'filename': display_name,
                'bytes': created['bytes'],
                'status': 'processing',
            },
            status_code=202,
        )

    @app.get('/api/sop/asr/tasks/{task_id}')
    async def api_sop_asr_get_task(
        task_id: int,
        request: Request,
        start_seq: int = Query(1, ge=1),
    ) -> Response:
        if task_id < 1:
            return _problem(422, 'INVALID_TASK_ID', 'task_id 须为正整数。')
        try:
            effective_asr_url = _resolve_asr_url(request)
        except TargetNotAllowedError as exc:
            return _problem(403, 'TARGET_NOT_ALLOWED', str(exc))
        except ValueError as exc:
            return _problem(400, 'INVALID_ASR_URL', str(exc))
        if not effective_asr_url:
            return _problem(503, 'ASR_UNCONFIGURED', '未配置公司 ASR 服务地址（请在右上角环境设置填写，或配置 CONSOLE_ASR_BASE_URL）。')
        try:
            result = await get_asr_task_status(
                _http_client(True),
                effective_asr_url,
                task_id,
                start_seq=start_seq,
            )
        except AsrClientError as exc:
            return _problem(exc.status_code, exc.code, exc.message)
        return JSONResponse(result)

    @app.post('/api/sop/asr/tasks/{task_id}/cancel')
    async def api_sop_asr_cancel_task(task_id: int, request: Request) -> Response:
        if task_id < 1:
            return _problem(422, 'INVALID_TASK_ID', 'task_id 须为正整数。')
        try:
            effective_asr_url = _resolve_asr_url(request)
        except TargetNotAllowedError as exc:
            return _problem(403, 'TARGET_NOT_ALLOWED', str(exc))
        except ValueError as exc:
            return _problem(400, 'INVALID_ASR_URL', str(exc))
        if not effective_asr_url:
            return _problem(503, 'ASR_UNCONFIGURED', '未配置公司 ASR 服务地址（请在右上角环境设置填写，或配置 CONSOLE_ASR_BASE_URL）。')
        try:
            result = await cancel_asr_task(_http_client(True), effective_asr_url, task_id)
        except AsrClientError as exc:
            return _problem(exc.status_code, exc.code, exc.message)
        return JSONResponse(result)

    @app.post('/api/sop/meetings/start')
    async def api_sop_meetings_start(request: Request) -> Response:
        body, body_err = await _read_json_body(request)
        if body_err is not None:
            return body_err
        return await _proxy_json(request, 'POST', '/api/v1/sop/meetings/start', token_kind='sop', request_body=body)

    @app.post('/api/sop/transcripts')
    async def api_sop_transcripts(request: Request) -> Response:
        body, body_err = await _read_json_body(request)
        if body_err is not None:
            return body_err
        return await _proxy_json(request, 'POST', '/api/v1/sop/transcripts', token_kind='sop', request_body=body)

    @app.post('/api/sop/meetings/{meeting_id}/minutes/generate')
    async def api_sop_minutes_generate(meeting_id: str, request: Request) -> Response:
        if not _SAFE_PATH_ID_RE.fullmatch(meeting_id) or '..' in meeting_id:
            return _problem(422, 'INVALID_MEETING_ID', 'meeting_id 格式无效。')
        body, body_err = await _read_json_body(request)
        if body_err is not None:
            return body_err
        encoded_id = quote(meeting_id, safe='')
        return await _proxy_json(
            request,
            'POST',
            f'/api/v1/sop/meetings/{encoded_id}/minutes/generate',
            token_kind='sop',
            request_body=body,
        )

    @app.get('/api/sop/tasks/{task_id}')
    async def api_sop_task_status(task_id: str, request: Request) -> Response:
        if not _SAFE_PATH_ID_RE.fullmatch(task_id) or '..' in task_id:
            return _problem(422, 'INVALID_TASK_ID', 'task_id 格式无效。')
        encoded_id = quote(task_id, safe='')
        return await _proxy_json(
            request,
            'GET',
            f'/api/v1/sop/tasks/{encoded_id}',
            token_kind='sop',
            include_request_body=False,
        )

    # ── Shared History Helpers (SOP / QA / Risk) ─────────────────────────

    @dataclass(frozen=True)
    class _HistoryModuleSpec:
        store: Any
        entity_id_field: str
        db_id_field: str
        invalid_db_id_code: str
        not_found_db_code: str
        db_list_method: str
        db_detail_method: str
        summarize_fn: Callable[[dict[str, Any]], dict[str, Any]]
        search_fields: tuple[str, ...]
        db_label: str
        archive_label: str
        db_not_found_msg: str
        detail_db_not_found_msg: str
        detail_archive_not_found_msg: str

    _history_specs: dict[str, _HistoryModuleSpec] = {
        'sop': _HistoryModuleSpec(
            store=history_store,
            entity_id_field='meeting_id',
            db_id_field='from_db_meeting_id',
            invalid_db_id_code='INVALID_MEETING_ID',
            not_found_db_code='MEETING_NOT_FOUND',
            db_list_method='list_sop_meetings',
            db_detail_method='get_sop_meeting_detail',
            summarize_fn=summarize_snapshot,
            search_fields=('title', 'flight_no', 'meeting_id', 'crew_leader_name', 'route', 'notes'),
            db_label='会议',
            archive_label='历史归档快照',
            db_not_found_msg='未找到指定数据库会议记录。',
            detail_db_not_found_msg='未找到指定历史会议记录。',
            detail_archive_not_found_msg='未找到指定历史归档快照。',
        ),
        'qa': _HistoryModuleSpec(
            store=qa_history_store,
            entity_id_field='session_id',
            db_id_field='from_db_session_id',
            invalid_db_id_code='INVALID_SESSION_ID',
            not_found_db_code='SESSION_NOT_FOUND',
            db_list_method='list_qa_sessions',
            db_detail_method='get_qa_session_detail',
            summarize_fn=summarize_qa_snapshot,
            search_fields=('title', 'session_id', 'first_question', 'last_question', 'notes'),
            db_label='QA 会话',
            archive_label='QA 归档快照',
            db_not_found_msg='未找到指定数据库 QA 会话记录。',
            detail_db_not_found_msg='未找到指定 QA 历史会话。',
            detail_archive_not_found_msg='未找到指定 QA 归档快照。',
        ),
        'risk': _HistoryModuleSpec(
            store=risk_history_store,
            entity_id_field='run_id',
            db_id_field='from_db_run_id',
            invalid_db_id_code='INVALID_RUN_ID',
            not_found_db_code='RUN_NOT_FOUND',
            db_list_method='list_risk_runs',
            db_detail_method='get_risk_run_detail',
            summarize_fn=summarize_risk_snapshot,
            search_fields=('title', 'flight_no', 'rule_id', 'rule_name', 'request_id', 'error_code', 'notes'),
            db_label='风险解读记录',
            archive_label='风险解读归档快照',
            db_not_found_msg='未找到指定数据库风险解读记录。',
            detail_db_not_found_msg='未找到指定风险解读历史记录。',
            detail_archive_not_found_msg='未找到指定风险解读归档快照。',
        ),
    }

    async def _parse_archive_envelope(
        request: Request,
        *,
        store_max_bytes: int,
        db_id_field: str,
    ) -> tuple[dict[str, Any] | None, JSONResponse | None]:
        content_length = request.headers.get('content-length')
        if content_length is not None:
            if not re.fullmatch(r'[0-9]{1,15}', content_length.strip()):
                return None, _problem(400, 'INVALID_CONTENT_LENGTH', '无效的 Content-Length 请求头。')
            if int(content_length.strip()) > store_max_bytes:
                return None, _problem(413, 'ARCHIVE_TOO_LARGE', '归档快照超过大小上限。')
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > store_max_bytes:
                return None, _problem(413, 'ARCHIVE_TOO_LARGE', '归档快照超过大小上限。')
            raw.extend(chunk)
        try:
            body = json.loads(raw.decode('utf-8')) if raw else None
        except (UnicodeDecodeError, ValueError):
            return None, _problem(400, 'INVALID_JSON', '请求体须为合法 JSON。')
        if not isinstance(body, dict):
            return None, _problem(400, 'INVALID_REQUEST', '请求体须为 JSON 对象。')
        has_db_id = db_id_field in body and body[db_id_field] is not None
        has_snapshot = 'snapshot' in body and body['snapshot'] is not None
        if has_db_id and has_snapshot:
            return None, _problem(400, 'INVALID_REQUEST', f'不能同时提供 {db_id_field} 与 snapshot。')
        if not has_db_id and not has_snapshot:
            return None, _problem(400, 'INVALID_REQUEST', f'请提供 {db_id_field} 或 snapshot。')
        return body, None

    async def _history_list(
        spec: _HistoryModuleSpec,
        request: Request,
        *,
        q: str,
        source: Literal['all', 'archived', 'db'],
        limit: int,
        extra_filter: Callable[[dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        if _has_custom_target(request):
            archived_items = await run_in_threadpool(spec.store.list_summaries)
            db_connected = False
            db_detail: str | None = '自定义目标环境模式下不读取本机数据库，仅展示本地归档记录'
            db_items: list[dict[str, Any]] = []
        elif db_reader is None:
            archived_items = await run_in_threadpool(spec.store.list_summaries)
            db_connected = False
            db_detail = db_init_error or '未配置只读数据库连接（CONSOLE_DATABASE_URL）'
            db_items = []
        else:
            db_list_fn = getattr(db_reader, spec.db_list_method)
            archived_items, db_res = await asyncio.gather(
                run_in_threadpool(spec.store.list_summaries),
                run_in_threadpool(db_list_fn, 200),
            )
            db_connected = bool(db_res.get('connected', False))
            db_detail = db_res.get('detail')
            raw_db_items = db_res.get('items')
            db_items = raw_db_items if isinstance(raw_db_items, list) else []

        archived_entity_ids = {
            item[spec.entity_id_field] for item in archived_items if item.get(spec.entity_id_field)
        }
        deduped_db_items = [
            item for item in db_items if item.get(spec.entity_id_field) not in archived_entity_ids
        ]
        archived_count = len(archived_items)
        db_count = len(deduped_db_items)

        merged = [*archived_items, *deduped_db_items]
        # Pinned first, then updated_at desc, then record_id asc for deterministic tie-breaking.
        merged.sort(key=lambda item: str(item.get('record_id') or ''))
        merged.sort(key=lambda item: parse_iso_timestamp(item.get('updated_at')), reverse=True)
        merged.sort(key=lambda item: bool(item.get('pinned')), reverse=True)

        filtered = merged
        if source != 'all':
            filtered = [item for item in filtered if item.get('source') == source]
        if extra_filter is not None:
            filtered = [item for item in filtered if extra_filter(item)]

        query_text = q.strip().casefold()
        if query_text:
            filtered = [
                item
                for item in filtered
                if any(
                    isinstance(item.get(field), str) and query_text in item[field].casefold()
                    for field in spec.search_fields
                )
            ]

        return {
            'items': filtered[:limit],
            'total': len(filtered),
            'archived_count': archived_count,
            'db_count': db_count,
            'db_connected': db_connected,
            'db_detail': db_detail,
        }

    async def _history_archive(spec: _HistoryModuleSpec, request: Request) -> Response:
        body, err = await _parse_archive_envelope(
            request,
            store_max_bytes=spec.store.max_bytes,
            db_id_field=spec.db_id_field,
        )
        if err is not None or body is None:
            return err or _problem(400, 'INVALID_REQUEST', '请求无效。')

        override_record_id: str | None = None
        if 'record_id' in body and body['record_id'] is not None:
            if not isinstance(body['record_id'], str):
                return _problem(400, 'INVALID_RECORD_ID', 'record_id 须为字符串。')
            if body['record_id'] != '':
                override_record_id = body['record_id']

        override_title: str | None = None
        if 'title' in body and body['title'] is not None:
            if not isinstance(body['title'], str):
                return _problem(400, 'INVALID_REQUEST', 'title 须为字符串。')
            override_title = body['title']

        override_notes: str | None = None
        if 'notes' in body and body['notes'] is not None:
            if not isinstance(body['notes'], str):
                return _problem(400, 'INVALID_REQUEST', 'notes 须为字符串。')
            override_notes = body['notes']

        override_pinned: bool | None = None
        if 'pinned' in body and body['pinned'] is not None:
            if not isinstance(body['pinned'], bool):
                return _problem(400, 'INVALID_REQUEST', 'pinned 须为布尔值。')
            override_pinned = body['pinned']

        if body.get(spec.db_id_field) is not None:
            from_db_id = body[spec.db_id_field]
            if not isinstance(from_db_id, str) or not _SAFE_PATH_ID_RE.fullmatch(from_db_id) or '..' in from_db_id:
                return _problem(400, spec.invalid_db_id_code, f'{spec.db_id_field} 格式无效。')
            if _has_custom_target(request):
                return _problem(400, 'CUSTOM_TARGET_DB_DISABLED', '自定义目标环境模式下不能从本机数据库归档。')
            if db_reader is None:
                return _problem(503, 'DB_UNCONFIGURED', db_init_error or '未配置只读数据库连接（CONSOLE_DATABASE_URL）。')
            db_detail_fn = getattr(db_reader, spec.db_detail_method)
            try:
                detail = await run_in_threadpool(db_detail_fn, from_db_id)
            except SQLAlchemyError as exc:
                return _problem(503, 'DB_ERROR', f'读取数据库{spec.db_label}失败（{type(exc).__name__}）')
            if detail is None:
                return _problem(404, spec.not_found_db_code, spec.db_not_found_msg)
            target_snapshot = detail
        else:
            raw_snapshot = body['snapshot']
            if not isinstance(raw_snapshot, dict):
                return _problem(400, 'INVALID_SNAPSHOT', 'snapshot 须为 JSON 对象。')
            target_snapshot = raw_snapshot

        try:
            saved = await run_in_threadpool(
                spec.store.save_snapshot,
                target_snapshot,
                record_id=override_record_id,
                title=override_title,
                notes=override_notes,
                pinned=override_pinned,
            )
        except SnapshotTooLargeError as exc:
            return _problem(413, 'ARCHIVE_TOO_LARGE', str(exc))
        except ValueError as exc:
            return _problem(400, 'INVALID_SNAPSHOT', str(exc))

        return JSONResponse(
            {
                'ok': True,
                'record_id': saved['record_id'],
                'item': spec.summarize_fn(saved),
                'snapshot': saved,
            },
            status_code=200,
        )

    async def _history_detail(spec: _HistoryModuleSpec, record_id: str, request: Request) -> Response:
        if record_id.startswith('db:'):
            entity_id = record_id[3:]
            if not _SAFE_PATH_ID_RE.fullmatch(entity_id) or '..' in entity_id:
                return _problem(400, 'INVALID_RECORD_ID', f'无效的数据库{spec.db_label} ID。')
            if _has_custom_target(request):
                return _problem(400, 'CUSTOM_TARGET_DB_DISABLED', '自定义目标环境模式下不读取本机数据库记录。')
            if db_reader is None:
                return _problem(503, 'DB_UNCONFIGURED', db_init_error or '未配置只读数据库连接（CONSOLE_DATABASE_URL）。')
            db_detail_fn = getattr(db_reader, spec.db_detail_method)
            try:
                detail = await run_in_threadpool(db_detail_fn, entity_id)
            except SQLAlchemyError as exc:
                return _problem(503, 'DB_ERROR', f'读取数据库{spec.db_label}失败（{type(exc).__name__}）')
            if detail is None:
                return _problem(404, 'HISTORY_NOT_FOUND', spec.detail_db_not_found_msg)
            return JSONResponse(detail)

        try:
            snapshot = await run_in_threadpool(spec.store.get_snapshot, record_id)
        except SnapshotTooLargeError as exc:
            return _problem(413, 'ARCHIVE_TOO_LARGE', str(exc))
        except ValueError as exc:
            return _problem(400, 'INVALID_RECORD_ID', str(exc))
        if snapshot is None:
            return _problem(404, 'HISTORY_NOT_FOUND', spec.detail_archive_not_found_msg)
        return JSONResponse(snapshot)

    async def _history_delete(spec: _HistoryModuleSpec, record_id: str) -> Response:
        if record_id.startswith('db:'):
            return _problem(400, 'READONLY_DB_RECORD', '数据库实时记录为只读，仅支持删除本地归档快照。')
        try:
            deleted = await run_in_threadpool(spec.store.delete_snapshot, record_id)
        except ValueError as exc:
            return _problem(400, 'INVALID_RECORD_ID', str(exc))
        if not deleted:
            return _problem(404, 'HISTORY_NOT_FOUND', f'未找到指定{spec.archive_label}。')
        return JSONResponse({'ok': True, 'deleted': record_id})

    # ── SOP / QA / Risk History Routes ───────────────────────────────────

    @app.get('/api/sop/history')
    async def api_sop_history_list(
        request: Request,
        q: str = Query(''),
        source: Literal['all', 'archived', 'db'] = Query('all'),
        has_minutes: bool = Query(False),
        limit: int = Query(100, ge=1, le=200),
    ) -> dict[str, Any]:
        return await _history_list(
            _history_specs['sop'],
            request,
            q=q,
            source=source,
            limit=limit,
            extra_filter=(lambda item: bool(item.get('has_minutes'))) if has_minutes else None,
        )

    @app.post('/api/sop/history/archive')
    async def api_sop_history_archive(request: Request) -> Response:
        return await _history_archive(_history_specs['sop'], request)

    @app.get('/api/sop/history/{record_id:path}')
    async def api_sop_history_detail(record_id: str, request: Request) -> Response:
        return await _history_detail(_history_specs['sop'], record_id, request)

    @app.delete('/api/sop/history/{record_id:path}')
    async def api_sop_history_delete(record_id: str) -> Response:
        return await _history_delete(_history_specs['sop'], record_id)

    @app.get('/api/qa/history')
    async def api_qa_history_list(
        request: Request,
        q: str = Query(''),
        source: Literal['all', 'archived', 'db'] = Query('all'),
        status: str = Query(''),
        limit: int = Query(100, ge=1, le=200),
    ) -> dict[str, Any]:
        status_filter = status.strip()
        return await _history_list(
            _history_specs['qa'],
            request,
            q=q,
            source=source,
            limit=limit,
            extra_filter=(lambda item: item.get('status') == status_filter) if status_filter else None,
        )

    @app.post('/api/qa/history/archive')
    async def api_qa_history_archive(request: Request) -> Response:
        return await _history_archive(_history_specs['qa'], request)

    @app.get('/api/qa/history/{record_id:path}')
    async def api_qa_history_detail(record_id: str, request: Request) -> Response:
        return await _history_detail(_history_specs['qa'], record_id, request)

    @app.delete('/api/qa/history/{record_id:path}')
    async def api_qa_history_delete(record_id: str) -> Response:
        return await _history_delete(_history_specs['qa'], record_id)

    @app.get('/api/risk/history')
    async def api_risk_history_list(
        request: Request,
        q: str = Query(''),
        source: Literal['all', 'archived', 'db'] = Query('all'),
        status: str = Query(''),
        limit: int = Query(100, ge=1, le=200),
    ) -> dict[str, Any]:
        status_filter = status.strip()
        return await _history_list(
            _history_specs['risk'],
            request,
            q=q,
            source=source,
            limit=limit,
            extra_filter=(lambda item: item.get('status') == status_filter) if status_filter else None,
        )

    @app.post('/api/risk/history/archive')
    async def api_risk_history_archive(request: Request) -> Response:
        return await _history_archive(_history_specs['risk'], request)

    @app.get('/api/risk/history/{record_id:path}')
    async def api_risk_history_detail(record_id: str, request: Request) -> Response:
        return await _history_detail(_history_specs['risk'], record_id, request)

    @app.delete('/api/risk/history/{record_id:path}')
    async def api_risk_history_delete(record_id: str) -> Response:
        return await _history_delete(_history_specs['risk'], record_id)

    # ── Lightweight History Counts (replaces 3x100 startup full list fetch) ──

    @app.get('/api/history/counts')
    async def api_history_counts(request: Request) -> dict[str, Any]:
        sop_archived, qa_archived, risk_archived = await asyncio.gather(
            run_in_threadpool(history_store.list_summaries),
            run_in_threadpool(qa_history_store.list_summaries),
            run_in_threadpool(risk_history_store.list_summaries),
        )

        sop_arch_ids = {str(item['meeting_id']) for item in sop_archived if item.get('meeting_id')}
        qa_arch_ids = {str(item['session_id']) for item in qa_archived if item.get('session_id')}
        risk_arch_ids = {str(item['run_id']) for item in risk_archived if item.get('run_id')}

        if _has_custom_target(request) or db_reader is None:
            db_counts = {'sop': 0, 'qa': 0, 'risk': 0, 'connected': False}
        else:
            db_counts = await run_in_threadpool(
                db_reader.count_history,
                exclude_sop_ids=sop_arch_ids,
                exclude_qa_ids=qa_arch_ids,
                exclude_risk_ids=risk_arch_ids,
            )

        return {
            'sop': len(sop_archived) + int(db_counts.get('sop', 0)),
            'qa': len(qa_archived) + int(db_counts.get('qa', 0)),
            'risk': len(risk_archived) + int(db_counts.get('risk', 0)),
            'archived': {
                'sop': len(sop_archived),
                'qa': len(qa_archived),
                'risk': len(risk_archived),
            },
            'db': {
                'sop': int(db_counts.get('sop', 0)),
                'qa': int(db_counts.get('qa', 0)),
                'risk': int(db_counts.get('risk', 0)),
            },
            'db_connected': bool(db_counts.get('connected', False)),
        }

    # ── Callbacks Recorder ───────────────────────────────────────────────

    async def _receive_callback(kind: Literal['sop', 'qa'], request: Request) -> Response:
        content_length = request.headers.get('content-length')
        if content_length is not None:
            if not re.fullmatch(r'[0-9]{1,15}', content_length.strip()):
                return _problem(400, 'INVALID_CONTENT_LENGTH', '无效的 Content-Length 请求头。')
            if int(content_length.strip()) > _MAX_CALLBACK_BODY_BYTES:
                return _problem(413, 'CALLBACK_TOO_LARGE', '回调正文超过 64KB 上限。')
        if not cfg.callback_secret:
            if not _is_loopback_client(request):
                if cfg.access_password:
                    authed, rate_limit_resp = _authenticate_request(request)
                    if rate_limit_resp is not None:
                        return rate_limit_resp
                    if not authed:
                        return _problem(401, 'CALLBACK_AUTH_REQUIRED', '未配置回调签名密钥，拒绝未认证外部回调。')
                else:
                    return _problem(401, 'CALLBACK_AUTH_REQUIRED', '未配置回调签名密钥，仅允许本机回环或已认证会话提交回调。')
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > _MAX_CALLBACK_BODY_BYTES:
                return _problem(413, 'CALLBACK_TOO_LARGE', '回调正文超过 64KB 上限。')
            raw.extend(chunk)
        if cfg.callback_secret and not _verify_callback_signature(cfg.callback_secret, bytes(raw), request.headers):
            return _problem(401, 'INVALID_SIGNATURE', '回调签名缺失、时间戳超窗或校验失败。')
        try:
            payload = json.loads(raw.decode('utf-8')) if raw else {}
        except (UnicodeDecodeError, ValueError):
            return _problem(400, 'INVALID_JSON', '回调正文须为合法 JSON。')
        entry = callbacks.record(kind, dict(request.headers), payload)
        return JSONResponse({'ok': True, 'id': entry['id']}, status_code=200)

    @app.post('/api/callbacks/sop')
    async def api_callback_sop(request: Request) -> Response:
        return await _receive_callback('sop', request)

    @app.post('/api/callbacks/qa')
    async def api_callback_qa(request: Request) -> Response:
        return await _receive_callback('qa', request)

    @app.get('/api/callbacks')
    async def api_list_callbacks(kind: str | None = Query(None)) -> dict[str, Any]:
        normalized = kind.strip().lower() if isinstance(kind, str) and kind.strip() else None
        items = callbacks.list(normalized)
        return {'items': items, 'total': len(items)}

    # ── QA Presets, SSE Ask, Suggestions, Sync, Upload & File Hosting ────

    @app.get('/api/qa/presets')
    async def api_qa_presets() -> dict[str, Any]:
        return get_qa_presets()

    @app.get('/api/qa/readiness')
    async def api_qa_readiness(request: Request) -> Response:
        return await _proxy_json(
            request,
            'GET',
            '/api/v1/qa/readiness',
            token_kind='qa',
            include_request_body=False,
        )

    @app.post('/api/qa/ask')
    async def api_qa_ask(request: Request) -> Response:
        body, body_err = await _read_json_body(request)
        if body_err is not None:
            return body_err
        try:
            target = _resolve_target(request)
        except TargetNotAllowedError as exc:
            return _problem(403, 'TARGET_NOT_ALLOWED', str(exc))
        except ValueError as exc:
            return _problem(400, 'INVALID_TARGET', str(exc))

        headers: dict[str, str] = {
            'Content-Type': 'application/json',
            'Accept': 'text/event-stream',
        }
        if target.qa_token:
            headers['Authorization'] = f'Bearer {target.qa_token}'

        client = _http_client(target.verify_tls)
        try:
            outgoing = client.build_request(
                'POST',
                target.base_url + '/api/v1/qa/ask',
                json=body,
                headers=headers,
                timeout=httpx.Timeout(120.0, connect=5.0, read=120.0),
            )
        except (httpx.HTTPError, ValueError, UnicodeEncodeError) as exc:
            return _problem(400, 'INVALID_TARGET', f'构造问答代理请求失败：{type(exc).__name__}')
        try:
            upstream = await client.send(outgoing, stream=True)
        except httpx.HTTPError as exc:
            return _problem(502, 'UPSTREAM_UNREACHABLE', f'无法连接问答服务：{type(exc).__name__}')

        mime = upstream.headers.get('content-type', '').split(';', 1)[0].strip().lower()
        if not upstream.is_success or mime != 'text/event-stream':
            try:
                await upstream.aread()
                decoded = _decode_response_body(upstream)
            finally:
                await upstream.aclose()
            return JSONResponse(decoded if decoded is not None else {'code': 'UPSTREAM_ERROR'}, status_code=upstream.status_code)

        async def _stream_sse():
            try:
                async for chunk in upstream.aiter_bytes():
                    if chunk:
                        yield chunk
            except httpx.HTTPError:
                return
            finally:
                await upstream.aclose()

        return StreamingResponse(
            _stream_sse(),
            status_code=upstream.status_code,
            media_type='text/event-stream',
            headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'},
            background=BackgroundTask(upstream.aclose),
        )

    @app.post('/api/qa/suggestions')
    async def api_qa_suggestions(request: Request) -> Response:
        body, body_err = await _read_json_body(request)
        if body_err is not None:
            return body_err
        return await _proxy_json(request, 'POST', '/api/v1/qa/suggestions', token_kind='qa', request_body=body)

    @app.post('/api/qa/sync/faqs')
    async def api_qa_sync_faqs(request: Request) -> Response:
        body, body_err = await _read_json_body(request)
        if body_err is not None:
            return body_err
        return await _proxy_json(request, 'POST', '/api/v1/qa/sync/faqs', token_kind='qa', request_body=body)

    @app.post('/api/qa/sync/documents')
    async def api_qa_sync_documents(request: Request) -> Response:
        body, body_err = await _read_json_body(request)
        if body_err is not None:
            return body_err
        return await _proxy_json(request, 'POST', '/api/v1/qa/sync/documents', token_kind='qa', request_body=body)

    @app.post('/api/qa/upload')
    async def api_qa_upload(request: Request) -> Response:
        try:
            target = _resolve_target(request)
        except TargetNotAllowedError as exc:
            return _problem(403, 'TARGET_NOT_ALLOWED', str(exc))
        except ValueError as exc:
            return _problem(400, 'INVALID_TARGET', str(exc))

        try:
            async with parse_multipart_request(
                request,
                staging_dir=storage.root,
                max_file_bytes=storage.max_upload_bytes,
                file_field_name='file',
            ) as parsed:
                if parsed.file is None:
                    return _problem(422, 'MISSING_FILE', '请上传知识文档文件（字段名 file）。')
                fields = parsed.fields
                raw_doc_id = (fields.get('document_id') or '').strip()
                if raw_doc_id:
                    if not _IDENTIFIER_RE.fullmatch(raw_doc_id):
                        return _problem(422, 'INVALID_DOCUMENT_ID', 'document_id 格式无效（须以字母或数字开头，长度 1-128）。')
                    document_id = raw_doc_id
                else:
                    document_id = f'doc-{uuid4().hex[:12]}'

                raw_version = (fields.get('version') or '').strip() or 'v1'
                if not _VERSION_RE.fullmatch(raw_version):
                    return _problem(422, 'INVALID_VERSION', 'version 格式无效（须为 v1、v2 等正整数版本号）。')

                raw_op = (fields.get('operation') or '').strip().lower()
                if raw_op:
                    if raw_op not in ('create', 'update'):
                        return _problem(422, 'INVALID_OPERATION', '上传操作仅支持 create 或 update。')
                    operation = raw_op
                else:
                    operation = 'create' if raw_version == 'v1' else 'update'

                auto_enable = _parse_bool(fields.get('auto_enable'), default=(operation == 'create'))
                category = (fields.get('category') or '').strip() or '业务手册'
                stored = await run_in_threadpool(storage.store_staged, parsed.file)
                file_name = sanitize_display_filename(fields.get('display_name'), parsed.file.filename, stored.ext)
        except UploadError as exc:
            return _problem(exc.status_code, exc.code, exc.message)

        file_origin = default_file_origin or f'http://127.0.0.1:{cfg.listen_port}'
        file_url = f'{file_origin}/files/{stored.key}'

        sync_items: list[dict[str, Any]] = [
            {
                'document_id': document_id,
                'operation': operation,
                'version': raw_version,
                'file_name': file_name,
                'file_url': file_url,
                'category': category,
            }
        ]
        op_version = raw_version
        if operation == 'create' and auto_enable:
            next_num = int(raw_version[1:]) + 1
            op_version = f'v{next_num}'
            sync_items.append(
                {
                    'document_id': document_id,
                    'operation': 'enable',
                    'version': op_version,
                }
            )

        sync_request_body = {'items': sync_items}
        headers: dict[str, str] = {'Content-Type': 'application/json', 'Accept': 'application/json'}
        if target.qa_token:
            headers['Authorization'] = f'Bearer {target.qa_token}'
        client = _http_client(target.verify_tls)
        started = monotonic()
        try:
            resp = await client.post(
                target.base_url + '/api/v1/qa/sync/documents',
                json=sync_request_body,
                headers=headers,
                timeout=httpx.Timeout(60.0, connect=5.0),
            )
            status_code = resp.status_code
            response_body = _decode_response_body(resp)
            if status_code >= 400:
                await run_in_threadpool(storage.delete_key, stored.key)
        except httpx.HTTPError as exc:
            await run_in_threadpool(storage.delete_key, stored.key)
            status_code = 502
            response_body = {
                'code': 'UPSTREAM_UNREACHABLE',
                'message': f'推送文档同步接口失败（已清理临时文件）：{type(exc).__name__}',
            }
        latency_ms = round((monotonic() - started) * 1000, 1)
        return JSONResponse(
            {
                'status_code': status_code,
                'latency_ms': latency_ms,
                'document_id': document_id,
                'version': raw_version,
                'operation_version': op_version,
                'file_name': file_name,
                'file_url': file_url,
                'file_size': stored.size,
                'request_body': sync_request_body,
                'response_body': response_body,
            },
            status_code=200,
        )

    @app.get('/files/{key:path}')
    async def serve_uploaded_file(key: str, request: Request) -> Response:
        authorized = False
        if cfg.file_token:
            auth = request.headers.get('authorization', '')
            expected = f'Bearer {cfg.file_token}'
            if _safe_compare(auth, expected):
                authorized = True

        passcode_supplied = bool(request.headers.get('x-console-passcode', ''))
        if not authorized and cfg.access_password:
            authed, rate_limit_resp = _authenticate_request(request)
            if rate_limit_resp is not None:
                return rate_limit_resp
            if authed:
                authorized = True

        if not authorized and not cfg.file_token and not passcode_supplied:
            if _is_loopback_client(request):
                authorized = True
            elif not cfg.access_password and cfg.allow_anonymous:
                authorized = True

        if not authorized:
            if cfg.file_token:
                return JSONResponse(
                    {'code': 'UNAUTHORIZED', 'message': '缺少或无效的文件访问凭证。'},
                    status_code=401,
                    headers={'WWW-Authenticate': 'Bearer'},
                )
            return _problem(401, 'CONSOLE_AUTH_REQUIRED', '请先输入控制台访问密码或提供有效文件访问凭证。')

        try:
            file_path, media_type = await run_in_threadpool(storage.resolve_key, key)
        except UploadError as exc:
            return _problem(exc.status_code, exc.code, exc.message)
        return FileResponse(
            file_path,
            media_type=media_type,
            headers={
                'Content-Disposition': f'attachment; filename="{file_path.name}"',
                'Content-Security-Policy': 'sandbox',
                'Cache-Control': 'no-store',
                'X-Content-Type-Options': 'nosniff',
            },
        )

    # ── Read-Only QA Library Inspection ──────────────────────────────────

    @app.get('/api/qa/library/documents')
    async def api_qa_library_documents(request: Request) -> dict[str, Any]:
        if request.headers.get('x-target-url', '').strip():
            return {
                'connected': False,
                'documents': [],
                'chunk_max_chars': cfg.qa_chunk_max_chars,
                'detail': '自定义目标环境不支持直连本地只读数据库',
            }
        if db_reader is None:
            return {
                'connected': False,
                'documents': [],
                'chunk_max_chars': cfg.qa_chunk_max_chars,
                'detail': db_init_error or '未配置只读数据库连接（CONSOLE_DATABASE_URL）',
            }
        result = await run_in_threadpool(db_reader.list_documents)
        result.setdefault('chunk_max_chars', cfg.qa_chunk_max_chars)
        return result

    @app.get('/api/qa/library/chunks')
    async def api_qa_library_chunks(
        request: Request,
        document_id: str = Query(..., min_length=1, max_length=128),
        version: str | None = Query(None),
        page: int = Query(1, ge=1, le=1_000_000),
        page_size: int = Query(20, ge=1, le=200),
        q: str = Query('', max_length=256),
    ) -> Response:
        if request.headers.get('x-target-url', '').strip():
            return JSONResponse(
                {
                    'connected': False,
                    'items': [],
                    'total': 0,
                    'filtered_total': 0,
                    'max_chars': 0,
                    'chunk_max_chars': cfg.qa_chunk_max_chars,
                    'over_limit': 0,
                    'over_1000': 0,
                    'page': page,
                    'page_size': page_size,
                    'detail': '自定义目标环境不支持直连本地只读数据库',
                }
            )
        if db_reader is None:
            return JSONResponse(
                {
                    'connected': False,
                    'items': [],
                    'total': 0,
                    'filtered_total': 0,
                    'max_chars': 0,
                    'chunk_max_chars': cfg.qa_chunk_max_chars,
                    'over_limit': 0,
                    'over_1000': 0,
                    'page': page,
                    'page_size': page_size,
                    'detail': db_init_error or '未配置只读数据库连接（CONSOLE_DATABASE_URL）',
                }
            )
        try:
            result = await run_in_threadpool(
                db_reader.list_chunks,
                document_id,
                version,
                page=page,
                page_size=page_size,
                q=q,
            )
        except ValueError as exc:
            return _problem(422, 'INVALID_VERSION', str(exc))
        if result is None:
            return _problem(404, 'DOCUMENT_NOT_FOUND', '未找到指定文档或版本切片。')
        return JSONResponse(result)

    @app.get('/api/qa/library/faqs')
    async def api_qa_library_faqs(request: Request) -> dict[str, Any]:
        if request.headers.get('x-target-url', '').strip():
            return {'connected': False, 'items': [], 'total': 0, 'detail': '自定义目标环境不支持直连本地只读数据库'}
        if db_reader is None:
            return {'connected': False, 'items': [], 'total': 0, 'detail': db_init_error or '未配置只读数据库连接（CONSOLE_DATABASE_URL）'}
        return await run_in_threadpool(db_reader.list_faqs)

    # ── AI Risk Interpretation Presets & Sync Proxy ──────────────────────

    @app.get('/api/risk/presets')
    async def api_risk_presets() -> dict[str, Any]:
        return {'presets': get_risk_presets()}

    @app.post('/api/risk/interpret')
    async def api_risk_interpret(request: Request) -> Response:
        body, body_err = await _read_json_body(request)
        if body_err is not None:
            return body_err
        try:
            target = _resolve_target(request)
        except TargetNotAllowedError as exc:
            return _problem(403, 'TARGET_NOT_ALLOWED', str(exc))
        except ValueError as exc:
            return _problem(400, 'INVALID_TARGET', str(exc))

        headers: dict[str, str] = {
            'Accept': 'application/json',
            'Content-Type': 'application/json',
        }
        if target.risk_token:
            headers['Authorization'] = f'Bearer {target.risk_token}'

        client = _http_client(target.verify_tls)
        try:
            resp = await client.post(
                target.base_url + '/api/v1/risk/interpret',
                json=body,
                headers=headers,
                timeout=httpx.Timeout(60.0, connect=5.0),
            )
        except httpx.TimeoutException:
            return JSONResponse(
                {
                    'code': 'MODEL_TIMEOUT',
                    'message': '风险解读代理请求超时（60s），请稍后重试。',
                    'retryable': True,
                },
                status_code=504,
            )
        except httpx.HTTPError as exc:
            return JSONResponse(
                {
                    'code': 'UPSTREAM_UNREACHABLE',
                    'message': f'无法连接风险解读服务：{type(exc).__name__}',
                    'retryable': True,
                },
                status_code=502,
            )

        decoded = _decode_response_body(resp)
        if decoded is None:
            return JSONResponse(
                {
                    'code': 'UPSTREAM_EMPTY',
                    'message': f'上游风险解读服务返回空响应（HTTP {resp.status_code}）。',
                    'retryable': resp.status_code >= 500,
                },
                status_code=resp.status_code,
            )
        if not isinstance(decoded, (dict, list)):
            return JSONResponse(
                {
                    'code': 'UPSTREAM_NON_JSON',
                    'message': str(decoded)[:500],
                    'retryable': resp.status_code >= 500,
                },
                status_code=resp.status_code,
            )
        return JSONResponse(decoded, status_code=resp.status_code)

    return app
