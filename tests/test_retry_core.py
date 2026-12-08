"""Unit tests for v1.2.0 foundation: retry primitives, LONG_BLOB DDL, config fields, numpy, and HiAgent DSL."""

from __future__ import annotations

import asyncio
from dataclasses import FrozenInstanceError
import math
from pathlib import Path
import random
import threading
import time

import numpy as np
import pytest
from pydantic import ValidationError
from sqlalchemy import Column, MetaData, String, Table, create_engine, select
from sqlalchemy.dialects import mysql as mysql_dialect
from sqlalchemy.dialects import postgresql as pg_dialect
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.schema import CreateTable
import yaml

from preflight_ai.platform import db_compat, retry
from preflight_ai.platform.config import Settings
from preflight_ai.platform.db_compat import LONG_BLOB
from preflight_ai.platform.retry import (
    RetryPolicy,
    arun_with_retry,
    asleep_with_cancel,
    compute_backoff,
    is_retryable_http_status,
    is_retryable_model_error,
    run_with_retry,
    sleep_with_cancel,
)
from preflight_ai.platform.sop_v07_model import CallCancelled, ExecutionError, TransportError


REPO_ROOT = Path(__file__).resolve().parents[1]


class _CustomCancelError(RuntimeError):
    pass


class _FixedRng:
    def __init__(self, factor: float):
        self.factor = factor
        self.calls: list[tuple[float, float]] = []

    def uniform(self, low: float, high: float) -> float:
        self.calls.append((low, high))
        return self.factor


# --- RetryPolicy & compute_backoff ---


def test_retry_module_exports_and_policy_defaults():
    assert set(retry.__all__) == {
        'RetryPolicy',
        'parse_retry_after',
        'compute_backoff',
        'is_retryable_model_error',
        'is_retryable_http_status',
        'sleep_with_cancel',
        'asleep_with_cancel',
        'run_with_retry',
        'arun_with_retry',
    }
    policy = RetryPolicy()
    assert policy == RetryPolicy(
        max_retries=3,
        base_delay=0.5,
        max_delay=8.0,
        jitter_ratio=0.25,
        min_remaining_seconds=0.0,
    )
    with pytest.raises(FrozenInstanceError):
        policy.max_retries = 5  # type: ignore[misc]


def test_compute_backoff_exponential_jitter_retry_after_and_remaining():
    no_jitter = RetryPolicy(base_delay=0.5, max_delay=8.0, jitter_ratio=0.0)
    assert [compute_backoff(i, policy=no_jitter) for i in (-1, 0, 1, 2, 3, 4, 5, 200)] == [
        0.5,
        0.5,
        1.0,
        2.0,
        4.0,
        8.0,
        8.0,
        8.0,
    ]

    # Deterministic jitter via injected rng
    jitter_policy = RetryPolicy(base_delay=1.0, max_delay=8.0, jitter_ratio=0.25)
    low_rng = _FixedRng(0.75)
    high_rng = _FixedRng(1.25)
    assert compute_backoff(0, policy=jitter_policy, rng=low_rng) == pytest.approx(0.75)
    assert low_rng.calls == [(0.75, 1.25)]
    assert compute_backoff(1, policy=jitter_policy, rng=high_rng) == pytest.approx(2.5)
    assert high_rng.calls == [(0.75, 1.25)]
    # Even at max_delay, jittered delay never exceeds policy.max_delay
    assert compute_backoff(5, policy=jitter_policy, rng=_FixedRng(1.25)) == pytest.approx(8.0)

    # Randomized jitter stays strictly inside [raw * (1 - j), min(max_delay, raw * (1 + j))]
    seeded = random.Random(42)
    samples = [compute_backoff(1, policy=jitter_policy, rng=seeded) for _ in range(50)]
    assert all(1.5 <= val <= 2.5 for val in samples)
    assert len(set(samples)) > 10

    # Retry-After takes precedence and is capped at max_delay
    assert compute_backoff(0, policy=jitter_policy, retry_after=3.5) == pytest.approx(3.5)
    assert compute_backoff(0, policy=jitter_policy, retry_after=0.0) == pytest.approx(0.0)
    assert compute_backoff(0, policy=jitter_policy, retry_after=30.0) == pytest.approx(8.0)
    # Invalid / negative / non-finite Retry-After falls back to exponential backoff
    for bad_ra in (-1.0, math.nan, math.inf, -math.inf):
        assert compute_backoff(0, policy=no_jitter, retry_after=bad_ra) == pytest.approx(0.5)

    # Remaining deadline caps delay strictly
    assert compute_backoff(2, policy=no_jitter, remaining=1.2) == pytest.approx(1.2)
    assert compute_backoff(0, policy=no_jitter, retry_after=5.0, remaining=1.5) == pytest.approx(1.5)
    assert compute_backoff(0, policy=no_jitter, remaining=0.0) == pytest.approx(0.0)
    assert compute_backoff(0, policy=no_jitter, remaining=-2.0) == pytest.approx(0.0)
    assert compute_backoff(1, policy=no_jitter, remaining=math.inf) == pytest.approx(1.0)


# --- Error & HTTP status classification ---


@pytest.mark.parametrize(
    ('status', 'expected'),
    [
        (200, False),
        (400, False),
        (401, False),
        (403, False),
        (404, False),
        (408, True),
        (413, False),
        (422, False),
        (425, True),
        (429, True),
        (500, True),
        (502, True),
        (503, True),
        (504, True),
        (599, True),
        (600, False),
        (True, False),
    ],
)
def test_is_retryable_http_status(status, expected):
    assert is_retryable_http_status(status) is expected


def test_is_retryable_model_error_classification():
    # Never retry cancellation
    assert is_retryable_model_error(CallCancelled()) is False
    assert is_retryable_model_error(asyncio.CancelledError()) is False

    # Always retry TransportError
    assert is_retryable_model_error(TransportError('MODEL_TIMEOUT')) is True
    assert is_retryable_model_error(TransportError('MODEL_UNAVAILABLE', status=429, retry_after=2.0)) is True
    assert is_retryable_model_error(TransportError('MODEL_UNAVAILABLE', status=503)) is True

    # Forbidden codes are never retried, even if retryable=True
    for code in (
        'MODEL_NOT_CONFIGURED',
        'MODEL_STRUCTURE_UNSUPPORTED',
        'MODEL_CONFIGURATION_CHANGED',
        'INPUT_BUDGET_EXCEEDED',
        'TASK_DEADLINE',
        'TASK_BUDGET_EXHAUSTED',
    ):
        assert is_retryable_model_error(ExecutionError(code, retryable=False)) is False
        assert is_retryable_model_error(ExecutionError(code, retryable=True)) is False

    # Non-retryable ExecutionError -> False
    assert is_retryable_model_error(ExecutionError('MODEL_REQUEST_REJECTED', retryable=False)) is False
    # Retryable HiAgent WorkflowError / ToolError -> True
    assert is_retryable_model_error(ExecutionError('MODEL_REQUEST_REJECTED', retryable=True)) is True

    # MODEL_INVALID_OUTPUT respects include_invalid_output (default True)
    invalid_out = ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
    assert is_retryable_model_error(invalid_out) is True
    assert is_retryable_model_error(invalid_out, include_invalid_output=False) is False
    assert is_retryable_model_error(ExecutionError('MODEL_INVALID_OUTPUT', retryable=False)) is False

    # MODEL_OUTPUT_LIMIT respects include_output_limit (default False)
    output_limit = ExecutionError('MODEL_OUTPUT_LIMIT', retryable=True)
    assert is_retryable_model_error(output_limit) is False
    assert is_retryable_model_error(output_limit, include_output_limit=True) is True
    assert is_retryable_model_error(ExecutionError('MODEL_OUTPUT_LIMIT', retryable=False), include_output_limit=True) is False

    # Unrelated exceptions -> False
    assert is_retryable_model_error(ValueError('bad')) is False


# --- Sleep helpers ---


def test_sleep_with_cancel_sync():
    ev = threading.Event()
    assert sleep_with_cancel(0.0, ev) is False
    assert sleep_with_cancel(0.005, None) is False

    ev.set()
    t0 = time.monotonic()
    assert sleep_with_cancel(5.0, ev) is True
    assert time.monotonic() - t0 < 0.2

    ev2 = threading.Event()
    timer = threading.Timer(0.03, ev2.set)
    timer.start()
    try:
        t0 = time.monotonic()
        assert sleep_with_cancel(5.0, ev2) is True
        assert time.monotonic() - t0 < 0.5
    finally:
        timer.cancel()


def test_asleep_with_cancel_asyncio_and_threading_events():
    async def run() -> None:
        assert await asleep_with_cancel(0.0, None) is False
        assert await asleep_with_cancel(0.005, None) is False

        # asyncio.Event pre-set
        ae = asyncio.Event()
        ae.set()
        t0 = time.monotonic()
        assert await asleep_with_cancel(5.0, ae) is True
        assert time.monotonic() - t0 < 0.2

        # asyncio.Event triggered concurrently
        ae2 = asyncio.Event()

        async def trigger_ae() -> None:
            await asyncio.sleep(0.03)
            ae2.set()

        task = asyncio.create_task(trigger_ae())
        t0 = time.monotonic()
        assert await asleep_with_cancel(5.0, ae2) is True
        assert time.monotonic() - t0 < 0.5
        await task

        # asyncio.Event uncancelled finishes normally
        ae3 = asyncio.Event()
        assert await asleep_with_cancel(0.01, ae3) is False

        # threading.Event triggered from another thread
        te = threading.Event()
        timer = threading.Timer(0.03, te.set)
        timer.start()
        try:
            t0 = time.monotonic()
            assert await asleep_with_cancel(5.0, te) is True
            assert time.monotonic() - t0 < 0.5
        finally:
            timer.cancel()

        # threading.Event uncancelled finishes normally
        te2 = threading.Event()
        assert await asleep_with_cancel(0.01, te2) is False

    asyncio.run(run())


# --- run_with_retry (sync) ---


def test_run_with_retry_success_exhaustion_and_fail_fast():
    policy = RetryPolicy(max_retries=3, base_delay=0.005, max_delay=0.05, jitter_ratio=0.0)
    calls = 0
    retries: list[tuple[int, float, str]] = []

    def flaky():
        nonlocal calls
        calls += 1
        if calls < 3:
            raise TransportError('MODEL_UNAVAILABLE', status=503)
        return 'ok'

    result = run_with_retry(
        flaky,
        policy=policy,
        is_retryable=is_retryable_model_error,
        on_retry=lambda n, d, e: retries.append((n, d, getattr(e, 'code', ''))),
    )
    assert result == 'ok'
    assert calls == 3
    assert retries == [
        (1, pytest.approx(0.005), 'MODEL_UNAVAILABLE'),
        (2, pytest.approx(0.01), 'MODEL_UNAVAILABLE'),
    ]

    # Exhausts max_retries=3 -> 4 total attempts, raises last error
    fail_calls = 0
    fail_retries: list[int] = []

    def always_fail():
        nonlocal fail_calls
        fail_calls += 1
        raise TransportError('MODEL_TIMEOUT')

    with pytest.raises(TransportError, match='MODEL_TIMEOUT'):
        run_with_retry(
            always_fail,
            policy=policy,
            is_retryable=is_retryable_model_error,
            on_retry=lambda n, _d, _e: fail_retries.append(n),
        )
    assert fail_calls == 4
    assert fail_retries == [1, 2, 3]

    # Non-retryable error fails fast on attempt 1
    non_retry_calls = 0

    def bad_request():
        nonlocal non_retry_calls
        non_retry_calls += 1
        raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')

    with pytest.raises(ExecutionError, match='MODEL_STRUCTURE_UNSUPPORTED'):
        run_with_retry(bad_request, policy=policy, is_retryable=is_retryable_model_error)
    assert non_retry_calls == 1

    # max_retries=0 executes once and never retries
    zero_calls = 0

    def fail_once():
        nonlocal zero_calls
        zero_calls += 1
        raise TransportError('MODEL_TIMEOUT')

    with pytest.raises(TransportError):
        run_with_retry(fail_once, policy=RetryPolicy(max_retries=0), is_retryable=is_retryable_model_error)
    assert zero_calls == 1


def test_run_with_retry_deadline_retry_after_and_cancel():
    # min_remaining_seconds aborts immediately without sleeping
    policy = RetryPolicy(max_retries=3, base_delay=1.0, max_delay=8.0, jitter_ratio=0.0, min_remaining_seconds=2.0)
    calls = 0
    retries: list[float] = []

    def fail_transport():
        nonlocal calls
        calls += 1
        raise TransportError('MODEL_TIMEOUT')

    with pytest.raises(TransportError):
        run_with_retry(
            fail_transport,
            policy=policy,
            is_retryable=is_retryable_model_error,
            remaining_fn=lambda: 1.5,
            on_retry=lambda _n, d, _e: retries.append(d),
        )
    assert calls == 1
    assert retries == []

    # Retry-After + remaining cap
    delays: list[float] = []
    attempt_count = 0

    def retry_after_then_ok():
        nonlocal attempt_count
        attempt_count += 1
        if attempt_count == 1:
            raise TransportError('MODEL_UNAVAILABLE', status=429, retry_after=0.02)
        return 'done'

    res = run_with_retry(
        retry_after_then_ok,
        policy=RetryPolicy(max_retries=2, base_delay=5.0, max_delay=8.0, jitter_ratio=0.0),
        is_retryable=is_retryable_model_error,
        remaining_fn=lambda: 0.01,
        on_retry=lambda _n, d, _e: delays.append(d),
    )
    assert res == 'done'
    assert delays == [pytest.approx(0.01)]

    # Custom get_retry_after overrides TransportError.retry_after
    custom_delays: list[float] = []
    attempt_count = 0
    res2 = run_with_retry(
        retry_after_then_ok,
        policy=RetryPolicy(max_retries=2, base_delay=5.0, max_delay=8.0, jitter_ratio=0.0),
        is_retryable=is_retryable_model_error,
        get_retry_after=lambda _exc: 0.005,
        on_retry=lambda _n, d, _e: custom_delays.append(d),
    )
    assert res2 == 'done'
    assert custom_delays == [pytest.approx(0.005)]

    # Pre-cancelled event aborts before calling fn
    ev = threading.Event()
    ev.set()
    called = False

    def never_called():
        nonlocal called
        called = True
        return 'nope'

    with pytest.raises(CallCancelled):
        run_with_retry(never_called, policy=RetryPolicy(max_retries=2), is_retryable=lambda _e: True, cancel_event=ev)
    assert called is False

    # Cancel during backoff sleep triggers custom on_cancel exception promptly
    ev_sleep = threading.Event()
    timer = threading.Timer(0.03, ev_sleep.set)
    timer.start()
    try:
        t0 = time.monotonic()

        def raise_custom():
            raise _CustomCancelError('preempted')

        with pytest.raises(_CustomCancelError, match='preempted'):
            run_with_retry(
                lambda: (_ for _ in ()).throw(TransportError('MODEL_TIMEOUT')),
                policy=RetryPolicy(max_retries=2, base_delay=5.0, jitter_ratio=0.0),
                is_retryable=is_retryable_model_error,
                cancel_event=ev_sleep,
                on_cancel=raise_custom,
            )
        assert time.monotonic() - t0 < 0.5
    finally:
        timer.cancel()

    # CallCancelled raised inside fn is never retried even if is_retryable returns True
    cancel_calls = 0

    def raise_cancelled():
        nonlocal cancel_calls
        cancel_calls += 1
        raise CallCancelled('aborted')

    with pytest.raises(CallCancelled, match='aborted'):
        run_with_retry(raise_cancelled, policy=RetryPolicy(max_retries=3), is_retryable=lambda _e: True)
    assert cancel_calls == 1


# --- arun_with_retry (async) ---


def test_arun_with_retry_behavior():
    async def run() -> None:
        policy = RetryPolicy(max_retries=3, base_delay=0.005, max_delay=0.05, jitter_ratio=0.0)
        calls = 0
        retries: list[tuple[int, float]] = []

        async def flaky():
            nonlocal calls
            calls += 1
            if calls < 3:
                raise ExecutionError('MODEL_REQUEST_REJECTED', retryable=True)
            return 'async-ok'

        async def on_retry_async(n: int, delay: float, _exc: Exception) -> None:
            retries.append((n, delay))

        res = await arun_with_retry(
            flaky,
            policy=policy,
            is_retryable=is_retryable_model_error,
            on_retry=on_retry_async,
        )
        assert res == 'async-ok'
        assert calls == 3
        assert retries == [(1, pytest.approx(0.005)), (2, pytest.approx(0.01))]

        # Remaining <= min_remaining_seconds aborts immediately
        low_calls = 0

        async def always_timeout():
            nonlocal low_calls
            low_calls += 1
            raise TransportError('MODEL_TIMEOUT')

        with pytest.raises(TransportError):
            await arun_with_retry(
                always_timeout,
                policy=RetryPolicy(max_retries=3, base_delay=1.0, min_remaining_seconds=3.0),
                is_retryable=is_retryable_model_error,
                remaining_fn=lambda: 2.5,
            )
        assert low_calls == 1

        # Cancel mid-backoff via asyncio.Event
        ae = asyncio.Event()
        cancel_log: list[str] = []

        async def trigger() -> None:
            await asyncio.sleep(0.03)
            ae.set()

        async def on_cancel_async() -> None:
            cancel_log.append('cancelled')

        task = asyncio.create_task(trigger())
        t0 = time.monotonic()
        with pytest.raises(CallCancelled):
            await arun_with_retry(
                always_timeout,
                policy=RetryPolicy(max_retries=2, base_delay=5.0, jitter_ratio=0.0),
                is_retryable=is_retryable_model_error,
                cancel_event=ae,
                on_cancel=on_cancel_async,
            )
        assert time.monotonic() - t0 < 0.5
        assert cancel_log == ['cancelled']
        await task

        # asyncio.CancelledError propagates directly without retry
        cancelled_calls = 0

        async def raise_asyncio_cancel():
            nonlocal cancelled_calls
            cancelled_calls += 1
            raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await arun_with_retry(
                raise_asyncio_cancel,
                policy=RetryPolicy(max_retries=3),
                is_retryable=lambda _e: True,
            )
        assert cancelled_calls == 1

    asyncio.run(run())


# --- LONG_BLOB & numpy ---


def test_long_blob_ddl_across_dialects_and_numpy_roundtrip():
    assert 'LONG_BLOB' in db_compat.__all__

    assert LONG_BLOB.compile(dialect=mysql_dialect.dialect()) == 'MEDIUMBLOB'
    assert LONG_BLOB.compile(dialect=pg_dialect.dialect()) == 'BYTEA'
    assert LONG_BLOB.compile(dialect=sqlite_dialect.dialect()) == 'BLOB'

    meta = MetaData()
    tbl = Table(
        'vec_items',
        meta,
        Column('id', String(32), primary_key=True),
        Column('embedding_blob', LONG_BLOB, nullable=True),
    )
    mysql_ddl = str(CreateTable(tbl).compile(dialect=mysql_dialect.dialect()))
    pg_ddl = str(CreateTable(tbl).compile(dialect=pg_dialect.dialect()))
    sqlite_ddl = str(CreateTable(tbl).compile(dialect=sqlite_dialect.dialect()))
    assert 'embedding_blob MEDIUMBLOB' in mysql_ddl
    assert 'embedding_blob BYTEA' in pg_ddl
    assert 'embedding_blob BLOB' in sqlite_ddl

    vec = np.asarray([0.25, -0.5, 1.0, 0.125], dtype='<f4')
    eng = create_engine('sqlite:///:memory:')
    try:
        meta.create_all(eng)
        with eng.begin() as conn:
            conn.execute(tbl.insert().values(id='v1', embedding_blob=vec.tobytes()))
            raw = conn.execute(select(tbl.c.embedding_blob).where(tbl.c.id == 'v1')).scalar_one()
        restored = np.frombuffer(raw, dtype='<f4')
        assert np.allclose(restored, vec)
    finally:
        eng.dispose()


# --- Settings & YAML config extensions ---


def test_v120_config_defaults_bounds_and_yaml_loading(tmp_path, monkeypatch):
    monkeypatch.delenv('CONFIG_FILE', raising=False)
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)

    defaults = Settings(_env_file=None)
    assert defaults.v08_main_final_reruns == 1
    assert defaults.v08_main_final_rerun_delay_seconds == 5
    assert defaults.qa_model_retries == 3
    assert defaults.qa_embedding_retries == 3
    assert defaults.qa_embedding_ca_file == ''
    assert defaults.qa_rerank_retries == 3
    assert defaults.qa_rerank_ca_file == ''
    assert defaults.risk_interpretation_model_retries == 3
    assert defaults.risk_interpretation_validation_retries == 3

    # Upper/lower bounds enforcement
    assert Settings(_env_file=None, risk_interpretation_validation_retries=5).risk_interpretation_validation_retries == 5
    for invalid_kwargs in (
        {'v08_main_final_reruns': -1},
        {'v08_main_final_reruns': 4},
        {'v08_main_final_rerun_delay_seconds': -0.1},
        {'v08_main_final_rerun_delay_seconds': 121},
        {'qa_model_retries': 6},
        {'qa_embedding_retries': -1},
        {'qa_embedding_retries': 6},
        {'qa_rerank_retries': 6},
        {'risk_interpretation_model_retries': 6},
        {'risk_interpretation_validation_retries': 6},
    ):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **invalid_kwargs)

    # Custom YAML mapping covers all new fields
    cfg_path = tmp_path / 'v120.yaml'
    cfg_path.write_text(
        yaml.safe_dump(
            {
                'sop': {
                    'main_final_reruns': 2,
                    'main_final_rerun_delay_seconds': 12.5,
                },
                'qa': {
                    'model_retries': 4,
                    'embedding': {
                        'retries': 2,
                        'ca_file': '/etc/ssl/embed-ca.pem',
                    },
                    'rerank': {
                        'retries': 1,
                        'ca_file': '/etc/ssl/rerank-ca.pem',
                    },
                },
                'risk_interpretation': {
                    'model_retries': 2,
                    'validation_retries': 4,
                },
            }
        ),
        encoding='utf-8',
    )
    loaded = Settings(_env_file=None, config_file=cfg_path)
    assert loaded.v08_main_final_reruns == 2
    assert loaded.v08_main_final_rerun_delay_seconds == 12.5
    assert loaded.qa_model_retries == 4
    assert loaded.qa_embedding_retries == 2
    assert loaded.qa_embedding_ca_file == '/etc/ssl/embed-ca.pem'
    assert loaded.qa_rerank_retries == 1
    assert loaded.qa_rerank_ca_file == '/etc/ssl/rerank-ca.pem'
    assert loaded.risk_interpretation_model_retries == 2
    assert loaded.risk_interpretation_validation_retries == 4

    # Both shipped YAML templates load cleanly with expected v1.2.0 values
    example = Settings(_env_file=None, config_file=REPO_ROOT / 'config.example.yaml')
    assert example.v08_main_final_reruns == 1
    assert example.v08_main_final_rerun_delay_seconds == 5
    assert example.qa_model_retries == 3
    assert example.qa_embedding_retries == 3
    assert example.qa_embedding_ca_file == ''
    assert example.qa_rerank_retries == 3
    assert example.qa_rerank_ca_file == ''
    assert example.risk_interpretation_model_retries == 3
    assert example.risk_interpretation_validation_retries == 3

    prod = Settings(_env_file=None, config_file=REPO_ROOT / 'deploy' / 'intranet' / 'config.prod.yaml')
    assert prod.v07_model_retries == 3
    assert prod.v08_main_final_reruns == 1
    assert prod.v08_main_final_rerun_delay_seconds == 5
    assert prod.qa_model_retries == 3
    assert prod.qa_embedding_retries == 3
    assert prod.qa_embedding_ca_file == ''
    assert prod.qa_rerank_retries == 3
    assert prod.qa_rerank_ca_file == ''
    assert prod.risk_interpretation_model_retries == 3
    assert prod.risk_interpretation_validation_retries == 3


# --- HiAgent YAML node retries ---


def test_hiagent_dsl_yaml_retries_set_to_zero():
    dsl_path = REPO_ROOT / 'docs' / '生产HiAgentDSL' / '南航航前协作.yaml'
    doc = yaml.safe_load(dsl_path.read_text(encoding='utf-8'))
    llm_nodes = [node['Configs']['LLM'] for node in doc['Nodes'] if node['Type'] == 'LLM']
    assert len(llm_nodes) == 1
    llm_cfg = llm_nodes[0]
    assert llm_cfg['Retries'] == 0
    assert llm_cfg['OutputFormat'] == 'json'
    assert llm_cfg['MaxTokens'] == 16384
    assert 'TopP' not in llm_cfg
    assert 'ModelFeatureList' not in llm_cfg
