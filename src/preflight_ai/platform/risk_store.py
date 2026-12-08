"""Lightweight optional persistence store for AI risk interpretation run history."""

from __future__ import annotations

from threading import Lock
from time import time
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    delete,
    insert,
    select,
)
from sqlalchemy.engine import Engine
from sqlalchemy.pool import QueuePool

from preflight_ai.platform.db_compat import (
    EPOCH_FLOAT,
    ensure_index,
    release_shared_engine,
    schema_lock,
    shared_server_engine,
)


metadata = MetaData()

risk_runs = Table(
    'risk_interpretation_runs',
    metadata,
    Column('run_id', String(64), primary_key=True),
    Column('request_id', String(128), nullable=False, index=True),
    Column('rule_id', String(128), nullable=False, index=True),
    Column('rule_name', String(200), nullable=False, default=''),
    Column('flight_no', String(64), nullable=False, default=''),
    Column('flight_date', String(32), nullable=False, default=''),
    Column('status', String(16), nullable=False),
    Column('http_status', Integer, nullable=False),
    Column('error_code', String(64), nullable=True),
    Column('retryable', Boolean, nullable=True),
    Column('knowledge_truncated', Boolean, nullable=False, default=False),
    Column('processing_duration_ms', Integer, nullable=True),
    Column('request_payload', JSON, nullable=True),
    Column('response_payload', JSON, nullable=True),
    Column('created_at', EPOCH_FLOAT, nullable=False),
)
Index('ix_risk_runs_created_at', risk_runs.c.created_at)
Index('ix_risk_runs_rule_created', risk_runs.c.rule_id, risk_runs.c.created_at)


def _prepare_row(
    *,
    request_id: str,
    rule_id: str,
    rule_name: str,
    flight_no: str,
    flight_date: str,
    status: str,
    http_status: int,
    error_code: str | None = None,
    retryable: bool | None = None,
    knowledge_truncated: bool = False,
    processing_duration_ms: int | None = None,
    request_payload: dict[str, Any] | None = None,
    response_payload: dict[str, Any] | None = None,
    created_at: float | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    resolved_run_id = run_id or f'risk-{uuid4().hex[:16]}'
    ts = time() if created_at is None else float(created_at)
    return {
        'run_id': str(resolved_run_id)[:64],
        'request_id': str(request_id or '-')[:128],
        'rule_id': str(rule_id or '-')[:128],
        'rule_name': str(rule_name or '')[:200],
        'flight_no': str(flight_no or '')[:64],
        'flight_date': str(flight_date or '')[:32],
        'status': str(status or 'unknown')[:16],
        'http_status': int(http_status),
        'error_code': str(error_code)[:64] if error_code else None,
        'retryable': retryable,
        'knowledge_truncated': bool(knowledge_truncated),
        'processing_duration_ms': (
            max(0, int(processing_duration_ms)) if processing_duration_ms is not None else None
        ),
        'request_payload': request_payload,
        'response_payload': response_payload,
        'created_at': ts,
    }


class RiskRunStore:
    """Append-only run ledger for risk interpretation calls using process-shared server engines and retention pruning."""

    def __init__(self, engine: Engine, *, dedicated_pool: bool = True, role: str | None = None):
        self._close_lock = Lock()
        if role is not None and engine.dialect.name in ('postgresql', 'mysql'):
            self.engine = shared_server_engine(engine.url, role=role)
            self._owns_engine = True
        elif dedicated_pool and engine.dialect.name in ('postgresql', 'mysql'):
            self.engine = shared_server_engine(
                engine.url,
                role='default',
                pool_size=2,
                max_overflow=2,
                pool_timeout=5.0,
                poolclass=QueuePool,
            )
            self._owns_engine = True
        else:
            self.engine = engine
            self._owns_engine = False

    def setup(self) -> None:
        with self.engine.begin() as conn:
            with schema_lock(conn, 'preflight_risk_schema', 1176505609):
                metadata.create_all(conn)
                ensure_index(conn, risk_runs.name, 'ix_risk_runs_rule_created', 'rule_id, created_at')

    def close(self) -> None:
        with self._close_lock:
            if not self._owns_engine:
                return
            self._owns_engine = False
        release_shared_engine(self.engine)

    def record_run(
        self,
        *,
        request_id: str,
        rule_id: str,
        rule_name: str,
        flight_no: str,
        flight_date: str,
        status: str,
        http_status: int,
        error_code: str | None = None,
        retryable: bool | None = None,
        knowledge_truncated: bool = False,
        processing_duration_ms: int | None = None,
        request_payload: dict[str, Any] | None = None,
        response_payload: dict[str, Any] | None = None,
        created_at: float | None = None,
        run_id: str | None = None,
    ) -> str:
        row = _prepare_row(
            request_id=request_id,
            rule_id=rule_id,
            rule_name=rule_name,
            flight_no=flight_no,
            flight_date=flight_date,
            status=status,
            http_status=http_status,
            error_code=error_code,
            retryable=retryable,
            knowledge_truncated=knowledge_truncated,
            processing_duration_ms=processing_duration_ms,
            request_payload=request_payload,
            response_payload=response_payload,
            created_at=created_at,
            run_id=run_id,
        )
        with self.engine.begin() as conn:
            conn.execute(insert(risk_runs).values(**row))
        return row['run_id']

    def record_runs_batch(self, items: list[dict[str, Any]]) -> list[str]:
        if not items:
            return []
        rows = [_prepare_row(**item) for item in items]
        with self.engine.begin() as conn:
            conn.execute(insert(risk_runs), rows)
        return [row['run_id'] for row in rows]

    def prune_old_runs(
        self,
        *,
        retention_days: int = 30,
        max_rows: int = 50_000,
        batch_size: int = 500,
        max_batches: int = 20,
    ) -> int:
        """Delete expired or excess historical risk runs in bounded short transactions."""
        step = max(1, min(1000, int(batch_size)))
        batch_cap = max(1, int(max_batches))
        deleted = 0

        if retention_days > 0:
            cutoff = time() - float(retention_days) * 86_400.0
            for _ in range(batch_cap):
                with self.engine.begin() as conn:
                    old_ids = [
                        str(r[0])
                        for r in conn.execute(
                            select(risk_runs.c.run_id)
                            .where(risk_runs.c.created_at < cutoff)
                            .order_by(risk_runs.c.created_at.asc())
                            .limit(step)
                        ).all()
                    ]
                    if not old_ids:
                        break
                    res = conn.execute(delete(risk_runs).where(risk_runs.c.run_id.in_(old_ids)))
                    deleted += max(0, int(res.rowcount or 0))
                if len(old_ids) < step:
                    break

        if max_rows > 0:
            for _ in range(batch_cap):
                with self.engine.begin() as conn:
                    excess_ids = [
                        str(r[0])
                        for r in conn.execute(
                            select(risk_runs.c.run_id)
                            .order_by(risk_runs.c.created_at.desc(), risk_runs.c.run_id.desc())
                            .offset(int(max_rows))
                            .limit(step)
                        ).all()
                    ]
                    if not excess_ids:
                        break
                    res = conn.execute(delete(risk_runs).where(risk_runs.c.run_id.in_(excess_ids)))
                    deleted += max(0, int(res.rowcount or 0))
                if len(excess_ids) < step:
                    break

        return deleted
