"""Lightweight optional persistence store for AI risk interpretation run history."""

from __future__ import annotations

from time import time
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Float,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    insert,
)
from sqlalchemy.engine import Engine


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
    Column('created_at', Float, nullable=False),
)
Index('ix_risk_runs_created_at', risk_runs.c.created_at)


class RiskRunStore:
    """Append-only run ledger for risk interpretation calls (best-effort, non-blocking)."""

    def __init__(self, engine: Engine):
        self.engine = engine

    def setup(self) -> None:
        metadata.create_all(self.engine)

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
        resolved_run_id = run_id or f'risk-{uuid4().hex[:16]}'
        ts = time() if created_at is None else float(created_at)
        row = {
            'run_id': resolved_run_id[:64],
            'request_id': (request_id or '-')[:128],
            'rule_id': (rule_id or '-')[:128],
            'rule_name': (rule_name or '')[:200],
            'flight_no': (flight_no or '')[:64],
            'flight_date': (flight_date or '')[:32],
            'status': status[:16],
            'http_status': int(http_status),
            'error_code': error_code[:64] if error_code else None,
            'retryable': retryable,
            'knowledge_truncated': bool(knowledge_truncated),
            'processing_duration_ms': (
                max(0, int(processing_duration_ms)) if processing_duration_ms is not None else None
            ),
            'request_payload': request_payload,
            'response_payload': response_payload,
            'created_at': ts,
        }
        with self.engine.begin() as conn:
            conn.execute(insert(risk_runs).values(**row))
        return resolved_run_id
