"""Centralized structured logging with host file rotation and secret redaction."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import time


_DEFAULT_FORMAT = '%(asctime)s.%(msecs)03d %(levelname)s [%(processName)s:%(threadName)s] %(name)s %(message)s'
_DEFAULT_DATEFMT = '%Y-%m-%d %H:%M:%S'
_BEIJING_TZ = timezone(timedelta(hours=8))
_NOISY_LOGGERS = ('httpx', 'httpcore', 'openai', 'urllib3', 'multipart')


def _beijing_timetuple(timestamp: float | None = None) -> time.struct_time:
    """Always format log timestamps in Asia/Shanghai (UTC+8), even if container TZ is unset."""
    ts = time.time() if timestamp is None else timestamp
    return datetime.fromtimestamp(ts, _BEIJING_TZ).timetuple()


class RedactingFormatter(logging.Formatter):
    """Formatter that applies secret redaction to the complete formatted log entry, including tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


def _make_formatter() -> logging.Formatter:
    formatter = RedactingFormatter(_DEFAULT_FORMAT, datefmt=_DEFAULT_DATEFMT)
    formatter.converter = _beijing_timetuple
    return formatter

_BEARER_RE = re.compile(r'(?i)\b(Bearer|Apikey)\s+([^\s,;\]}"\']+)')
_AUTH_SCHEME_RE = re.compile(r'(?i)\b(Authorization\s*[:=]\s*)(?:Basic|Digest|Token)\s+([^\s,;\]}"\']+)')
_KV_SECRET_RE = re.compile(
    r'(?i)(?<![a-z0-9_-])(["\']?)('
    r'(?!has[_-])[a-z0-9_-]*(?:api[_-]?key|password|passwd|secret(?:[_-]?key)?)'
    r'|(?!has[_-])(?!(?:cost|input|output|prompt|completion|total|reasoning|max|context|qa_share)[_-]?token\b)[a-z0-9_-]*token'
    r'|(?!has[_-])[a-z0-9_-]*authorization'
    r')(\1\s*[:=]\s*)(?:(")(?:\\.|[^"\\\r\n])+\\?("?)|(\')(?:\\.|[^\'\\\r\n])+\\?(\'?)|([^\s,;\'"}]+))'
)
_DSN_CRED_RE = re.compile(r'(?i)\b((?:(?:postgres(?:ql)?|mysql)(?:\+\w+)?|https?)://[^:/\s]+:)([^/\s]+)(@)')
_CTRL_CHAR_RE = re.compile(r'[\x00-\x1f\x7f]')


def _mask_kv_secret(match: re.Match[str]) -> str:
    open_q = match.group(4) or match.group(6) or ''
    close_q = match.group(5) or match.group(7) or ''
    return f'{match.group(1)}{match.group(2)}{match.group(3)}{open_q}***{close_q}'


def _escape_ctrl_char(match: re.Match[str]) -> str:
    ch = match.group(0)
    if ch == '\r':
        return '\\r'
    if ch == '\n':
        return '\\n'
    if ch == '\t':
        return '\\t'
    return f'\\x{ord(ch):02x}'


def sanitize_log_value(value: object, *, max_len: int | None = None) -> str:
    """Escape ASCII control characters (CR/LF/NUL/etc.) so untrusted values cannot inject log lines."""
    if value is None:
        return '-'
    text = _CTRL_CHAR_RE.sub(_escape_ctrl_char, str(value))
    if max_len is not None and len(text) > max_len:
        return text[:max_len]
    return text


def redact_secrets(text: str) -> str:
    """Mask bearer tokens, API keys, passwords, and DB credentials in log lines."""
    if not text:
        return text
    masked = _BEARER_RE.sub(r'\1 ***', text)
    masked = _AUTH_SCHEME_RE.sub(r'\1***', masked)
    masked = _KV_SECRET_RE.sub(_mask_kv_secret, masked)
    masked = _DSN_CRED_RE.sub(r'\1***\3', masked)
    return masked


class SecretRedactFilter(logging.Filter):
    """Logging filter that redacts credentials from formatted messages and args."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        masked = redact_secrets(rendered)
        if masked != rendered:
            record.msg = masked
            record.args = ()
        return True


def _resolve_level(raw: str | None) -> int:
    value = (raw if raw is not None else os.environ.get('LOG_LEVEL', 'INFO')).strip().upper()
    return getattr(logging, value, logging.INFO)


def _resolve_int_env(name: str, default: int, *, minimum: int) -> int:
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def configure_logging(
    service: str,
    *,
    level: str | None = None,
    log_dir: str | None = None,
    max_bytes: int | None = None,
    backup_count: int | None = None,
    force: bool = False,
) -> logging.Logger:
    """Configure root logging once with stdout + optional rotating file output and secret redaction."""
    root = logging.getLogger()
    resolved_level = _resolve_level(level)
    resolved_dir = (log_dir if log_dir is not None else os.environ.get('LOG_DIR', '')).strip()
    configured_key = (service, resolved_dir, resolved_level)

    if not force and getattr(root, '_preflight_log_key', None) == configured_key and root.handlers:
        return root

    if force or getattr(root, '_preflight_log_key', None) is not None:
        for existing in list(root.handlers):
            if getattr(existing, '_preflight_managed', False):
                root.removeHandler(existing)
                try:
                    existing.close()
                except Exception:
                    pass

    formatter = _make_formatter()
    redact_filter = SecretRedactFilter()

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(resolved_level)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(redact_filter)
    stream_handler._preflight_managed = True  # type: ignore[attr-defined]
    root.addHandler(stream_handler)

    file_error: str | None = None
    if resolved_dir:
        safe_name = re.sub(r'[^A-Za-z0-9._-]+', '_', service.strip() or 'app')
        target_dir = Path(resolved_dir)
        file_max = max_bytes if max_bytes is not None else _resolve_int_env('LOG_MAX_BYTES', 20 * 1024 * 1024, minimum=1024 * 1024)
        file_backups = backup_count if backup_count is not None else _resolve_int_env('LOG_BACKUP_COUNT', 10, minimum=1)
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            log_path = target_dir / f'{safe_name}.log'
            file_handler = RotatingFileHandler(
                log_path,
                maxBytes=file_max,
                backupCount=file_backups,
                encoding='utf-8',
                delay=True,
            )
            file_handler.setLevel(resolved_level)
            file_handler.setFormatter(formatter)
            file_handler.addFilter(redact_filter)
            file_handler._preflight_managed = True  # type: ignore[attr-defined]
            root.addHandler(file_handler)
        except OSError as exc:
            file_error = f'{type(exc).__name__}: {exc}'

    root.setLevel(resolved_level)
    root._preflight_log_key = configured_key  # type: ignore[attr-defined]

    third_party_level = logging.INFO if resolved_level <= logging.DEBUG else logging.WARNING
    for noisy in _NOISY_LOGGERS:
        logging.getLogger(noisy).setLevel(third_party_level)

    if file_error:
        logging.getLogger('preflight.logging').warning(
            'log_file_init_failed service=%s log_dir=%s error=%s fallback=stderr',
            service,
            resolved_dir,
            file_error,
        )
    return root


def configure_api_logging(service: str = 'api') -> None:
    """Configure API logging without mutating root level when LOG_DIR/LOG_LEVEL are unset."""
    if os.environ.get('LOG_DIR', '').strip() or os.environ.get('LOG_LEVEL', '').strip():
        configure_logging(service)
        return
    formatter = _make_formatter()
    redact_filter = SecretRedactFilter()
    for name in ('sop.v07.api', 'preflight'):
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        if not any(isinstance(flt, SecretRedactFilter) for flt in logger.filters):
            logger.addFilter(redact_filter)
        if not logger.hasHandlers():
            handler = logging.StreamHandler()
            handler.setFormatter(formatter)
            handler.addFilter(redact_filter)
            logger.addHandler(handler)
