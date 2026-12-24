"""CLI entry point for the unified Preflight AI Test Console BFF."""

from __future__ import annotations

import argparse
from dataclasses import replace
import logging
import os
import sys

import uvicorn

from .server import ConsoleConfig, create_app

_LOOPBACK_BIND_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1'})


def validate_bind_security(host: str, cfg: ConsoleConfig) -> None:
    """Fail closed when binding non-loopback without access password unless explicitly allowed."""
    norm_host = (host or '').strip().lower()
    if norm_host.startswith('[') and norm_host.endswith(']'):
        norm_host = norm_host[1:-1]
    if norm_host in _LOOPBACK_BIND_HOSTS:
        return
    if not cfg.access_password and not cfg.allow_anonymous:
        raise ValueError(
            f'安全拒绝启动：监听非本机回环地址（{host}）时必须配置 CONSOLE_ACCESS_PASSWORD；'
            '如确需开放匿名访问，请显式设置 CONSOLE_ALLOW_ANONYMOUS=true。'
        )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description='Preflight AI Unified Test Console BFF')
    parser.add_argument('--host', default=os.environ.get('CONSOLE_HOST', '127.0.0.1'))
    parser.add_argument('--port', type=int, default=int(os.environ.get('CONSOLE_PORT', '18118')))
    args = parser.parse_args(argv)

    try:
        from preflight_ai.platform.logging_setup import configure_logging
    except ImportError:
        logging.basicConfig(
            level=logging.INFO,
            format='%(asctime)s %(levelname)s %(name)s %(message)s',
        )
    else:
        configure_logging('console')
    cfg = replace(ConsoleConfig.from_env(), listen_port=args.port)
    try:
        validate_bind_security(args.host, cfg)
    except ValueError as exc:
        logging.getLogger('test_console.server').error('console_boot_rejected reason=%s', exc)
        print(f'错误：{exc}', file=sys.stderr)
        raise SystemExit(2) from None
    logging.getLogger('test_console.server').info(
        'console_boot host=%s port=%d api_base_url=%s auth_enabled=%s',
        args.host,
        args.port,
        cfg.api_base_url or '-',
        bool(cfg.access_password),
    )
    app = create_app(cfg)
    uvicorn.run(app, host=args.host, port=args.port, access_log=False, server_header=False)


if __name__ == '__main__':
    main()
