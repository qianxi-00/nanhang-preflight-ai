"""Lightweight QA API-side service wiring decoupled from worker/PDF/jieba/AI dependencies."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
import inspect
from threading import Lock
from time import monotonic
from typing import Any

from preflight_ai.modules.qa.turns import Turns
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_index_store import IndexStore
from preflight_ai.platform.qa_migration import check_runtime_schema
from preflight_ai.platform.qa_turn_store import TurnStore


__all__ = [
    'SCHEMA_RECHECK_SECONDS',
    'SyncService',
    'api_services',
    'create_api_services',
]

SCHEMA_RECHECK_SECONDS = 300.0


def _supports_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _recent_check(
    check: Callable[[], Any],
    seconds: float,
    *,
    clock: Callable[[], float] | None = None,
) -> Callable[[], None]:
    """Cache a passing schema readiness check for ``seconds``; failures are never cached.

    Exposes ``recheck.invalidate()`` so callers can force immediate re-verification after a DB error.
    """
    now_fn = monotonic if clock is None else clock
    lock = Lock()
    passed: list[float | None] = [None]

    def recheck() -> None:
        now = now_fn()
        last = passed[0]
        if last is not None and now - last < seconds:
            return
        with lock:
            now = now_fn()
            last = passed[0]
            if last is not None and now - last < seconds:
                return
            check()
            passed[0] = now_fn()

    def invalidate() -> None:
        with lock:
            passed[0] = None

    recheck.invalidate = invalidate  # type: ignore[attr-defined]
    return recheck


class SyncService:
    """Lightweight API-side document sync and snapshot adapter.

    Provides the exact subset of ``Knowledge`` consumed by ``qa_api`` and ``Turns.submit``
    without importing ``knowledge.py``, ``qa_docreader``, ``pymupdf``, ``jieba``, ``qa_embedding``,
    ``qa_rerank``, or ``qa_worker``.
    """

    def __init__(self, store: IndexStore, *, retrieval_top_k: int = 10) -> None:
        self.store = store
        self.retrieval_top_k = int(retrieval_top_k)

    @property
    def snapshot_query(self):
        return self.store.snapshot_query

    def snapshot(self):
        return self.store.snapshot()

    def readiness_stats(self) -> dict[str, int]:
        return self.store.readiness_stats()

    def sync_item(self, item: dict[str, Any], *, validate_new: Callable[[], Any] | None = None):
        return self.store.sync_item(item, validate_new=validate_new)

    def sync_batch(self, items: list[dict[str, Any]], apply_fn: Callable[[Any, dict[str, Any]], Any]):
        return self.store.sync_batch(items, apply_fn)

    def close(self) -> None:
        self.store.close()


def _create_index_store(url: str, *, role: str, engine: Any = None) -> IndexStore:
    kwargs: dict[str, Any] = {}
    if _supports_kwarg(IndexStore.__init__, 'role'):
        kwargs['role'] = role
    if engine is not None and _supports_kwarg(IndexStore.__init__, 'engine'):
        kwargs['engine'] = engine
    return IndexStore(url, **kwargs)


def create_api_services(
    settings: Settings,
    *,
    engine: Any = None,
    schema_checker: Callable[..., Any] | None = None,
) -> tuple[Turns, SyncService, Callable[[], None]]:
    """Create lightweight QA API services sharing the process ``api`` engine plus a closer callback."""
    url = settings.qa_database_url or settings.database_url
    turn_kwargs: dict[str, Any] = {'role': 'api', 'engine': engine}
    if _supports_kwarg(TurnStore.__init__, 'legacy_cutover'):
        turn_kwargs['legacy_cutover'] = bool(getattr(settings, 'qa_legacy_cutover', False))
    turn_store = TurnStore(url, **turn_kwargs)
    index_store = _create_index_store(url, role='api', engine=engine)
    sync_service = SyncService(index_store, retrieval_top_k=settings.qa_retrieval_top_k)

    checker = check_runtime_schema if schema_checker is None else schema_checker
    schema = partial(checker, turn_store.engine, require_initialized=True)
    turns = Turns(
        turn_store,
        knowledge=sync_service,
        model=None,
        check_new_work=_recent_check(schema, SCHEMA_RECHECK_SECONDS),
        lease_seconds=settings.qa_lease_seconds,
        turn_timeout_seconds=settings.qa_turn_timeout_seconds,
    )

    def close() -> None:
        turns.close()
        sync_service.close()
        turn_store.close()

    return turns, sync_service, close


def api_services(
    settings: Settings,
    *,
    engine: Any = None,
    schema_checker: Callable[..., Any] | None = None,
) -> tuple[Turns, SyncService]:
    """Build lightweight API-side ``(turns, sync_service)`` compatible with ``qa_worker.api_services``."""
    turns, sync_service, _close = create_api_services(
        settings,
        engine=engine,
        schema_checker=schema_checker,
    )
    return turns, sync_service
