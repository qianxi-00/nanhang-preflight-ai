"""Comprehensive tests for v2.0.2 Platform, HiAgent, Risk, Config, Logging, DB Compat, and Intranet Deploy (P1-P10)."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import random
import re
import shlex
import shutil
import subprocess
from types import SimpleNamespace
from typing import Literal
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import httpx
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError, create_model
import pytest
from sqlalchemy import Column, MetaData, String, Table
from sqlalchemy.dialects import mysql as mysql_dialect
from sqlalchemy.dialects import postgresql as pg_dialect
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.exc import OperationalError
from sqlalchemy.schema import CreateTable
import yaml

from preflight_ai.app.risk_api import create_risk_app
from preflight_ai.contracts.risk_interpretation import RiskInterpretRequest
from preflight_ai.modules.risk_interpretation.service import RiskInterpretationService, RiskServiceError
from preflight_ai.platform.config import Settings
from preflight_ai.platform.db_compat import EPOCH_FLOAT, LONG_TEXT, schema_lock
from preflight_ai.platform.hiagent_model import (
    HiAgentStructuredModel,
    HiAgentWorkflowClient,
    _detect_error_code,
    _scan_json_objects,
    _transient_wait_delay,
    _validate_output,
    track_hiagent_request,
)
from preflight_ai.platform.logging_setup import redact_secrets, sanitize_log_value
from preflight_ai.platform.sop_v07_model import ExecutionError, ProbeResult, TransportError
from test_risk_interpretation_module import _sample_request_dict, _settings as risk_settings, _valid_output


REPO_ROOT = Path(__file__).resolve().parents[1]
Choice = create_model('Choice', decision=(Literal['retain', 'revoke'], ...))


class _OuterSchema(BaseModel):
    model_config = ConfigDict(extra='forbid')
    items: list[dict]
    summary: str


def _find_bash() -> str | None:
    git_bash = Path(r'C:\Program Files\Git\bin\bash.exe')
    if git_bash.is_file():
        return str(git_bash)
    candidate = shutil.which('bash')
    if candidate:
        probe = subprocess.run([candidate, '-c', 'echo ok'], capture_output=True, text=True)
        if probe.returncode == 0 and probe.stdout.strip() == 'ok':
            return candidate
    return None


def _hi_settings(**overrides) -> Settings:
    base = {
        '_env_file': None,
        'model_backend': 'hiagent_workflow',
        'hiagent_base_url': 'https://hiagent.example.test',
        'hiagent_api_key': 'hi-test-key',
        'hiagent_user_id': 'nanhang-preflight-ai',
        'hiagent_transport_mode': 'async',
        'hiagent_prefer_sync_capabilities': ('risk_interpretation', 'minutes_route', 'qa'),
        'hiagent_poll_interval_seconds': 0.01,
        'hiagent_poll_initial_interval_seconds': 0.0,
        'hiagent_poll_max_interval_seconds': 0.05,
    }
    return Settings(**(base | overrides))


# ── Cross-worker Config Wiring ───────────────────────────────────────────────


def test_v202_new_config_keys_defaults_yaml_env_and_validation(tmp_path, monkeypatch):
    for key in ('MINUTES_MAX_CALLS', 'SOP_MAX_TASK_CALLS_CAP', 'QA_LEGACY_CUTOVER', 'QA_SYNONYMS', 'CONFIG_FILE'):
        monkeypatch.delenv(key, raising=False)

    # 1. Defaults without YAML
    defaults = Settings(_env_file=None)
    assert defaults.minutes_max_calls == 40
    assert defaults.sop_max_task_calls_cap == 400
    assert defaults.qa_legacy_cutover is False
    assert defaults.qa_synonyms == {}

    # 2. Existing config without the 4 new keys still loads cleanly with defaults
    legacy_cfg = tmp_path / 'legacy.yaml'
    legacy_cfg.write_text(yaml.safe_dump({'sop': {'group_max_points': 8}, 'minutes': {'deadline_seconds': 600}}), encoding='utf-8')
    s_legacy = Settings(_env_file=None, config_file=legacy_cfg)
    assert (s_legacy.minutes_max_calls, s_legacy.sop_max_task_calls_cap, s_legacy.qa_legacy_cutover, s_legacy.qa_synonyms) == (
        40, 400, False, {},
    )

    # 3. YAML mapping of all 4 new keys + null synonyms allowed
    cfg = tmp_path / 'v202.yaml'
    cfg.write_text(
        yaml.safe_dump(
            {
                'sop': {'max_task_calls_cap': 520},
                'minutes': {'max_calls': 35},
                'qa': {
                    'legacy_cutover': True,
                    'synonyms': {
                        '充电宝': ['移动电源', '锂电池移动电源'],
                        '灭火瓶': ['灭火器', '  '],
                    },
                },
            },
            allow_unicode=True,
        ),
        encoding='utf-8',
    )
    s_yaml = Settings(_env_file=None, config_file=cfg)
    assert s_yaml.sop_max_task_calls_cap == 520
    assert s_yaml.minutes_max_calls == 35
    assert s_yaml.qa_legacy_cutover is True
    assert s_yaml.qa_synonyms == {'充电宝': ['移动电源', '锂电池移动电源'], '灭火瓶': ['灭火器']}

    # Blank numeric env falls back to YAML
    monkeypatch.setenv('MINUTES_MAX_CALLS', '')
    monkeypatch.setenv('SOP_MAX_TASK_CALLS_CAP', '   ')
    s_blank = Settings(_env_file=None, config_file=cfg)
    assert (s_blank.minutes_max_calls, s_blank.sop_max_task_calls_cap) == (35, 520)

    # 4. Null synonyms -> {}
    null_cfg = tmp_path / 'null-syn.yaml'
    null_cfg.write_text(yaml.safe_dump({'qa': {'synonyms': None}}), encoding='utf-8')
    assert Settings(_env_file=None, config_file=null_cfg).qa_synonyms == {}

    # 5. Invalid qa.synonyms & numeric bounds rejected
    for bad in (['list'], 'str', {'充电宝': 'not-a-list'}, {'充电宝': [123]}, {123: ['x']}, {'  ': ['x']}):
        bad_cfg = tmp_path / 'bad-syn.yaml'
        bad_cfg.write_text(yaml.safe_dump({'qa': {'synonyms': bad}}), encoding='utf-8')
        with pytest.raises(ValueError, match=r'qa\.synonyms'):
            Settings(_env_file=None, config_file=bad_cfg)

    with pytest.raises(ValidationError):
        Settings(_env_file=None, minutes_max_calls=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, sop_max_task_calls_cap=0)

    # 6. Repo templates config.example.yaml & deploy/intranet/config.prod.yaml load cleanly and preserve prod invariants
    for cfg_path in (REPO_ROOT / 'config.example.yaml', REPO_ROOT / 'deploy' / 'intranet' / 'config.prod.yaml'):
        loaded = Settings(_env_file=None, config_file=cfg_path)
        assert loaded.minutes_max_calls == 40
        assert loaded.sop_max_task_calls_cap == 400
        assert loaded.qa_legacy_cutover is False
        assert loaded.qa_synonyms == {}
        assert loaded.qa_chunk_max_chars == 600
        assert loaded.sop_group_max_points == 8
        assert loaded.sop_final_group_max_points == 8
        assert loaded.v07_model_output_tokens == 16384
        assert loaded.qa_embedding_base_url == ''
        assert loaded.qa_rerank_base_url == ''
        for cap in ('sop_live_review', 'sop_review', 'sop_final_review', 'minutes_route', 'minutes_compose', 'qa', 'risk_interpretation'):
            assert loaded.capability_route(cap).thinking == 'disabled'


def test_v202_cross_module_config_wiring_end_to_end(tmp_path):
    """Verify v2.0.2 YAML Settings wire end-to-end into SOP queue, Minutes budget, QA TurnStore, and QA Knowledge."""
    from preflight_ai.app.qa_services import create_api_services
    from preflight_ai.app.qa_worker import _stores as qa_worker_stores
    from preflight_ai.app.v07_worker import _derive_runtime
    from preflight_ai.modules.meeting_minutes.v07 import _resolve_soft_budget
    from preflight_ai.modules.qa.knowledge import Knowledge
    from preflight_ai.modules.sop_review.v07_queue import Queue
    from preflight_ai.platform.sop_v07_runtime import TaskRuntime

    db_url = f'sqlite:///{(tmp_path / "wiring.db").as_posix()}'
    cfg = tmp_path / 'wiring.yaml'
    cfg.write_text(
        yaml.safe_dump(
            {
                'sop': {'max_task_calls_cap': 250},
                'minutes': {'max_calls': 28},
                'qa': {
                    'legacy_cutover': True,
                    'synonyms': {'客舱氧瓶': ['便携式氧气瓶']},
                },
            },
            allow_unicode=True,
        ),
        encoding='utf-8',
    )
    settings = Settings(_env_file=None, config_file=cfg, database_url=db_url, qa_database_url=db_url)

    # 1) SOP dynamic call cap wired into Queue._plan()
    queue = Queue(SimpleNamespace(store=None, settings=settings))
    big_rules = [{'id': f'r{i}', 'recognitionPoints': [{'name': f'p{j}'} for j in range(10)]} for i in range(10)]
    meeting = {
        'snapshot_id': 'snap-1',
        'rules': big_rules,
        'state': {
            'main': {'latest': None, 'reviewed': 0, 'sealed': 10},
            'supplement': {'latest': None, 'reviewed': 0, 'sealed': 0},
            'main_baseline': None,
            'operations': {'minutes': {'params': {}}},
        },
    }
    plan = queue._plan(meeting, {'kind': 'review', 'phase': 'main', 'phase_final': True, 'target': 10})
    assert plan['limits']['calls'] == 250

    # 2) minutes.max_calls wired into TaskRuntime -> _derive_runtime -> meeting_minutes._resolve_soft_budget
    claim = {
        'clock_monotonic': 100.0,
        'started_at': 100.0,
        'claimed_at': 100.0,
        'plan': {'deadline_seconds': 600, 'limits': {'calls': 250, 'retries': 1, 'timeout': 30, 'context': 8000, 'output': 1000}},
    }
    rt = TaskRuntime(None, claim, None, None, minutes_soft_budget=settings.minutes_max_calls)
    derived = _derive_runtime(rt, None)
    assert derived.minutes_soft_budget == 28
    assert _resolve_soft_budget(derived).limit == 28

    # 3) qa.legacy_cutover wired into both qa_services and qa_worker TurnStore
    turns_api, _sync_api, close_api = create_api_services(settings, schema_checker=lambda *a, **kw: None)
    try:
        assert turns_api.store.legacy_cutover is True
    finally:
        close_api()
    w_turn, w_index = qa_worker_stores(settings)
    try:
        assert w_turn.legacy_cutover is True
        # 4) qa.synonyms wired into Knowledge synonym expansion
        knowledge = Knowledge(w_index, provider=None, parser=None, synonyms=settings.qa_synonyms)
        assert '便携式氧气瓶' in knowledge.synonyms.get('客舱氧瓶', ())
        assert '客舱氧瓶' in knowledge.synonyms.get('便携式氧气瓶', ())
    finally:
        w_index.close()
        w_turn.close()


# ── P1: HiAgent 504 single fallback, sync timeout non-duplication, risk cap ──


def test_p1_hiagent_504_fallback_at_most_once_and_sync_read_timeout_no_loop(monkeypatch):
    # 1. Explicit allow_sync_fallback=False blocks 504->async fallback
    paths_no_fb: list[str] = []

    def always_504(req: httpx.Request) -> httpx.Response:
        paths_no_fb.append(req.url.path)
        return httpx.Response(504, json={'message': 'gateway timeout'})

    client = HiAgentWorkflowClient(_hi_settings(), http_client=httpx.Client(transport=httpx.MockTransport(always_504)))
    try:
        with pytest.raises(TransportError) as err:
            client.run('sys', '{}', timeout=10, output_tokens=256, capability='risk_interpretation', allow_sync_fallback=False)
        assert err.value.code == 'MODEL_TIMEOUT'
        assert err.value.status == 504
        assert paths_no_fb == ['/api/proxy/api/v1/sync_run_app_workflow']
    finally:
        client.close()

    # 2. Within track_hiagent_request(), 504 fallback happens AT MOST ONCE and counts both submissions
    paths_tracked: list[str] = []

    def sync_504_async_503(req: httpx.Request) -> httpx.Response:
        paths_tracked.append(req.url.path)
        if req.url.path.endswith('/sync_run_app_workflow'):
            return httpx.Response(504, json={'message': 'gateway timeout'})
        return httpx.Response(503, json={'error_code': 'LLMUnavailableError'})

    client2 = HiAgentWorkflowClient(_hi_settings(), http_client=httpx.Client(transport=httpx.MockTransport(sync_504_async_503)))
    try:
        with track_hiagent_request() as tracker:
            with pytest.raises(TransportError) as err1:
                client2.run('sys', '{}', timeout=10, output_tokens=256, capability='risk_interpretation')
            assert getattr(err1.value, 'hiagent_submissions', None) == 2
            assert getattr(err1.value, 'hiagent_sync_504_fallback', None) is True
            assert tracker == {'submissions': 2, 'sync_504_fallback_used': True}

            # Second attempt within same logical request skips /sync_run_app_workflow and goes straight to async
            with pytest.raises(TransportError) as err2:
                client2.run('sys', '{}', timeout=10, output_tokens=256, capability='risk_interpretation')
            assert getattr(err2.value, 'hiagent_submissions', None) == 1
            assert tracker['submissions'] == 3
    finally:
        client2.close()
    assert paths_tracked == [
        '/api/proxy/api/v1/sync_run_app_workflow',
        '/api/proxy/api/v1/run_app_workflow',
        '/api/proxy/api/v1/run_app_workflow',
    ]

    # 3. Same-key retry on HiAgentStructuredModel (e.g. TaskRuntime retry) also performs 504 fallback at most once
    paths_model: list[str] = []
    attempt_async = [0]

    def sync_504_then_async_recover(req: httpx.Request) -> httpx.Response:
        paths_model.append(req.url.path)
        if req.url.path.endswith('/sync_run_app_workflow'):
            return httpx.Response(504, json={'message': 'gateway timeout'})
        if req.url.path.endswith('/run_app_workflow'):
            attempt_async[0] += 1
            if attempt_async[0] == 1:
                return httpx.Response(503, json={'error_code': 'LLMUnavailableError'})
            return httpx.Response(200, json={'runId': 'async-ok'})
        return httpx.Response(200, json={'runId': 'async-ok', 'status': 'success', 'output': '{"decision":"retain"}'})

    model = HiAgentStructuredModel(_hi_settings(), http_client=httpx.Client(transport=httpx.MockTransport(sync_504_then_async_recover)))
    try:
        with pytest.raises(TransportError):
            model('same-task-key', '判断', {}, Choice, timeout=10, output_tokens=256, capability='minutes_route')
        res = model('same-task-key', '判断', {}, Choice, timeout=10, output_tokens=256, capability='minutes_route')
        assert res.decision == 'retain'
    finally:
        model.close()
    assert paths_model.count('/api/proxy/api/v1/sync_run_app_workflow') == 1
    assert paths_model.count('/api/proxy/api/v1/run_app_workflow') == 2

    # 4. Sync read timeout raises NON-RETRYABLE ExecutionError('MODEL_TIMEOUT', retryable=False), NOT TransportError
    sync_timeout_calls = [0]

    def read_timeout_handler(_req: httpx.Request) -> httpx.Response:
        sync_timeout_calls[0] += 1
        raise httpx.ReadTimeout('upstream read timed out')

    client_to = HiAgentWorkflowClient(
        _hi_settings(hiagent_transport_mode='sync'),
        http_client=httpx.Client(transport=httpx.MockTransport(read_timeout_handler)),
    )
    try:
        with pytest.raises(ExecutionError) as err_to:
            client_to.run('sys', '{}', timeout=10, output_tokens=256, capability='risk_interpretation')
        assert err_to.value.code == 'MODEL_TIMEOUT'
        assert err_to.value.retryable is False
        assert not isinstance(err_to.value, TransportError)
        assert sync_timeout_calls[0] == 1
    finally:
        client_to.close()

    # ConnectTimeout never sent request -> remains retryable TransportError
    client_ct = HiAgentWorkflowClient(
        _hi_settings(hiagent_transport_mode='sync'),
        http_client=httpx.Client(transport=httpx.MockTransport(lambda _r: (_ for _ in ()).throw(httpx.ConnectTimeout('conn timeout')))),
    )
    try:
        with pytest.raises(TransportError) as err_ct:
            client_ct.run('sys', '{}', timeout=10, output_tokens=256, capability='risk_interpretation')
        assert err_ct.value.code == 'MODEL_TIMEOUT'
        assert err_ct.value.retryable is True
    finally:
        client_ct.close()


def test_p1_risk_service_caps_total_upstream_submissions_on_504_fallback_and_sync_timeout(monkeypatch):
    async def fast_sleep(_delay: float, _cancel=None) -> bool:
        return False

    monkeypatch.setattr('preflight_ai.platform.retry.asleep_with_cancel', fast_sleep)
    monkeypatch.setattr('preflight_ai.modules.risk_interpretation.service.asleep_with_cancel', fast_sleep)

    req = RiskInterpretRequest.model_validate(_sample_request_dict(with_knowledge=False))

    # 1. Sync 504 -> async fallback 503 storm: total upstream submissions strictly <= 4 (NOT 8!) and only 1 sync call
    paths: list[str] = []

    async def storm_handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith('/sync_run_app_workflow'):
            return httpx.Response(504, json={'message': 'gateway timeout'})
        return httpx.Response(503, json={'error_code': 'LLMUnavailableError'})

    hi_cfg = _hi_settings(
        risk_interpretation_enabled=True,
        risk_interpretation_timeout_seconds=30,
        risk_interpretation_model_retries=3,
        risk_interpretation_validation_retries=3,
        risk_interpretation_record_history=False,
    )
    amodel = HiAgentStructuredModel(hi_cfg, async_http_client=httpx.AsyncClient(transport=httpx.MockTransport(storm_handler)))
    svc = RiskInterpretationService(hi_cfg, model=amodel)
    try:
        with pytest.raises(RiskServiceError) as err:
            asyncio.run(svc.interpret(req))
        assert (err.value.status, err.value.code) == (502, 'MODEL_CALL_FAILED')
    finally:
        asyncio.run(amodel.aclose())

    assert len(paths) <= 4
    assert paths.count('/api/proxy/api/v1/sync_run_app_workflow') == 1
    assert paths == [
        '/api/proxy/api/v1/sync_run_app_workflow',
        '/api/proxy/api/v1/run_app_workflow',
        '/api/proxy/api/v1/run_app_workflow',
        '/api/proxy/api/v1/run_app_workflow',
    ]

    # 2. Sync httpx.ReadTimeout: NO retry loop (1 upstream submission), cleanly maps to 504 MODEL_TIMEOUT
    timeout_paths: list[str] = []

    async def read_timeout_async(request: httpx.Request) -> httpx.Response:
        timeout_paths.append(request.url.path)
        raise httpx.ReadTimeout('sync read timeout')

    amodel_to = HiAgentStructuredModel(hi_cfg, async_http_client=httpx.AsyncClient(transport=httpx.MockTransport(read_timeout_async)))
    svc_to = RiskInterpretationService(hi_cfg, model=amodel_to)
    try:
        with pytest.raises(RiskServiceError) as err_to:
            asyncio.run(svc_to.interpret(req))
        assert (err_to.value.status, err_to.value.code) == (504, 'MODEL_TIMEOUT')
    finally:
        asyncio.run(amodel_to.aclose())
    assert timeout_paths == ['/api/proxy/api/v1/sync_run_app_workflow']


# ── P2: 4xx non-retryable, structured error_code only, polling 404 max 1 retry


@pytest.mark.parametrize('status_code', [400, 401, 403, 404, 413, 415, 422])
@pytest.mark.parametrize('error_code', ['InternalError', 'WorkflowError', 'ToolError', 'LLMError', 'LLMRateLimitError', 'LLMOutputLimitError'])
def test_p2_non_transient_4xx_always_non_retryable_even_with_transient_error_code(status_code, error_code):
    resp = httpx.Response(status_code, json={'error_code': error_code, 'message': 'client error'})
    client = HiAgentWorkflowClient(
        _hi_settings(hiagent_transport_mode='sync'),
        http_client=httpx.Client(transport=httpx.MockTransport(lambda _r: resp)),
    )
    try:
        with pytest.raises(ExecutionError) as caught:
            client.run('sys', '{}', timeout=5, output_tokens=256)
        assert caught.value.retryable is False
        assert not isinstance(caught.value, TransportError)
    finally:
        client.close()


@pytest.mark.parametrize('status_code', [408, 425, 429])
def test_p2_transient_408_425_429_remain_retryable_transport_errors(status_code):
    resp = httpx.Response(status_code, json={'message': 'retry later'})
    client = HiAgentWorkflowClient(
        _hi_settings(hiagent_transport_mode='sync'),
        http_client=httpx.Client(transport=httpx.MockTransport(lambda _r: resp)),
    )
    try:
        with pytest.raises(TransportError) as caught:
            client.run('sys', '{}', timeout=5, output_tokens=256)
        assert caught.value.retryable is True
        assert caught.value.status == status_code
    finally:
        client.close()


def test_p2_error_code_detection_strictly_structured_no_message_substring_scanning():
    # Free-text message / msg containing known error code substrings MUST NOT match
    assert _detect_error_code({'message': 'WorkflowError occurred in user prompt'}) is None
    assert _detect_error_code({'msg': 'ToolError and InternalError and LLMError mentioned'}) is None
    assert _detect_error_code({'error': {'message': 'See LLMOutputLimitError docs'}}) is None
    assert _detect_error_code({'nodes': {'n1': {'message': 'InternalError text'}}}) is None
    assert _detect_error_code({'error_code': 'custom_WorkflowError_wrapper'}) is None

    # Exact structured fields DO match
    assert _detect_error_code({'error_code': 'WorkflowError'}) == 'WorkflowError'
    assert _detect_error_code({'errorCode': 'ToolError'}) == 'ToolError'
    assert _detect_error_code({'error': {'code': 'InternalError'}}) == 'InternalError'
    assert _detect_error_code({'nodes': {'n1': {'error_code': 'LLMError'}}}) == 'LLMError'


def test_p2_polling_404_retries_at_most_once_sync_and_async(monkeypatch):
    monkeypatch.setattr('preflight_ai.platform.hiagent_model.sleep', lambda _s: None)

    async def fast_asleep(_s, _c=None):
        return False

    monkeypatch.setattr('preflight_ai.platform.hiagent_model.asleep_with_cancel', fast_asleep)

    # 1. Sync: 1st poll 404 -> 2nd poll 200 success
    sync_polls_ok = [0]

    def sync_404_then_ok(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith('/run_app_workflow'):
            return httpx.Response(200, json={'runId': 'run-404-ok'})
        sync_polls_ok[0] += 1
        if sync_polls_ok[0] == 1:
            return httpx.Response(404, json={'message': 'run not found yet'})
        return httpx.Response(200, json={'runId': 'run-404-ok', 'status': 'success', 'output': '{"decision":"retain"}'})

    client_ok = HiAgentWorkflowClient(_hi_settings(), http_client=httpx.Client(transport=httpx.MockTransport(sync_404_then_ok)))
    try:
        comp = client_ok.run('sys', '{}', timeout=5, output_tokens=256, capability='sop_review')
        assert comp.status == 'success'
        assert sync_polls_ok[0] == 2
    finally:
        client_ok.close()

    # 2. Sync: persistent 404 -> retries ONCE (2 polls total), then raises non-retryable MODEL_REQUEST_REJECTED
    sync_paths_fail: list[str] = []

    def sync_404_always(req: httpx.Request) -> httpx.Response:
        sync_paths_fail.append(req.url.path)
        if req.url.path.endswith('/run_app_workflow'):
            return httpx.Response(200, json={'runId': 'run-404-gone'})
        return httpx.Response(404, json={'message': 'run not found'})

    client_fail = HiAgentWorkflowClient(_hi_settings(), http_client=httpx.Client(transport=httpx.MockTransport(sync_404_always)))
    try:
        with pytest.raises(ExecutionError) as err:
            client_fail.run('sys', '{}', timeout=5, output_tokens=256, capability='sop_review')
        assert (err.value.code, err.value.retryable) == ('MODEL_REQUEST_REJECTED', False)
        assert not isinstance(err.value, TransportError)
    finally:
        client_fail.close()
    assert sync_paths_fail.count('/api/proxy/api/v1/run_app_workflow') == 1
    assert sync_paths_fail.count('/api/proxy/api/v1/query_run_app_process') == 2

    # 3. Async: persistent 404 -> retries ONCE (2 polls total), then raises non-retryable MODEL_REQUEST_REJECTED
    async def _run_async():
        async_paths: list[str] = []

        async def async_404_always(req: httpx.Request) -> httpx.Response:
            async_paths.append(req.url.path)
            if req.url.path.endswith('/run_app_workflow'):
                return httpx.Response(200, json={'runId': 'run-async-404'})
            return httpx.Response(404, json={'message': 'run not found'})

        aclient = HiAgentWorkflowClient(
            _hi_settings(),
            async_http_client=httpx.AsyncClient(transport=httpx.MockTransport(async_404_always)),
        )
        try:
            with pytest.raises(ExecutionError) as aerr:
                await aclient.arun('sys', '{}', timeout=5, output_tokens=256, capability='sop_review')
            assert (aerr.value.code, aerr.value.retryable) == ('MODEL_REQUEST_REJECTED', False)
        finally:
            await aclient.aclose()
        assert async_paths.count('/api/proxy/api/v1/run_app_workflow') == 1
        assert async_paths.count('/api/proxy/api/v1/query_run_app_process') == 2

    asyncio.run(_run_async())


# ── P3: Depth-0 JSON extraction & truncated JSON -> MODEL_OUTPUT_LIMIT ───────


@pytest.mark.parametrize(
    'truncated_raw',
    [
        '{"decision":"retain"',
        '{"outer": [{"decision": "retain"}], "tail": "truncated',
        '{"wrapper": {"decision": "retain"}',
        '```json\n{"items": [{"a": 1}], "summary": "cut',
        '说明如下：\n{"items": [{"a": 1}, {"b": 2',
        {'raw_output': '{"outer": {"decision": "retain"}'},
        '{"raw_output": "{\\"items\\": [{\\"a\\": 1}], \\"summary\\": \\"cut"}',
    ],
    ids=[
        'simple-unclosed',
        'nested-dict-inside-unclosed-outer',
        'inner-choice-inside-unclosed-outer',
        'unclosed-code-fence',
        'prose-plus-truncated-array',
        'wrapped-dict-truncated-inner',
        'double-encoded-raw-output-truncated',
    ],
)
def test_p3_truncated_json_classifies_as_output_limit_and_never_extracts_nested_object(truncated_raw):
    with pytest.raises(ExecutionError) as err:
        _validate_output(truncated_raw, Choice, capability='minutes_compose')
    assert (err.value.code, err.value.retryable) == ('MODEL_OUTPUT_LIMIT', True)

    if isinstance(truncated_raw, str) and not truncated_raw.startswith('{"raw_output"'):
        found, reason = _scan_json_objects(truncated_raw)
        assert found is None
        assert reason == 'truncated_json'


def test_p3_depth0_ignores_inner_objects_of_complete_array_but_accepts_valid_depth0_object():
    # Must NOT extract nested dict from a top-level array embedded in prose
    found_arr, reason_arr = _scan_json_objects('前言：[{"decision": "retain"}] 结尾')
    assert found_arr is None
    assert reason_arr == 'json_decode_error'

    # Valid single depth-0 object after prose still succeeds
    found_ok, reason_ok = _scan_json_objects('分析结论如下：{"items": [{"k": 1}], "summary": "ok"} 以上。')
    assert reason_ok == 'ok'
    assert _validate_output(found_ok, _OuterSchema) == _OuterSchema(items=[{'k': 1}], summary='ok')


# ── P4 & P6: Log injection prevention & JSON/dict secret redaction ───────────


def test_p4_sanitize_log_value_and_risk_api_log_injection_prevention(caplog):
    assert sanitize_log_value('CZ3101\r\n2026-01-01 INFO forged=1\x00\x1f\x7f') == 'CZ3101\\r\\n2026-01-01 INFO forged=1\\x00\\x1f\\x7f'
    assert sanitize_log_value('舱门双人核对') == '舱门双人核对'
    assert sanitize_log_value(None) == '-'

    recorded_audits: list[dict] = []

    class _CapturingStore:
        def record_run(self, **item):
            recorded_audits.append(item)

        def record_runs_batch(self, batch):
            recorded_audits.extend(batch)

    app = create_risk_app(
        risk_settings(risk_interpretation_record_history=True),
        model=lambda *_a, **_kw: _valid_output(with_knowledge=True),
        run_store=_CapturingStore(),
    )
    hdr = {'Authorization': 'Bearer risk-secret-token'}

    with TestClient(app) as client:
        # 1. Valid request_id with allowed charset [A-Za-z0-9._:-] succeeds
        valid_payload = _sample_request_dict(with_knowledge=True)
        valid_payload['request_id'] = 'req:2026.12_09-ok'
        r_ok = client.post('/interpret', json=valid_payload, headers=hdr)
        assert r_ok.status_code == 200
        assert r_ok.json()['request_id'] == 'req:2026.12_09-ok'

        # 2. Malicious request_id with CRLF / space / control chars rejected 422 & never injected into logs
        for bad_id in ('req-1\r\nINFO forged=true', 'req-1\nforged', 'req with space', 'req\x00null', 'a' * 129):
            caplog.clear()
            bad_payload = _sample_request_dict(with_knowledge=True)
            bad_payload['request_id'] = bad_id
            with caplog.at_level(logging.INFO, logger='preflight.risk'):
                r_bad = client.post('/interpret', json=bad_payload, headers=hdr)
            assert r_bad.status_code == 422
            body = r_bad.json()
            assert body['code'] == 'INVALID_REQUEST'
            assert body['request_id'].startswith('req-')
            assert re.fullmatch(r'^[A-Za-z0-9._:-]{1,128}$', body['request_id'])
            for rec in caplog.records:
                msg = rec.getMessage()
                assert '\n' not in msg and '\r' not in msg and '\x00' not in msg

        # 3. Control chars in flight_no / rule_id / flight_id are escaped in logs and audit records
        caplog.clear()
        ctrl_payload = _sample_request_dict(with_knowledge=True)
        ctrl_payload['request_id'] = 'req-ctrl-fields'
        ctrl_payload['flight']['flight_no'] = 'SYN1203\r\nINJECT=1'
        ctrl_payload['flight']['flight_id'] = 'FLT-1\nBAD'
        ctrl_payload['rule']['rule_id'] = 'rule-1\r\nFAKE'
        with caplog.at_level(logging.INFO, logger='preflight.risk'):
            r_ctrl = client.post('/interpret', json=ctrl_payload, headers=hdr)
        assert r_ctrl.status_code == 200
        risk_msgs = [rec.getMessage() for rec in caplog.records if rec.name.startswith('preflight.risk')]
        assert any('SYN1203\\r\\nINJECT=1' in m and 'rule-1\\r\\nFAKE' in m for m in risk_msgs)
        assert all('\n' not in m and '\r' not in m for m in risk_msgs)

    assert any(a['flight_no'] == 'SYN1203\\r\\nINJECT=1' and a['rule_id'] == 'rule-1\\r\\nFAKE' for a in recorded_audits)


def test_p6_redact_secrets_covers_json_and_python_dict_quoted_keys():
    payload = (
        json.dumps(
            {
                'api_key': 'sk-json-secret-1',
                'HIAGENT_API_KEY': 'dcbn0-json-secret-2',
                'password': 'my secret pass',
                'service_token': 'NH-Tok-Secret-3',
                'Authorization': 'Bearer BearSecret-4',
                'cost_token': 123,
                'input_tokens': 45,
                'has_qa_token': True,
            }
        )
        + ' '
        + repr({'Apikey': 'py-dict-secret-5', 'client_secret': 'py-secret-6', 'cost_token': 99})
        + ' "passwd"="eq-quoted-secret-7" \'api_key\'=\'sq-eq-secret-8\''
    )
    masked = redact_secrets(payload)
    for secret in (
        'sk-json-secret-1',
        'dcbn0-json-secret-2',
        'my secret pass',
        'NH-Tok-Secret-3',
        'BearSecret-4',
        'py-dict-secret-5',
        'py-secret-6',
        'eq-quoted-secret-7',
        'sq-eq-secret-8',
    ):
        assert secret not in masked, f'leaked secret: {secret} in {masked}'
    assert '"api_key": "***"' in masked
    assert "'Apikey': '***'" in masked
    assert '"cost_token": 123' in masked
    assert '"input_tokens": 45' in masked
    assert '"has_qa_token": true' in masked
    assert "'cost_token': 99" in masked


# ── P7: Full jitter on polling failure backoff ───────────────────────────────


def test_p7_transient_wait_delay_uses_full_jitter_and_honors_retry_after():
    exc = TransportError('MODEL_UNAVAILABLE', status=503)
    rng = random.Random(42)
    samples = [_transient_wait_delay(exc, 2.0, 10.0, rng=rng) for _ in range(25)]
    assert all(0.0 <= s <= 2.0 for s in samples)
    assert len(set(round(s, 4) for s in samples)) > 15
    assert min(samples) < 0.5 and max(samples) > 1.2

    # Cap at 4.0 and remaining budget
    assert _transient_wait_delay(exc, 16.0, 1.25, rng=random.Random(1)) <= 1.25

    # Explicit Retry-After is honored (still capped at 4.0 and rem)
    exc_ra = TransportError('MODEL_UNAVAILABLE', status=429, retry_after=2.5)
    assert _transient_wait_delay(exc_ra, 0.5, 10.0, rng=random.Random(1)) >= 2.5
    assert _transient_wait_delay(exc_ra, 0.5, 1.0, rng=random.Random(1)) == pytest.approx(1.0)


# ── P8: DB compat GET_LOCK degradation warning & MySQL/OB utf8mb4 DDL ───────


def test_p8_mysql_create_table_explicit_utf8mb4_and_get_lock_warning(caplog):
    from preflight_ai.platform.qa_index_store import metadata as qa_idx_meta
    from preflight_ai.platform.qa_turn_store import metadata as qa_turn_meta
    from preflight_ai.platform.risk_store import risk_runs
    from preflight_ai.platform.sop_v07_store import metadata as sop_meta

    my_d = mysql_dialect.dialect()
    pg_d = pg_dialect.dialect()
    sq_d = sqlite_dialect.dialect()

    # 1. All store tables compile with DEFAULT CHARSET=utf8mb4 on MySQL/OceanBase, untouched on PG/SQLite
    sample_tables = [risk_runs, *sop_meta.sorted_tables[:2], *qa_turn_meta.sorted_tables[:2], *qa_idx_meta.sorted_tables[:2]]
    for tbl in sample_tables:
        my_ddl = str(CreateTable(tbl).compile(dialect=my_d))
        assert 'DEFAULT CHARSET=utf8mb4' in my_ddl, f'missing utf8mb4 on {tbl.name}:\n{my_ddl}'
        pg_ddl = str(CreateTable(tbl).compile(dialect=pg_d))
        sq_ddl = str(CreateTable(tbl).compile(dialect=sq_d))
        assert 'CHARSET' not in pg_ddl.upper()
        assert 'CHARSET' not in sq_ddl.upper()

    # 2. Explicit mysql_charset on a Table is respected without duplication
    custom_meta = MetaData()
    custom_tbl = Table(
        'explicit_cs',
        custom_meta,
        Column('id', String(32), primary_key=True),
        Column('charset', String(16)),  # column literally named 'charset' still gets table-level utf8mb4 if unset
        Column('ts', EPOCH_FLOAT),
        Column('body', LONG_TEXT),
    )
    ddl_col_named_charset = str(CreateTable(custom_tbl).compile(dialect=my_d))
    assert ddl_col_named_charset.rstrip().endswith('DEFAULT CHARSET=utf8mb4')

    explicit_tbl = Table(
        'explicit_table_cs',
        MetaData(),
        Column('id', String(32), primary_key=True),
        mysql_charset='utf8mb4',
    )
    explicit_ddl = str(CreateTable(explicit_tbl).compile(dialect=my_d))
    assert explicit_ddl.upper().count('CHARSET') == 1

    # 3. GET_LOCK degradation logs clear warning mentioning idempotent DDL
    ob_conn = SimpleNamespace(
        dialect=my_d,
        scalar=MagicMock(side_effect=OperationalError('SELECT GET_LOCK', {}, Exception(1305, 'not supported'))),
    )
    with caplog.at_level(logging.WARNING, logger='preflight.db_compat'):
        with schema_lock(ob_conn, 'preflight_ob_test', 1):
            pass
    assert 'GET_LOCK' in caplog.text and 'idempotent' in caplog.text.lower()


# ── P5: deploy.sh safe .env parser, dir guard, and upgrade rollback ──────────


def test_p5_deploy_sh_safe_env_parser_dir_guard_and_upgrade_rollback(tmp_path):
    deploy_sh = REPO_ROOT / 'deploy' / 'intranet' / 'deploy.sh'
    pack_sh = REPO_ROOT / 'deploy' / 'intranet' / 'pack_offline.sh'
    deploy_text = deploy_sh.read_text(encoding='utf-8')

    # Pure LF and zero `source "$ENV_FILE"`
    for script in (deploy_sh, pack_sh):
        assert b'\r' not in script.read_bytes()
    assert 'source "$ENV_FILE"' not in deploy_text
    assert 'read_env_var' in deploy_text
    assert 'validate_safe_dir' in deploy_text
    assert 'PREV_VERSION' in deploy_text

    bash_bin = _find_bash()
    assert bash_bin is not None, 'bash is required to verify deploy.sh syntax and behavior'

    # 1. bash -n syntax check on both scripts
    syntax = subprocess.run([bash_bin, '-n', str(deploy_sh), str(pack_sh)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr

    # Extract helper functions from deploy.sh for direct execution testing
    read_env_fn = re.search(r'read_env_var\(\)\s*\{.*?\n\}', deploy_text, re.DOTALL)
    validate_dir_fn = re.search(r'validate_safe_dir\(\)\s*\{.*?\n\}', deploy_text, re.DOTALL)
    assert read_env_fn is not None and validate_dir_fn is not None

    # 2. Safe .env parser: matches compose semantics & NEVER executes shell code
    marker = tmp_path / 'pwned_marker'
    env_file = tmp_path / '.env'
    env_file.write_bytes(
        (
            '# comment line\r\n'
            f'EVIL=$(touch {marker.as_posix()})\r\n'
            f'BACKTICK=`touch {marker.as_posix()}`\r\n'
            "DATABASE_URL='mysql+pymysql://user%40tenant%23cluster:p$ss#1@10.0.0.8:2881/preflight?charset=utf8mb4'\r\n"
            'API_PORT=18117 # inline comment\r\n'
            'export APP_VERSION="v2.0.1"\r\n'
            'APP_VERSION=v2.0.2\r\n'
            'HIAGENT_API_KEY="abc\\"def"\r\n'
        ).encode('utf-8')
    )
    parse_script = (
        f'{read_env_fn.group(0)}\n'
        f'ENV_FILE={shlex.quote(env_file.as_posix())}\n'
        'printf "DB=%s\\n" "$(read_env_var DATABASE_URL "$ENV_FILE")"\n'
        'printf "PORT=%s\\n" "$(read_env_var API_PORT "$ENV_FILE")"\n'
        'printf "VER=%s\\n" "$(read_env_var APP_VERSION "$ENV_FILE")"\n'
        'printf "KEY=%s\\n" "$(read_env_var HIAGENT_API_KEY "$ENV_FILE")"\n'
        'printf "EVIL=%s\\n" "$(read_env_var EVIL "$ENV_FILE")"\n'
    )
    parsed = subprocess.run([bash_bin], input=parse_script.encode('utf-8'), capture_output=True, check=True)
    assert not marker.exists(), 'read_env_var executed shell command inside .env!'
    out_lines = dict(line.split('=', 1) for line in parsed.stdout.decode('utf-8').splitlines())
    assert out_lines['DB'] == 'mysql+pymysql://user%40tenant%23cluster:p$ss#1@10.0.0.8:2881/preflight?charset=utf8mb4'
    assert out_lines['PORT'] == '18117'
    assert out_lines['VER'] == 'v2.0.2'
    assert out_lines['KEY'] == 'abc"def'
    assert out_lines['EVIL'].startswith('$(touch ')

    # 3. Directory safety guard rejects critical/relative/empty/traversal paths and allows dedicated subdirs
    for bad_path in ('', '/', '/var', '/var/log', '/var/log/', '/etc', '/etc/preflight', '/usr', '/root', '/root/logs', 'logs', '/data/../etc'):
        res = subprocess.run(
            [bash_bin],
            input=f'{validate_dir_fn.group(0)}\nvalidate_safe_dir LOG_DIR {shlex.quote(bad_path)}\n'.encode('utf-8'),
            capture_output=True,
        )
        assert res.returncode != 0, f'unsafe path {bad_path!r} was not rejected!'

    for ok_path in ('/var/log/preflight', '/data/preflight/logs', '/opt/nanhang/data/console', '/tmp/preflight-test/logs'):
        res = subprocess.run(
            [bash_bin],
            input=f'{validate_dir_fn.group(0)}\nvalidate_safe_dir LOG_DIR {shlex.quote(ok_path)}\n'.encode('utf-8'),
            capture_output=True,
        )
        assert res.returncode == 0, f'valid path {ok_path!r} was falsely rejected: {res.stderr.decode("utf-8", "ignore")}'

    # 4. Upgrade automatic rollback when new version fails healthcheck
    work = tmp_path / 'deploy_rollback_test'
    work.mkdir()
    shutil.copy2(deploy_sh, work / 'deploy.sh')
    shutil.copy2(REPO_ROOT / 'deploy' / 'intranet' / 'docker-compose.yaml', work / 'docker-compose.yaml')
    shutil.copy2(REPO_ROOT / 'deploy' / 'intranet' / 'config.prod.yaml', work / 'config.prod.yaml')
    (work / 'data' / 'console').mkdir(parents=True)
    (work / 'logs').mkdir(parents=True)
    fake_tar = work / 'nanhang-preflight-ai-v2.0.2.tar'
    fake_tar.write_bytes(b'fake-image')
    test_env = work / '.env'
    test_env.write_text(
        "DATABASE_URL='mysql+pymysql://preflight:realpass@10.0.0.8:2881/preflight?charset=utf8mb4'\n"
        'HIAGENT_API_KEY=real-key\n'
        'SERVICE_TOKEN=test-service-token-v212\n'
        'CONSOLE_ACCESS_PASSWORD=test-console-pass-v212\n'
        'APP_IMAGE=nanhang-preflight-ai\n'
        'APP_VERSION=v2.0.1\n'
        'DATA_DIR=./data\n'
        'LOG_DIR=./logs\n',
        encoding='utf-8',
    )

    mock_bin = work / 'mock_bin'
    mock_bin.mkdir()
    docker_log = work / 'docker_calls.log'
    state_file = work / 'current_version.txt'
    mock_docker = mock_bin / 'docker'
    mock_docker.write_bytes(
        (
            '#!/usr/bin/env bash\n'
            f'echo "$* [APP_VERSION=${{APP_VERSION:-}}]" >> {shlex.quote(docker_log.as_posix())}\n'
            'if [[ "$1" == "compose" && "$2" == "version" ]]; then echo "Docker Compose v2"; exit 0; fi\n'
            'if [[ "$1" == "load" ]]; then echo "Loaded image: nanhang-preflight-ai:v2.0.2"; exit 0; fi\n'
            'if [[ "$1" == "compose" ]]; then\n'
            '  for arg in "$@"; do\n'
            f'    if [[ "$arg" == "up" ]]; then echo "${{APP_VERSION:-}}" > {shlex.quote(state_file.as_posix())}; exit 0; fi\n'
            '    if [[ "$arg" == "ps" ]]; then echo "cid-app-1"; exit 0; fi\n'
            '  done\n'
            '  exit 0\n'
            'fi\n'
            'if [[ "$1" == "inspect" ]]; then\n'
            f'  ver="$(cat {shlex.quote(state_file.as_posix())} 2>/dev/null || echo "")"\n'
            '  if [[ "$ver" == "v2.0.2" ]]; then echo "unhealthy"; else echo "healthy"; fi\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n'
        ).encode('utf-8')
    )
    mock_docker.chmod(0o755)

    upgrade_proc = subprocess.run(
        [
            bash_bin,
            '-c',
            'MOCK_DIR=' + shlex.quote(mock_bin.as_posix()) + '; '
            'if command -v cygpath >/dev/null 2>&1; then MOCK_DIR="$(cygpath -u "$MOCK_DIR")"; fi; '
            'export PATH="${MOCK_DIR}:${PATH}"; '
            'export UPGRADE_HEALTH_TIMEOUT=1; '
            f'cd {shlex.quote(work.as_posix())}; '
            f'bash deploy.sh --no-mkdir upgrade {shlex.quote(fake_tar.as_posix())} v2.0.2',
        ],
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
    )
    assert upgrade_proc.returncode != 0
    combined_out = upgrade_proc.stdout + upgrade_proc.stderr
    assert '自动回滚' in combined_out
    assert 'APP_VERSION=v2.0.1' in combined_out
    # .env restored to v2.0.1 and old container version recreated
    assert 'APP_VERSION=v2.0.1' in test_env.read_text(encoding='utf-8')
    assert state_file.read_text(encoding='utf-8').strip() == 'v2.0.1'
    calls_text = docker_log.read_text(encoding='utf-8')
    assert '[APP_VERSION=v2.0.2]' in calls_text
    assert '[APP_VERSION=v2.0.1]' in calls_text


# ── P9, P10 & Security Defaults Unchanged (Decision #4) ──────────────────────


def test_p9_p10_compose_hardening_docs_alignment_and_security_defaults_preserved():
    compose_data = yaml.safe_load((REPO_ROOT / 'deploy' / 'intranet' / 'docker-compose.yaml').read_text(encoding='utf-8'))
    assert set(compose_data['services']) == {'app'}
    app = compose_data['services']['app']

    # P10 hardening options (v2.1.2 adds cap_drop: ALL and eliminates hardcoded default SERVICE_TOKEN)
    assert app['security_opt'] == ['no-new-privileges:true']
    assert app['cap_drop'] == ['ALL']
    assert str(app['pids_limit']) == '${APP_PIDS_LIMIT:-512}'
    assert str(app['mem_limit']) == '${APP_MEM_LIMIT:-4g}'

    # Decision #4 + v2.1.2 security hardening: fail-closed SERVICE_TOKEN (no hardcoded fallback)
    ports = app['ports']
    assert any('${CONSOLE_BIND:-0.0.0.0}:${CONSOLE_PORT:-18118}:18118' == p for p in ports)
    env = app['environment']
    assert env['CONSOLE_ENABLED'] == '${CONSOLE_ENABLED:-true}'
    assert env['CONSOLE_ACCESS_PASSWORD'] == '${CONSOLE_ACCESS_PASSWORD:-}'
    assert env['SERVICE_TOKEN'].startswith('${SERVICE_TOKEN:?')
    assert env['CONSOLE_SOP_TOKEN'].startswith('${SERVICE_TOKEN:?')
    assert 'NH-Preflight-AI-2026' not in (REPO_ROOT / 'deploy' / 'intranet' / 'docker-compose.yaml').read_text(encoding='utf-8')

    # .env.example & pack_offline.sh expose APP_MEM_LIMIT / APP_PIDS_LIMIT without altering defaults
    for fname in ('.env.example', 'pack_offline.sh'):
        txt = (REPO_ROOT / 'deploy' / 'intranet' / fname).read_text(encoding='utf-8')
        assert 'APP_MEM_LIMIT' in txt and 'APP_PIDS_LIMIT' in txt
        assert 'CONSOLE_ENABLED=true' in txt
        assert 'CONSOLE_ACCESS_PASSWORD=' in txt

    # P9 + Section 5 accepted risks in deployment docs
    doc = (REPO_ROOT / 'docs' / 'deployment' / 'intranet-production-deploy.md').read_text(encoding='utf-8')
    for marker in (
        'platform/retry.py',
        '模块级修复循环',
        'REPAIR_PROMPT',
        '%23',
        'max_allowed_packet >= 64M',
        'upgrade --sync-config',
        '自动回滚',
        'PREV_VERSION',
        '安全说明',
        'CONSOLE_ACCESS_PASSWORD',
        'CONSOLE_BIND=127.0.0.1',
        'SERVICE_TOKEN',
        'no-new-privileges:true',
        'APP_MEM_LIMIT',
        'APP_PIDS_LIMIT',
        '旧版内置 MySQL',
    ):
        assert marker in doc, f'deployment doc missing {marker!r}'


# ── Fix Round 1 Regressions (PLAT-P1-1, PLAT-P3-3/4/5, DEPLOY-P1-4/P2-3/P3-6) ─


def test_plat_p1_1_and_p3_5_redact_secrets_redos_free_and_escaped_quotes():
    from time import perf_counter

    # PLAT-P1-1: O(1) negative lookahead — adversarial hyphenated input must finish in < 5ms (was exponential ReDoS).
    adversarial = 'has-' + ('a-' * 40) + 'x'
    t0 = perf_counter()
    res = redact_secrets(adversarial)
    elapsed_ms = (perf_counter() - t0) * 1000.0
    assert res == adversarial
    assert elapsed_ms < 5.0, f'redact_secrets took {elapsed_ms:.2f}ms on adversarial input'

    # hastoken=secret MUST be redacted, while has_qa_token / has-token / cost_token remain visible.
    masked = redact_secrets('hastoken=secret123 has_qa_token=True has-token=false cost_token=42')
    assert 'secret123' not in masked
    assert 'hastoken=***' in masked
    assert 'has_qa_token=True' in masked
    assert 'has-token=false' in masked
    assert 'cost_token=42' in masked

    # PLAT-P3-5: Escaped quotes inside double- and single-quoted values must not truncate redaction.
    dq = redact_secrets('{"token":"abc\\"def","ok":"keep"}')
    assert 'abc' not in dq and 'def' not in dq
    assert dq == '{"token":"***","ok":"keep"}'

    sq = redact_secrets("{'token':'abc\\'def','ok':'keep'}")
    assert 'abc' not in sq and 'def' not in sq
    assert sq == "{'token':'***','ok':'keep'}"

    bs = redact_secrets('{"token":"abc\\\\","ok":"keep"}')
    assert 'abc' not in bs
    assert bs == '{"token":"***","ok":"keep"}'


def test_plat_p3_3_prose_unmatched_quote_and_bracket_prefix_json_extraction():
    from preflight_ai.platform.hiagent_model import _parse_json_dict_with_reason

    # Unmatched quote in prose preamble must NOT corrupt ',}' inside a valid JSON string.
    raw_valid = '说明：3.5" 屏幕\n{"text": "a,}"}'
    assert _parse_json_dict_with_reason(raw_valid) == ({'text': 'a,}'}, 'ok')

    # Unmatched quote in prose preamble + real trailing comma inside JSON object: preserves "a,}" and strips trailing comma.
    raw_tc = '说明：3.5" 屏幕\n{"text": "a,}", "k": 1,}'
    assert _parse_json_dict_with_reason(raw_tc) == ({'text': 'a,}', 'k': 1}, 'ok')

    # Bracketed prose like [3"管] or [2026年] must NOT trigger false truncated_json on subsequent valid JSON.
    for prose_text in (
        '前言[3"管]如下：{"decision": "retain"}',
        '说明[2026年]：{"decision": "retain"}',
        '参考["标注"说明]：{"decision": "retain"}',
    ):
        assert _scan_json_objects(prose_text) == ({'decision': 'retain'}, 'ok')
        assert _parse_json_dict_with_reason(prose_text) == ({'decision': 'retain'}, 'ok')

    # Genuine truncated top-level JSON arrays remain classified as truncated_json.
    for trunc in ('[{"decision": "retain"', '[1, 2', '["unterminated'):
        assert _scan_json_objects(trunc) == (None, 'truncated_json')


def test_plat_p3_4_mysql_charset_with_closing_paren_in_table_comment():
    my_d = mysql_dialect.dialect()

    t1 = Table(
        'cs_comment_paren',
        MetaData(),
        Column('id', String(32), primary_key=True),
        mysql_charset='utf8mb4',
        comment='table note (contains ) paren',
    )
    ddl1 = str(CreateTable(t1).compile(dialect=my_d))
    assert ddl1.upper().count('CHARSET') == 1

    t2 = Table(
        'cs_default_comment_paren',
        MetaData(),
        Column('id', String(32), primary_key=True),
        mysql_default_charset='utf8mb4',
        comment='note ) paren',
    )
    ddl2 = str(CreateTable(t2).compile(dialect=my_d))
    assert ddl2.upper().count('CHARSET') == 1

    t3 = Table(
        'no_cs_comment_paren',
        MetaData(),
        Column('id', String(32), primary_key=True),
        comment='note ) paren',
    )
    ddl3 = str(CreateTable(t3).compile(dialect=my_d))
    assert ddl3.upper().count('CHARSET') == 1
    assert 'DEFAULT CHARSET=utf8mb4' in ddl3


def test_deploy_p1_4_p2_3_p3_6_rollback_configs_dir_guard_and_env_edge_cases(tmp_path):
    deploy_sh = REPO_ROOT / 'deploy' / 'intranet' / 'deploy.sh'
    deploy_text = deploy_sh.read_text(encoding='utf-8')
    assert b'\r' not in deploy_sh.read_bytes()

    bash_bin = _find_bash()
    assert bash_bin is not None

    read_env_fn = re.search(r'read_env_var\(\)\s*\{.*?\n\}', deploy_text, re.DOTALL)
    validate_dir_fn = re.search(r'validate_safe_dir\(\)\s*\{.*?\n\}', deploy_text, re.DOTALL)
    set_ver_fn = re.search(r'set_env_app_version\(\)\s*\{.*?\n\}', deploy_text, re.DOTALL)
    assert read_env_fn and validate_dir_fn and set_ver_fn

    # DEPLOY-P3-6(a): read_env_var strips inline `# comment` on empty unquoted values and accepts `export<TAB>`.
    env_p3 = tmp_path / 'p3.env'
    env_p3.write_bytes(
        (
            'EMPTY_COMMENT= # inline comment on empty\n'
            'EMPTY_TAB=\t# tab comment\n'
            'export\tTAB_KEY=tab_value\n'
            'HASH_VAL=p#1\n'
        ).encode('utf-8')
    )
    parse_cmd = (
        f'{read_env_fn.group(0)}\n'
        f'ENV_FILE={shlex.quote(env_p3.as_posix())}\n'
        'printf "E1=[%s]\\n" "$(read_env_var EMPTY_COMMENT "$ENV_FILE")"\n'
        'printf "E2=[%s]\\n" "$(read_env_var EMPTY_TAB "$ENV_FILE")"\n'
        'printf "T1=[%s]\\n" "$(read_env_var TAB_KEY "$ENV_FILE")"\n'
        'printf "H1=[%s]\\n" "$(read_env_var HASH_VAL "$ENV_FILE")"\n'
    )
    out = subprocess.run([bash_bin], input=parse_cmd.encode('utf-8'), capture_output=True, check=True).stdout.decode('utf-8')
    assert 'E1=[]' in out
    assert 'E2=[]' in out
    assert 'T1=[tab_value]' in out
    assert 'H1=[p#1]' in out

    # DEPLOY-P3-6(b): set_env_app_version guarantees a leading newline when .env lacks a trailing newline.
    no_nl_env = tmp_path / 'no_nl.env'
    no_nl_env.write_bytes(b'DATABASE_URL=mysql://u:p@10.0.0.1:2881/preflight')
    set_cmd = (
        f'{set_ver_fn.group(0)}\n'
        f'ENV_FILE={shlex.quote(no_nl_env.as_posix())}\n'
        'set_env_app_version v2.0.2\n'
    )
    subprocess.run([bash_bin], input=set_cmd.encode('utf-8'), capture_output=True, check=True)
    lines = no_nl_env.read_text(encoding='utf-8').splitlines()
    assert lines == ['DATABASE_URL=mysql://u:p@10.0.0.1:2881/preflight', 'APP_VERSION=v2.0.2']

    # DEPLOY-P2-3(a): validate_safe_dir rejects single-dot '.' path segments.
    for dot_bad in ('/.', '/var/log/.', '/opt/.', '/var/./log', '/tmp/preflight/.'):
        res = subprocess.run(
            [bash_bin],
            input=f'{validate_dir_fn.group(0)}\nvalidate_safe_dir LOG_DIR {shlex.quote(dot_bad)}\n'.encode('utf-8'),
            capture_output=True,
        )
        assert res.returncode != 0, f'dot path {dot_bad!r} was not rejected!'

    # DEPLOY-P2-3(b): validate_safe_dir rejects symlinks & symlink ancestors resolving to protected directories.
    sym_script = (
        'set -euo pipefail\n'
        f'{validate_dir_fn.group(0)}\n'
        'd="$(mktemp -d)"\n'
        'trap "rm -rf \\"$d\\"" EXIT\n'
        'ln -s /etc "$d/sym_etc"\n'
        'if [[ ! -L "$d/sym_etc" ]]; then echo "NO_SYMLINK_SUPPORT"; exit 0; fi\n'
        'if (validate_safe_dir LOG_DIR "$d/sym_etc") 2>/dev/null; then echo "FAIL_DIRECT_SYM"; exit 1; fi\n'
        'if (validate_safe_dir LOG_DIR "$d/sym_etc/preflight") 2>/dev/null; then echo "FAIL_ANCESTOR_SYM"; exit 1; fi\n'
        'ln -s /nonexistent_target_preflight_999 "$d/sym_dangling"\n'
        'if (validate_safe_dir LOG_DIR "$d/sym_dangling") 2>/dev/null; then echo "FAIL_DANGLING_DIRECT"; exit 1; fi\n'
        'if (validate_safe_dir LOG_DIR "$d/sym_dangling/sub") 2>/dev/null; then echo "FAIL_DANGLING_SUB"; exit 1; fi\n'
        'echo "SYMLINK_GUARD_OK"\n'
    )
    import os as _os
    sym_env = dict(_os.environ, MSYS='winsymlinks:native')
    sym_res = subprocess.run(
        [bash_bin],
        input=sym_script.encode('utf-8'),
        capture_output=True,
        env=sym_env,
        check=True,
    )
    assert 'SYMLINK_GUARD_OK' in sym_res.stdout.decode('utf-8')

    # DEPLOY-P1-4: upgrade --sync-config rollback MUST restore backed-up config.prod.yaml & docker-compose.yaml BEFORE dc up!
    work = tmp_path / 'sync_rollback_work'
    pkg = tmp_path / 'pkg_v202'
    work.mkdir()
    (pkg / 'images').mkdir(parents=True)
    shutil.copy2(deploy_sh, work / 'deploy.sh')
    v201_cfg = 'sop:\n  group_max_points: 8\n'
    v202_cfg = 'sop:\n  group_max_points: 8\n  max_task_calls_cap: 400\nqa:\n  legacy_cutover: false\n'
    v201_compose = 'services:\n  app:\n    image: nanhang-preflight-ai:${APP_VERSION}\n'
    v202_compose = 'services:\n  app:\n    image: nanhang-preflight-ai:${APP_VERSION}\n    pids_limit: 512\n'
    (work / 'config.prod.yaml').write_text(v201_cfg, encoding='utf-8')
    (work / 'docker-compose.yaml').write_text(v201_compose, encoding='utf-8')
    (pkg / 'config.prod.yaml').write_text(v202_cfg, encoding='utf-8')
    (pkg / 'docker-compose.yaml').write_text(v202_compose, encoding='utf-8')
    (pkg / 'images' / 'nanhang-preflight-ai-v2.0.2.tar').write_bytes(b'fake-v202')
    (work / 'data' / 'console').mkdir(parents=True)
    (work / 'logs').mkdir(parents=True)
    test_env = work / '.env'
    test_env.write_text(
        "DATABASE_URL='mysql+pymysql://preflight:realpass@10.0.0.8:2881/preflight?charset=utf8mb4'\n"
        'HIAGENT_API_KEY=real-key\n'
        'SERVICE_TOKEN=test-service-token-v212\n'
        'CONSOLE_ACCESS_PASSWORD=test-console-pass-v212\n'
        'APP_IMAGE=nanhang-preflight-ai\n'
        'APP_VERSION=v2.0.1\n'
        'DATA_DIR=./data\n'
        'LOG_DIR=./logs\n',
        encoding='utf-8',
    )

    mock_bin = work / 'mock_bin'
    mock_bin.mkdir()
    state_file = work / 'state_ver.txt'
    cfg_seen_on_rollback = work / 'cfg_at_rollback_up.txt'
    compose_seen_on_rollback = work / 'compose_at_rollback_up.txt'
    mock_docker = mock_bin / 'docker'
    mock_docker.write_bytes(
        (
            '#!/usr/bin/env bash\n'
            'if [[ "$1" == "compose" && "$2" == "version" ]]; then echo "Docker Compose v2"; exit 0; fi\n'
            'if [[ "$1" == "load" ]]; then echo "Loaded image: nanhang-preflight-ai:v2.0.2"; exit 0; fi\n'
            'if [[ "$1" == "compose" ]]; then\n'
            '  for arg in "$@"; do\n'
            '    if [[ "$arg" == "up" ]]; then\n'
            f'      echo "${{APP_VERSION:-}}" > {shlex.quote(state_file.as_posix())}\n'
            '      if [[ "${APP_VERSION:-}" == "v2.0.1" ]]; then\n'
            f'        cp {shlex.quote((work / "config.prod.yaml").as_posix())} {shlex.quote(cfg_seen_on_rollback.as_posix())}\n'
            f'        cp {shlex.quote((work / "docker-compose.yaml").as_posix())} {shlex.quote(compose_seen_on_rollback.as_posix())}\n'
            '      fi\n'
            '      exit 0\n'
            '    fi\n'
            '    if [[ "$arg" == "ps" ]]; then echo "cid-app-1"; exit 0; fi\n'
            '  done\n'
            '  exit 0\n'
            'fi\n'
            'if [[ "$1" == "inspect" ]]; then\n'
            f'  ver="$(cat {shlex.quote(state_file.as_posix())} 2>/dev/null || echo "")"\n'
            '  if [[ "$ver" == "v2.0.2" ]]; then echo "unhealthy"; else echo "healthy"; fi\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n'
        ).encode('utf-8')
    )
    mock_docker.chmod(0o755)

    up_proc = subprocess.run(
        [
            bash_bin,
            '-c',
            'MOCK_DIR=' + shlex.quote(mock_bin.as_posix()) + '; '
            'if command -v cygpath >/dev/null 2>&1; then MOCK_DIR="$(cygpath -u "$MOCK_DIR")"; fi; '
            'export PATH="${MOCK_DIR}:${PATH}"; '
            'export UPGRADE_HEALTH_TIMEOUT=1; '
            f'cd {shlex.quote(work.as_posix())}; '
            f'bash deploy.sh --no-mkdir upgrade --sync-config {shlex.quote(pkg.as_posix())} v2.0.2',
        ],
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
    )
    assert up_proc.returncode != 0
    # Configs MUST have been restored to v2.0.1 BEFORE rollback `dc up` ran!
    assert cfg_seen_on_rollback.read_text(encoding='utf-8') == v201_cfg
    assert compose_seen_on_rollback.read_text(encoding='utf-8') == v201_compose
    assert (work / 'config.prod.yaml').read_text(encoding='utf-8') == v201_cfg
    assert (work / 'docker-compose.yaml').read_text(encoding='utf-8') == v201_compose
    assert 'APP_VERSION=v2.0.1' in test_env.read_text(encoding='utf-8')
    assert list(work.glob('config.prod.yaml.bak.*'))
    assert list(work.glob('docker-compose.yaml.bak.*'))


# ── Review Round 2 regressions (DEPLOY-R2-P3-1, PLAT-R2-P3-3) ────────────────


def test_deploy_r2_p3_1_bad_version_fails_before_sync_upgrade_configs(tmp_path):
    """DEPLOY-R2-P3-1: cmd_upgrade must reject invalid new_version BEFORE touching config.prod.yaml/docker-compose.yaml."""
    bash_bin = _find_bash()
    if bash_bin is None:
        pytest.skip('No working bash interpreter available in test environment')

    work = tmp_path / 'deploy_badver'
    pkg = tmp_path / 'pkg_v202'
    work.mkdir()
    (pkg / 'images').mkdir(parents=True)
    shutil.copy2(REPO_ROOT / 'deploy' / 'intranet' / 'deploy.sh', work / 'deploy.sh')

    v201_cfg = 'sop:\n  group_max_points: 6\n'
    v202_cfg = 'sop:\n  group_max_points: 8\n'
    v201_compose = 'services:\n  app:\n    image: nanhang-preflight-ai:${APP_VERSION}\n'
    v202_compose = 'services:\n  app:\n    image: nanhang-preflight-ai:${APP_VERSION}\n    mem_limit: 4g\n'
    (work / 'config.prod.yaml').write_text(v201_cfg, encoding='utf-8')
    (work / 'docker-compose.yaml').write_text(v201_compose, encoding='utf-8')
    (pkg / 'config.prod.yaml').write_text(v202_cfg, encoding='utf-8')
    (pkg / 'docker-compose.yaml').write_text(v202_compose, encoding='utf-8')
    (pkg / 'images' / 'nanhang-preflight-ai-v2.0.2.tar').write_bytes(b'fake-v202')
    (work / 'data' / 'console').mkdir(parents=True)
    (work / 'logs').mkdir(parents=True)
    test_env = work / '.env'
    test_env.write_text(
        "DATABASE_URL='mysql+pymysql://preflight:realpass@10.0.0.8:2881/preflight?charset=utf8mb4'\n"
        'HIAGENT_API_KEY=real-key\n'
        'SERVICE_TOKEN=test-service-token-v212\n'
        'CONSOLE_ACCESS_PASSWORD=test-console-pass-v212\n'
        'APP_IMAGE=nanhang-preflight-ai\n'
        'APP_VERSION=v2.0.1\n'
        'DATA_DIR=./data\n'
        'LOG_DIR=./logs\n',
        encoding='utf-8',
    )

    mock_bin = work / 'mock_bin'
    mock_bin.mkdir()
    mock_docker = mock_bin / 'docker'
    mock_docker.write_bytes(
        (
            '#!/usr/bin/env bash\n'
            'if [[ "$1" == "compose" && "$2" == "version" ]]; then echo "Docker Compose v2"; exit 0; fi\n'
            'if [[ "$1" == "load" ]]; then echo "Loaded image: nanhang-preflight-ai:bad/tag"; exit 0; fi\n'
            'exit 0\n'
        ).encode('utf-8')
    )
    mock_docker.chmod(0o755)

    def _run_upgrade(extra_args: str):
        return subprocess.run(
            [
                bash_bin,
                '-c',
                'MOCK_DIR=' + shlex.quote(mock_bin.as_posix()) + '; '
                'if command -v cygpath >/dev/null 2>&1; then MOCK_DIR="$(cygpath -u "$MOCK_DIR")"; fi; '
                'export PATH="${MOCK_DIR}:${PATH}"; '
                f'cd {shlex.quote(work.as_posix())}; '
                f'bash deploy.sh --no-mkdir upgrade --sync-config {shlex.quote(pkg.as_posix())} {extra_args}',
            ],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
        )

    # Case 1: explicit invalid CLI arg "bad/version" fails BEFORE sync_upgrade_configs
    r1 = _run_upgrade('"bad/version"')
    assert r1.returncode != 0
    assert (work / 'config.prod.yaml').read_text(encoding='utf-8') == v201_cfg
    assert (work / 'docker-compose.yaml').read_text(encoding='utf-8') == v201_compose
    assert not list(work.glob('config.prod.yaml.bak.*'))

    # Case 2: invalid version parsed from `docker load` output ALSO fails BEFORE sync_upgrade_configs
    r2 = _run_upgrade('')
    assert r2.returncode != 0
    assert (work / 'config.prod.yaml').read_text(encoding='utf-8') == v201_cfg
    assert (work / 'docker-compose.yaml').read_text(encoding='utf-8') == v201_compose
    assert not list(work.glob('config.prod.yaml.bak.*'))


def test_plat_r2_p3_3_basic_auth_unclosed_quote_redaction_and_preamble_trailing_comma():
    """PLAT-R2-P3-3: redact Basic auth & unclosed quoted secrets; guard _strip_trailing_commas against prose [3.5\" 屏]."""
    from time import perf_counter
    from preflight_ai.platform.hiagent_model import _parse_json_dict_with_reason

    # (a) Authorization: Basic <b64> & Proxy-Authorization: Basic <b64> redacted without hurting normal prose
    basic_line = 'Authorization: Basic dXNlcjpzZWNyZXQ= Proxy-Authorization: Basic cHJveHk6cGFzcw=='
    masked_basic = redact_secrets(basic_line)
    assert 'dXNlcjpzZWNyZXQ=' not in masked_basic
    assert 'cHJveHk6cGFzcw==' not in masked_basic
    assert redact_secrets('Basic health check passed') == 'Basic health check passed'

    # Unclosed double/single quoted secret values (e.g. truncated log lines) MUST be redacted in O(n) time
    unclosed_dq = redact_secrets('token="unclosed_secret_value')
    assert 'unclosed_secret_value' not in unclosed_dq and 'token="***' in unclosed_dq
    unclosed_sq = redact_secrets("api_key='unclosed_single_secret")
    assert 'unclosed_single_secret' not in unclosed_sq and "api_key='***" in unclosed_sq

    # Linear time check on long unclosed quoted string
    t0 = perf_counter()
    long_unclosed = redact_secrets('token="' + 'a' * 20000)
    assert (perf_counter() - t0) < 0.05
    assert 'aaaa' not in long_unclosed

    # (b) Preamble prose brackets/braces with stray inch-quote MUST NOT flip quote state in _strip_trailing_commas
    parsed1, reason1 = _parse_json_dict_with_reason('前言 [3.5" 屏] 然后 {"val": "a,}",}')
    assert reason1 == 'ok' and parsed1 == {'val': 'a,}'}

    parsed2, reason2 = _parse_json_dict_with_reason('前言 {注意 3.5" 屏} 然后 {"val": "a,}",}')
    assert reason2 == 'ok' and parsed2 == {'val': 'a,}'}


# ── Review Round 3 regression (R3-P3-1) ──────────────────────────────────────


def test_r3_p3_1_json_proxy_authorization_redacted_with_linear_latency():
    """R3-P3-1: JSON/dict prefixed *authorization headers are redacted while has_authorization flags stay intact in O(N)."""
    from time import perf_counter

    json_payload = json.dumps(
        {
            'Proxy-Authorization': 'Basic cHJveHk6cGFzcw==',
            'X-Custom-Authorization': 'Digest realm="corp", response="deadbeef"',
            'has_authorization': True,
            'has-authorization': False,
        }
    )
    masked_json = redact_secrets(json_payload)
    assert 'cHJveHk6cGFzcw==' not in masked_json
    assert 'deadbeef' not in masked_json
    assert '"Proxy-Authorization": "***"' in masked_json
    assert '"X-Custom-Authorization": "***"' in masked_json
    assert '"has_authorization": true' in masked_json
    assert '"has-authorization": false' in masked_json

    dict_payload = repr({'Proxy-Authorization': 'Basic dXNlcjpwYXNz', 'has_authorization': True})
    masked_dict = redact_secrets(dict_payload)
    assert 'dXNlcjpwYXNz' not in masked_dict
    assert "'Proxy-Authorization': '***'" in masked_dict
    assert "'has_authorization': True" in masked_dict

    unquoted = redact_secrets('Proxy-Authorization=raw-secret-123 has-authorization=true')
    assert 'raw-secret-123' not in unquoted
    assert 'Proxy-Authorization=***' in unquoted
    assert 'has-authorization=true' in unquoted

    # Linear O(N) latency check on long adversarial inputs (no ReDoS backtracking).
    for adv in (
        'proxy-authorization-' * 5000,
        '"' + 'proxy-authorization-' * 5000,
        'a' * 50000 + '!',
        'has_' + 'a' * 50000 + '!',
    ):
        t0 = perf_counter()
        redact_secrets(adv)
        assert (perf_counter() - t0) < 0.15

