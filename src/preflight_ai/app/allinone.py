"""Lightweight all-in-one process supervisor for single-app-container intranet deployment.

Runs idempotent DB migrations on startup, then launches and supervises:
- api (SOP / Minutes / QA / Risk HTTP service)
- worker (SOP & Minutes background worker)
- qa-worker (QA document indexing & turn worker, when QA_ENABLED=true)
- test-console (Unified Test Console BFF/UI, when CONSOLE_ENABLED=true)
- sender (V0.8 callback delivery worker, when SOP_RESULT_URL is configured)

Uses only Python stdlib on the --healthcheck path so container probes avoid heavy imports.
"""

from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
import logging
import os
import secrets
import signal
import subprocess
import sys
from time import monotonic, sleep
import urllib.error
import urllib.request


log = logging.getLogger('preflight.allinone')

_TRUE_VALUES = frozenset({'1', 'true', 'yes', 'on'})
_FALSE_VALUES = frozenset({'0', 'false', 'no', 'off'})


def parse_bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name, '').strip().lower()
    if not raw:
        return default
    if raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False
    return default


@dataclass
class ManagedProcess:
    name: str
    cmd: list[str]
    critical: bool = False
    env: dict[str, str] | None = None
    proc: subprocess.Popen | None = None
    started_at: float = 0.0
    restarts: deque[float] = field(default_factory=deque)
    next_start_at: float = 0.0
    consecutive_failures: int = 0


def _parse_port(source: Mapping[str, str], name: str, default: str) -> str:
    raw = (source.get(name) or default).strip()
    if not (raw.isascii() and raw.isdigit()):
        raise ValueError(f'{name} must be an integer in 1..65535')
    port = int(raw)
    if not 1 <= port <= 65535:
        raise ValueError(f'{name} must be an integer in 1..65535')
    return str(port)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise urllib.error.URLError(f'redirect disabled (HTTP {code})')


def build_process_specs(
    env: dict[str, str] | None = None,
    *,
    python_bin: str = sys.executable,
    wakeup_env: dict[str, str] | None = None,
) -> list[ManagedProcess]:
    """Build the ordered list of child process specifications from environment settings."""
    source = os.environ if env is None else env
    api_port = _parse_port(source, 'API_INTERNAL_PORT', '8443')
    console_port = _parse_port(source, 'CONSOLE_INTERNAL_PORT', '18118')
    qa_enabled = (source.get('QA_ENABLED', 'true').strip().lower() not in _FALSE_VALUES)
    console_enabled = (source.get('CONSOLE_ENABLED', 'true').strip().lower() not in _FALSE_VALUES)
    sender_url = source.get('SOP_RESULT_URL', '').strip()

    extra_env: dict[str, str] = {}
    if wakeup_env:
        extra_env.update(wakeup_env)
    if qa_enabled:
        local_console_origin = f'http://127.0.0.1:{console_port}'
        provider_base = (source.get('QA_PROVIDER_BASE_URL') or '').strip().rstrip('/')
        if (not provider_base or provider_base == local_console_origin) and not (source.get('QA_PROVIDER_TOKEN') or '').strip():
            extra_env['QA_PROVIDER_TOKEN'] = secrets.token_urlsafe(32)
        file_origin = (source.get('QA_FILE_ORIGIN') or '').strip().rstrip('/')
        if (not file_origin or file_origin == local_console_origin) and not (source.get('QA_FILE_TOKEN') or '').strip():
            extra_env['QA_FILE_TOKEN'] = secrets.token_urlsafe(32)

    child_env: dict[str, str] | None = None
    if extra_env:
        child_env = dict(source)
        child_env.update(extra_env)

    specs: list[ManagedProcess] = [
        ManagedProcess(
            name='api',
            cmd=[
                python_bin, '-m', 'uvicorn', 'preflight_ai.app.v07_api:create_app',
                '--factory', '--host', '0.0.0.0', '--port', api_port,
                '--no-access-log', '--no-server-header',
            ],
            critical=True,
            env=child_env,
        ),
        ManagedProcess(
            name='worker',
            cmd=[python_bin, '-m', 'preflight_ai.app.v07_worker'],
            env=child_env,
        ),
    ]
    if qa_enabled:
        specs.append(
            ManagedProcess(
                name='qa-worker',
                cmd=[python_bin, '-m', 'preflight_ai.app.qa_worker'],
                env=child_env,
            )
        )
    if console_enabled:
        specs.append(
            ManagedProcess(
                name='test-console',
                cmd=[python_bin, '-m', 'tools.test_console', '--host', '0.0.0.0', '--port', console_port],
                env=child_env,
            )
        )
    if sender_url:
        specs.append(
            ManagedProcess(
                name='sender',
                cmd=[python_bin, '-m', 'preflight_ai.app.v08_sender'],
                env=child_env,
            )
        )
    return specs


def wait_for_database(database_url: str, *, timeout_seconds: float = 60.0) -> None:
    """Wait until the configured database answers SELECT 1."""
    from sqlalchemy import create_engine, text

    from preflight_ai.platform.db_compat import normalize_database_url, server_engine_kwargs

    normalized_url = normalize_database_url(database_url)
    engine_kwargs = server_engine_kwargs(normalized_url, pool_size=1, max_overflow=0, connect_timeout=5)
    deadline = monotonic() + max(1.0, timeout_seconds)
    attempt = 0
    while True:
        attempt += 1
        engine = create_engine(normalized_url, **engine_kwargs)
        try:
            with engine.connect() as conn:
                conn.execute(text('SELECT 1'))
            log.info('database_ready attempt=%d', attempt)
            return
        except Exception as exc:
            if monotonic() >= deadline:
                log.error('database_wait_timeout attempts=%d error=%s', attempt, type(exc).__name__)
                raise
            if attempt == 1 or attempt % 5 == 0:
                log.info('waiting_for_database attempt=%d error=%s', attempt, type(exc).__name__)
            sleep(min(2.0, max(0.2, deadline - monotonic())))
        finally:
            engine.dispose()


def run_migrations(*, qa_enabled: bool, python_bin: str = sys.executable) -> None:
    """Run idempotent SOP and QA database schema migrations before launching services."""
    steps = [
        ('sop-migrate', [python_bin, '-m', 'preflight_ai.app.v07_worker', '--init-db']),
    ]
    if qa_enabled:
        steps.append((
            'qa-migrate',
            [python_bin, '-m', 'preflight_ai.app.qa_worker', '--init-db', '--bootstrap-empty-faq'],
        ))
    for label, cmd in steps:
        started = monotonic()
        log.info('migration_start step=%s', label)
        result = subprocess.run(cmd, check=False)
        elapsed_ms = (monotonic() - started) * 1000
        if result.returncode != 0:
            log.error('migration_failed step=%s rc=%d duration_ms=%.1f', label, result.returncode, elapsed_ms)
            raise RuntimeError(f'{label} exited with code {result.returncode}')
        log.info('migration_done step=%s duration_ms=%.1f', label, elapsed_ms)


def run_healthcheck(env: dict[str, str] | None = None, *, timeout: float = 3.0) -> bool:
    """Verify local API (and optional test-console) /healthz endpoints respond HTTP 200."""
    source = os.environ if env is None else env
    console_enabled = (source.get('CONSOLE_ENABLED', 'true').strip().lower() not in _FALSE_VALUES)
    try:
        api_port = _parse_port(source, 'API_INTERNAL_PORT', '8443')
        urls = [f'http://127.0.0.1:{api_port}/healthz']
        if console_enabled:
            console_port = _parse_port(source, 'CONSOLE_INTERNAL_PORT', '18118')
            urls.append(f'http://127.0.0.1:{console_port}/healthz')
    except ValueError:
        return False
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    for url in urls:
        try:
            with opener.open(url, timeout=timeout) as resp:
                if resp.status != 200:
                    return False
        except (urllib.error.URLError, TimeoutError, OSError):
            return False
    return True


def _terminate_all(specs: list[ManagedProcess], *, grace_seconds: float = 25.0) -> None:
    # Terminate HTTP frontends first so in-flight requests drain before workers exit.
    ordered = sorted(specs, key=lambda item: 0 if item.name in ('api', 'test-console') else 1)
    for item in ordered:
        if item.proc is not None and item.proc.poll() is None:
            log.info('stopping_process name=%s pid=%d', item.name, item.proc.pid)
            try:
                item.proc.terminate()
            except OSError:
                pass
    deadline = monotonic() + max(1.0, grace_seconds)
    while monotonic() < deadline:
        if all(item.proc is None or item.proc.poll() is not None for item in ordered):
            return
        sleep(0.2)
    for item in ordered:
        if item.proc is not None and item.proc.poll() is None:
            log.warning('killing_unresponsive_process name=%s pid=%d', item.name, item.proc.pid)
            try:
                item.proc.kill()
            except OSError:
                pass


def supervise(specs: list[ManagedProcess], *, grace_seconds: float = 25.0) -> int:
    """Spawn and supervise child processes until SIGTERM/SIGINT or fatal crash loop."""
    stopping = False

    def _on_signal(signum: int, _frame) -> None:
        nonlocal stopping
        if not stopping:
            log.info('supervisor_shutdown_signal signal=%d', signum)
            stopping = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass

    try:
        while not stopping:
            now = monotonic()
            for item in specs:
                if item.proc is None:
                    if now >= item.next_start_at:
                        try:
                            popen_kwargs = {'env': item.env} if item.env is not None else {}
                            item.proc = subprocess.Popen(item.cmd, **popen_kwargs)
                        except OSError as exc:
                            log.error('process_spawn_failed name=%s error=%s', item.name, type(exc).__name__)
                            item.consecutive_failures += 1
                            item.restarts.append(now)
                            while item.restarts and now - item.restarts[0] > 120.0:
                                item.restarts.popleft()
                            if item.critical and len(item.restarts) >= 5:
                                log.error('critical_process_crash_loop name=%s restarts_120s=%d', item.name, len(item.restarts))
                                return 1
                            max_backoff = 15.0 if item.critical else 60.0
                            backoff = min(max_backoff, float(2 ** min(item.consecutive_failures - 1, 6)))
                            item.next_start_at = now + backoff
                            log.warning('process_restart_scheduled name=%s delay_s=%.1f', item.name, backoff)
                            continue
                        item.started_at = now
                        log.info('process_started name=%s pid=%d', item.name, item.proc.pid)
                    continue
                rc = item.proc.poll()
                if rc is None:
                    if item.consecutive_failures > 0 and (now - item.started_at) >= 60.0:
                        item.consecutive_failures = 0
                    continue
                log.error('process_exited name=%s pid=%d rc=%d', item.name, item.proc.pid, rc)
                item.proc = None
                item.consecutive_failures += 1
                item.restarts.append(now)
                while item.restarts and now - item.restarts[0] > 120.0:
                    item.restarts.popleft()
                if item.critical and len(item.restarts) >= 5:
                    log.error('critical_process_crash_loop name=%s restarts_120s=%d', item.name, len(item.restarts))
                    return 1
                max_backoff = 15.0 if item.critical else 60.0
                backoff = min(max_backoff, float(2 ** min(item.consecutive_failures - 1, 6)))
                item.next_start_at = now + backoff
                log.warning('process_restart_scheduled name=%s delay_s=%.1f', item.name, backoff)
            sleep(0.5)
    finally:
        _terminate_all(specs, grace_seconds=grace_seconds)
    log.info('supervisor_stopped')
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description='Preflight AI all-in-one container supervisor')
    parser.add_argument('--healthcheck', action='store_true', help='Check local /healthz endpoints and exit')
    args = parser.parse_args(argv)

    if args.healthcheck:
        raise SystemExit(0 if run_healthcheck() else 1)

    from preflight_ai.platform.config import Settings
    from preflight_ai.platform.logging_setup import configure_logging
    from preflight_ai.platform.wakeup import allocate_wakeup_env

    configure_logging('supervisor')
    settings = Settings()
    qa_enabled = parse_bool_env('QA_ENABLED', settings.qa_enabled)
    console_enabled = parse_bool_env('CONSOLE_ENABLED', True)
    sender_configured = bool(os.environ.get('SOP_RESULT_URL', '').strip())
    log.info(
        'allinone_boot backend=%s protocol=%s qa_enabled=%s risk_enabled=%s console_enabled=%s '
        'sender_enabled=%s auth_disabled=%s',
        settings.model_backend,
        settings.sop_protocol,
        qa_enabled,
        settings.risk_interpretation_enabled,
        console_enabled,
        sender_configured,
        settings.auth_disabled,
    )
    if not sender_configured:
        log.info('sender_skipped reason=SOP_RESULT_URL_not_configured')

    wait_seconds = float(os.environ.get('DB_WAIT_SECONDS', '60') or '60')
    wait_for_database(settings.database_url, timeout_seconds=wait_seconds)
    run_migrations(qa_enabled=qa_enabled)

    wakeup_ports = allocate_wakeup_env()
    log.info('allinone_wakeup_allocated ports=%s', wakeup_ports)
    specs = build_process_specs(wakeup_env=wakeup_ports)
    grace_seconds = float(os.environ.get('STOP_GRACE_SECONDS', '25') or '25')
    raise SystemExit(supervise(specs, grace_seconds=grace_seconds))


if __name__ == '__main__':
    main()
