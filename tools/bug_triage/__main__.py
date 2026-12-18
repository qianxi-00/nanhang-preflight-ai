"""Module entry point for `python -m tools.bug_triage`."""

from __future__ import annotations

from .cli import main

if __name__ == '__main__':
    raise SystemExit(main())
