"""CLI entry point for the unified Preflight AI Test Console BFF."""

from __future__ import annotations

import argparse
import logging
import os

import uvicorn

from .server import ConsoleConfig, create_app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description='Preflight AI Unified Test Console BFF')
    parser.add_argument('--host', default=os.environ.get('CONSOLE_HOST', '127.0.0.1'))
    parser.add_argument('--port', type=int, default=int(os.environ.get('CONSOLE_PORT', '18118')))
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(name)s %(message)s',
    )
    app = create_app(ConsoleConfig.from_env())
    uvicorn.run(app, host=args.host, port=args.port, access_log=False)


if __name__ == '__main__':
    main()
