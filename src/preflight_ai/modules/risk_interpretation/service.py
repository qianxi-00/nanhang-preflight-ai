import asyncio
from collections import OrderedDict, deque
from dataclasses import dataclass
from hashlib import sha256
import json
import logging
from threading import Event
from time import monotonic, time
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from preflight_ai.contracts.risk_interpretation import (
    RiskErrorCode,
    RiskInterpretRequest,
    RiskInterpretResponse,
    RiskModelOutput,
)
from preflight_ai.modules.risk_interpretation.budget import InputTooLargeError, assemble_budgeted_context
from preflight_ai.modules.risk_interpretation.validator import validate_risk_output
from preflight_ai.platform.hiagent_model import track_hiagent_request
from preflight_ai.platform.logging_setup import sanitize_log_value
from preflight_ai.platform.retry import RetryPolicy, arun_with_retry, asleep_with_cancel, compute_backoff
from preflight_ai.platform.sop_v07_model import (
    CallCancelled,
    ExecutionError,
    TransportError,
    create_structured_model,
)


log = logging.getLogger('preflight.risk')
_MIN_REPAIR_REMAINING_SECONDS = 5.0
_AUDIT_BATCH_SIZE = 50
_AUDIT_FLUSH_INTERVAL_SECONDS = 0.2
_AUDIT_PRUNE_INTERVAL_SECONDS = 600.0
_AUDIT_QUEUE_MAX_BYTES = 32 * 1024 * 1024
_CACHE_KEY_VERSION = 'risk-v3'

SYSTEM_PROMPT = (
    '你是南航航前协作「AI 风险解读」助手。请参考航前风险卡片的极简业务风格，'
    '基于已确认的 flight 与 factors 事实输出可直接展示给乘务长与乘务组的精简风险解读和宣讲要点。\n'
    '严格要求：\n'
    '1. 事实零编造：仅陈述输入 flight 与 factors 中已确认的事实，座位号、舱门号、号位、设备及数值必须与输入完全一致，严禁编造或篡改。\n'
    '2. 极简风格（禁止冗长与机器腔）：\n'
    '   - 严禁出现「命中…规则」「命中…风险」「触发…规则」「触发…因子」「根据系统/规则判定」等后台术语。\n'
    '   - 严禁照抄 rule.ai_prompt 指令，严禁输出 {{...}} 占位符、样板标签（如“风险解读要求：”“建议宣讲要点：”）、ISO 时间戳（如 2026-12-07T04:15:00Z）或冗长的航班号/日期/航线/机型括号（前台卡片标题已展示航班信息，正文直接以“本班…”切入事实即可）。\n'
    '3. 字段篇幅与密度：\n'
    '   - risk_summary：务必极简直给，1 至 2 句（约 30–90 字，多因子叠加不超过 110 字），只写核心确认事实（号位/座位/设备/数值）与 1 句关键影响；不要展开写操作步骤（操作步骤全部放到 briefing_points）。\n'
    '   - briefing_points：单因子优先 2 至 3 条，多因子叠加严格不超过 5 条（1 至 5 条）；每条 1 句实操动作，明确岗位/环节/具体做法；同类事项合并，严禁重复凑数，严禁“航前会通报并明确分工”“发现异常及时报告”这类空洞套话。\n'
    '4. 手册出处严格溯源：\n'
    '   - 若输入提供了非空 knowledge_content，须提取实际依据的 1 至 4 条出处填入 references（有手册名/条款号时优先写如《客舱乘务员手册》3.3.1.5，纯文本条款可直接摘录关键短句，不强求书名号），且每条须严格出自 knowledge_content 原文。\n'
    '   - 若 knowledge_truncated 为 true，说明关联知识因长度上限已做相关度裁剪，仅可依据当前提供的 knowledge_content 片段作答，严禁推测或编造被裁剪省略的条款编号、数值或操作要求。\n'
    '   - 若输入未提供 knowledge_content 或其为空，references 必须为空数组 []，且正文与要点严禁出现任何手册名或多级条款号（如 3.3.1.5）。\n'
    '5. 仅输出符合目标 JSON Schema 的单个 JSON 对象，不要输出任何额外解释文本。'
)

REPAIR_PROMPT = (
    SYSTEM_PROMPT
    + '\n\n上一次输出未通过质量与反幻觉核验。请根据 payload 中的 previous_output 与 violations 逐项修正违规点：'
    '确保 risk_summary 极简精炼（1–2 句、无“命中/触发…规则/风险”等机器腔）、briefing_points 严格控制在 5 条以内且无重复套话、'
    '严格忠实于已确认的 flight、factors 与 knowledge_content，重新输出完整、合规的单个 JSON 对象。'
)


class RiskServiceError(Exception):
    def __init__(
        self,
        status: int,
        code: RiskErrorCode,
        message: str,
        *,
        retryable: bool,
        request_id: str | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable
        self.request_id = request_id


@dataclass(frozen=True)
class _CachedRiskResult:
    risk_summary: str
    briefing_points: tuple[str, ...]
    references: tuple[str, ...]
    knowledge_truncated: bool


class _FairAsyncSemaphore:
    """Strict FIFO async semaphore eliminating barging/starvation under burst concurrency."""

    def __init__(self, limit: int):
        self._limit = max(1, int(limit))
        self._available = self._limit
        self._waiters: deque[asyncio.Future[None]] = deque()

    async def acquire(self, timeout: float) -> None:
        if self._available > 0 and not self._waiters:
            self._available -= 1
            return
        if timeout <= 0:
            raise TimeoutError
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        self._waiters.append(fut)
        try:
            await asyncio.wait_for(fut, timeout=timeout)
        except BaseException:
            if not fut.done():
                fut.cancel()
                try:
                    self._waiters.remove(fut)
                except ValueError:
                    pass
            elif not fut.cancelled() and fut.exception() is None:
                # Permit was handed to this waiter right as timeout/cancel fired; hand it on cleanly.
                self.release()
            raise

    def release(self) -> None:
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
                return
        self._available = min(self._limit, self._available + 1)


def _compute_cache_key(
    *,
    fact_payload: dict[str, Any],
    knowledge_content: str,
    knowledge_truncated: bool,
    model_tag: str,
) -> str:
    canonical = {
        'v': _CACHE_KEY_VERSION,
        'model': model_tag,
        'rule': fact_payload['rule'],
        'knowledge_sha256': sha256(knowledge_content.encode('utf-8')).hexdigest() if knowledge_content else '',
        'knowledge_truncated': bool(knowledge_truncated),
        'flight': fact_payload['flight'],
        'factors': fact_payload['factors'],
    }
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return sha256(encoded).hexdigest()


class RiskInterpretationService:
    """High-concurrency async AI risk interpretation orchestrator with LRU cache, singleflight & async audit batching."""

    def __init__(self, settings, *, model=None, run_store=None):
        self.settings = settings
        self._owns_model = model is None
        self._run_store = run_store
        if model is not None:
            self._model = model
        else:
            backend_override = getattr(settings, 'risk_interpretation_model_backend', None)
            model_settings = (
                settings.model_copy(update={'model_backend': backend_override})
                if backend_override
                else settings
            )
            self._model = create_structured_model(model_settings)

        self._max_concurrency = max(1, int(settings.risk_interpretation_max_concurrency))
        self._cache_max_entries = max(0, int(getattr(settings, 'risk_interpretation_cache_max_entries', 2048)))
        self._cache_ttl_seconds = max(0.0, float(getattr(settings, 'risk_interpretation_cache_ttl_seconds', 600.0)))
        self._audit_queue_max_size = max(1, int(getattr(settings, 'risk_interpretation_audit_queue_max_size', 2000)))
        self._audit_retention_days = max(0, int(getattr(settings, 'risk_interpretation_audit_retention_days', 30)))
        self._audit_max_rows = max(0, int(getattr(settings, 'risk_interpretation_audit_max_rows', 50_000)))

        route = settings.capability_route('risk_interpretation') if hasattr(settings, 'capability_route') else None
        resolved_model = (
            getattr(self._model, 'model_name', '')
            or (route.model_name if route is not None else '')
            or getattr(settings, 'model_name', '')
        )
        resolved_backend = route.backend if route is not None else getattr(settings, 'model_backend', '')
        resolved_thinking = (route.thinking if route is not None else None) or ''
        self._model_tag = f'{type(self._model).__name__}:{resolved_backend}:{resolved_model}:{resolved_thinking}'
        self._cache: OrderedDict[str, tuple[float, _CachedRiskResult]] = OrderedDict()

        # Event-loop-bound primitives (rebound automatically across separate asyncio.run() calls in tests).
        self._bound_loop: asyncio.AbstractEventLoop | None = None
        self._semaphore: _FairAsyncSemaphore | None = None
        self._inflight: dict[str, asyncio.Future[_CachedRiskResult]] = {}
        self._audit_queue: asyncio.Queue[tuple[dict[str, Any], int] | None] | None = None
        self._audit_queue_max_bytes: int = _AUDIT_QUEUE_MAX_BYTES
        self._audit_queue_bytes: int = 0
        self._audit_task: asyncio.Task[None] | None = None
        self._last_audit_prune: float = 0.0
        self._audit_dropped_count: int = 0

    def _ensure_loop_state(self) -> tuple[_FairAsyncSemaphore, dict[str, asyncio.Future[_CachedRiskResult]]]:
        loop = asyncio.get_running_loop()
        if self._bound_loop is not loop or self._semaphore is None:
            self._bound_loop = loop
            self._semaphore = _FairAsyncSemaphore(self._max_concurrency)
            self._inflight = {}
            self._audit_queue = None
            self._audit_queue_bytes = 0
            self._audit_task = None
        return self._semaphore, self._inflight

    def _ensure_audit_worker(self) -> asyncio.Queue[tuple[dict[str, Any], int] | None] | None:
        if self._run_store is None or not getattr(self.settings, 'risk_interpretation_record_history', True):
            return None
        loop = asyncio.get_running_loop()
        if self._bound_loop is not loop:
            self._ensure_loop_state()
        if self._audit_queue is None:
            self._audit_queue = asyncio.Queue(maxsize=self._audit_queue_max_size)
            self._audit_queue_bytes = 0
        if self._audit_task is None or self._audit_task.done():
            self._audit_task = loop.create_task(self._audit_writer_loop(self._audit_queue))
        return self._audit_queue

    @staticmethod
    def _estimate_audit_item_bytes(item: dict[str, Any]) -> int:
        total = 512
        for key in ('request_payload', 'response_payload'):
            val = item.get(key)
            if val is not None:
                try:
                    total += len(json.dumps(val, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
                except (TypeError, ValueError):
                    total += 4096
        return total

    def _cache_get(self, key: str) -> _CachedRiskResult | None:
        if self._cache_max_entries <= 0 or self._cache_ttl_seconds <= 0:
            return None
        entry = self._cache.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if expires_at <= monotonic():
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return value

    def _cache_put(self, key: str, value: _CachedRiskResult) -> None:
        if self._cache_max_entries <= 0 or self._cache_ttl_seconds <= 0:
            return
        self._cache[key] = (monotonic() + self._cache_ttl_seconds, value)
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_max_entries:
            self._cache.popitem(last=False)

    def _flush_audit_batch_sync(self, batch: list[dict[str, Any]]) -> None:
        if not batch or self._run_store is None:
            return
        try:
            if hasattr(self._run_store, 'record_runs_batch'):
                self._run_store.record_runs_batch(batch)
            else:
                for item in batch:
                    self._run_store.record_run(**item)
        except Exception as exc:
            log.warning(
                'risk_history_batch_write_failed batch_size=%d error_type=%s',
                len(batch),
                type(exc).__name__,
                exc_info=True,
            )
            return

        now = monotonic()
        if (
            (self._audit_retention_days > 0 or self._audit_max_rows > 0)
            and hasattr(self._run_store, 'prune_old_runs')
            and (self._last_audit_prune == 0.0 or now - self._last_audit_prune >= _AUDIT_PRUNE_INTERVAL_SECONDS)
        ):
            self._last_audit_prune = now
            try:
                self._run_store.prune_old_runs(
                    retention_days=self._audit_retention_days,
                    max_rows=self._audit_max_rows,
                )
            except Exception as exc:
                log.warning('risk_history_prune_failed error_type=%s', type(exc).__name__, exc_info=True)

    async def _audit_writer_loop(self, queue: asyncio.Queue[tuple[dict[str, Any], int] | None]) -> None:
        batch: list[dict[str, Any]] = []
        stop = False
        while not stop:
            try:
                if not batch:
                    entry = await queue.get()
                else:
                    entry = await asyncio.wait_for(queue.get(), timeout=_AUDIT_FLUSH_INTERVAL_SECONDS)
            except TimeoutError:
                if batch:
                    await asyncio.to_thread(self._flush_audit_batch_sync, batch)
                    batch = []
                continue
            except asyncio.CancelledError:
                break

            if entry is None:
                stop = True
            else:
                item, item_bytes = entry
                self._audit_queue_bytes = max(0, self._audit_queue_bytes - item_bytes)
                batch.append(item)

            while not stop and len(batch) < _AUDIT_BATCH_SIZE:
                try:
                    nxt = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if nxt is None:
                    stop = True
                    break
                nxt_item, nxt_bytes = nxt
                self._audit_queue_bytes = max(0, self._audit_queue_bytes - nxt_bytes)
                batch.append(nxt_item)

            if batch and (stop or len(batch) >= _AUDIT_BATCH_SIZE):
                await asyncio.to_thread(self._flush_audit_batch_sync, batch)
                batch = []

        # Final drain of anything still buffered in the queue on shutdown
        while True:
            try:
                rem = queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if rem is not None:
                rem_item, rem_bytes = rem
                self._audit_queue_bytes = max(0, self._audit_queue_bytes - rem_bytes)
                batch.append(rem_item)
                if len(batch) >= _AUDIT_BATCH_SIZE:
                    await asyncio.to_thread(self._flush_audit_batch_sync, batch)
                    batch = []
        if batch:
            await asyncio.to_thread(self._flush_audit_batch_sync, batch)
        self._audit_queue_bytes = 0

    async def record_run_best_effort(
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
    ) -> None:
        queue = self._ensure_audit_worker()
        if queue is None:
            return
        # Never persist 256KB request bodies for 422/429 rejection storms.
        stored_request_payload = None if http_status in (422, 429) else request_payload
        item: dict[str, Any] = {
            'request_id': sanitize_log_value(request_id),
            'rule_id': sanitize_log_value(rule_id),
            'rule_name': sanitize_log_value(rule_name),
            'flight_no': sanitize_log_value(flight_no),
            'flight_date': sanitize_log_value(flight_date),
            'status': status,
            'http_status': http_status,
            'error_code': error_code,
            'retryable': retryable,
            'knowledge_truncated': knowledge_truncated,
            'processing_duration_ms': processing_duration_ms,
            'request_payload': stored_request_payload,
            'response_payload': response_payload,
            'created_at': time(),
        }
        item_bytes = self._estimate_audit_item_bytes(item)
        if self._audit_queue_bytes + item_bytes > self._audit_queue_max_bytes:
            self._audit_dropped_count += 1
            if self._audit_dropped_count == 1 or self._audit_dropped_count % 100 == 0:
                log.warning(
                    'risk_history_queue_byte_limit_exceeded dropped_total=%d queued_bytes=%d max_bytes=%d',
                    self._audit_dropped_count,
                    self._audit_queue_bytes,
                    self._audit_queue_max_bytes,
                )
            return
        try:
            queue.put_nowait((item, item_bytes))
            self._audit_queue_bytes += item_bytes
        except asyncio.QueueFull:
            self._audit_dropped_count += 1
            if self._audit_dropped_count == 1 or self._audit_dropped_count % 100 == 0:
                log.warning(
                    'risk_history_queue_full dropped_total=%d queue_max=%d',
                    self._audit_dropped_count,
                    self._audit_queue_max_size,
                )

    async def flush_audit_queue(self, timeout: float = 5.0) -> None:
        task = self._audit_task
        queue = self._audit_queue
        if task is None or queue is None:
            return
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if self._bound_loop is not None and current_loop is not None and self._bound_loop is not current_loop:
            self._audit_task = None
            self._audit_queue = None
            return
        if not task.done():
            try:
                queue.put_nowait(None)
            except asyncio.QueueFull:
                try:
                    evicted = queue.get_nowait()
                    if evicted is not None:
                        self._audit_queue_bytes = max(0, self._audit_queue_bytes - evicted[1])
                except asyncio.QueueEmpty:
                    pass
                try:
                    queue.put_nowait(None)
                except asyncio.QueueFull:
                    pass
            try:
                await asyncio.wait_for(task, timeout=timeout)
            except TimeoutError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            except Exception as exc:
                log.warning('risk_history_flush_failed error_type=%s', type(exc).__name__, exc_info=True)
        self._audit_task = None
        self._audit_queue = None
        self._audit_queue_bytes = 0

    async def aclose(self) -> None:
        await self.flush_audit_queue()
        if self._owns_model and self._model is not None:
            if hasattr(self._model, 'aclose') and callable(self._model.aclose):
                await self._model.aclose()
            elif hasattr(self._model, 'close') and callable(self._model.close):
                self._model.close()
        if self._run_store is not None and hasattr(self._run_store, 'close') and callable(self._run_store.close):
            self._run_store.close()

    def close(self) -> None:
        if self._owns_model and self._model is not None and hasattr(self._model, 'close'):
            self._model.close()
        if self._run_store is not None and hasattr(self._run_store, 'close') and callable(self._run_store.close):
            self._run_store.close()

    async def _invoke_model(
        self,
        *,
        key: str,
        prompt: str,
        payload: dict[str, Any],
        remaining: float,
        tracker: dict[str, Any] | None = None,
        max_submissions: int | None = None,
    ) -> RiskModelOutput:
        if remaining <= 0:
            raise RiskServiceError(
                504,
                'MODEL_TIMEOUT',
                '风险解读处理超时，请稍后重试或点击重新生成。',
                retryable=True,
            )

        call_deadline = monotonic() + remaining
        use_native_async = hasattr(self._model, 'ainvoke') and callable(self._model.ainvoke)
        max_retries = max(0, int(getattr(self.settings, 'risk_interpretation_model_retries', 3)))
        policy = RetryPolicy(
            max_retries=max_retries,
            base_delay=0.4,
            max_delay=4.0,
            min_remaining_seconds=2.0,
        )

        async def _attempt_once() -> RiskModelOutput:
            left = call_deadline - monotonic()
            if left <= 0:
                raise TransportError('MODEL_TIMEOUT')
            cancel_event = asyncio.Event() if use_native_async else Event()
            before_subs = tracker['submissions'] if tracker is not None else 0

            def _call_sync() -> RiskModelOutput:
                return self._model(
                    key,
                    prompt,
                    payload,
                    RiskModelOutput,
                    timeout=left,
                    output_tokens=self.settings.risk_interpretation_output_tokens,
                    capability='risk_interpretation',
                    cancel_event=cancel_event,
                )

            try:
                if use_native_async:
                    coro = self._model.ainvoke(
                        key,
                        prompt,
                        payload,
                        RiskModelOutput,
                        timeout=left,
                        output_tokens=self.settings.risk_interpretation_output_tokens,
                        capability='risk_interpretation',
                        cancel_event=cancel_event,
                    )
                    return await asyncio.wait_for(coro, timeout=left)
                return await asyncio.wait_for(asyncio.to_thread(_call_sync), timeout=left)
            except TimeoutError:
                cancel_event.set()
                raise TransportError('MODEL_TIMEOUT') from None
            except asyncio.CancelledError:
                cancel_event.set()
                raise
            finally:
                if tracker is not None and tracker['submissions'] == before_subs:
                    tracker['submissions'] += 1

        def _is_retryable_invoke_error(exc: Exception) -> bool:
            # Cap total upstream submissions across transport retries + 504 async fallbacks.
            if tracker is not None and max_submissions is not None and tracker['submissions'] >= max_submissions:
                return False
            # Never blindly retry MODEL_INVALID_OUTPUT here; interpret()'s REPAIR_PROMPT loop owns it.
            return (
                isinstance(exc, TransportError)
                or (isinstance(exc, ExecutionError) and exc.code == 'MODEL_REQUEST_REJECTED' and exc.retryable)
            )

        try:
            result = await arun_with_retry(
                _attempt_once,
                policy=policy,
                is_retryable=_is_retryable_invoke_error,
                remaining_fn=lambda: max(0.0, call_deadline - monotonic()),
                on_retry=lambda attempt, delay, exc: log.warning(
                    'risk_model_retry key=%s attempt=%d delay=%.2f code=%s',
                    sanitize_log_value(key),
                    attempt,
                    delay,
                    getattr(exc, 'code', type(exc).__name__),
                ),
            )
        except asyncio.CancelledError:
            raise
        except CallCancelled:
            raise RiskServiceError(
                504,
                'MODEL_TIMEOUT',
                '风险解读处理超时，请稍后重试或点击重新生成。',
                retryable=True,
            ) from None
        except TransportError as exc:
            if exc.code == 'MODEL_TIMEOUT':
                raise RiskServiceError(
                    504,
                    'MODEL_TIMEOUT',
                    '风险解读处理超时，请稍后重试或点击重新生成。',
                    retryable=True,
                ) from None
            raise RiskServiceError(
                502,
                'MODEL_CALL_FAILED',
                '模型服务调用失败，请稍后重试或点击重新生成。',
                retryable=True,
            ) from None
        except ExecutionError as exc:
            if exc.code == 'MODEL_NOT_CONFIGURED':
                raise RiskServiceError(
                    503,
                    'SERVICE_UNAVAILABLE',
                    '风险解读模型网关配置暂不可用，请稍后重试。',
                    retryable=True,
                ) from None
            if exc.code == 'MODEL_TIMEOUT':
                raise RiskServiceError(
                    504,
                    'MODEL_TIMEOUT',
                    '风险解读处理超时，请稍后重试或点击重新生成。',
                    retryable=True,
                ) from None
            if exc.code == 'MODEL_INVALID_OUTPUT':
                raise
            raise RiskServiceError(
                502,
                'MODEL_CALL_FAILED',
                '模型服务调用失败，请稍后重试或点击重新生成。',
                retryable=True,
            ) from None
        except RiskServiceError:
            raise
        except Exception as exc:
            log.error(
                'risk_model_unexpected_error key=%s error_type=%s',
                sanitize_log_value(key),
                type(exc).__name__,
                exc_info=True,
            )
            raise RiskServiceError(
                502,
                'MODEL_CALL_FAILED',
                '模型服务调用失败，请稍后重试或点击重新生成。',
                retryable=True,
            ) from exc

        if isinstance(result, RiskModelOutput):
            return result
        if isinstance(result, dict):
            try:
                return RiskModelOutput.model_validate(result)
            except ValidationError:
                raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True) from None
        raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)

    def _build_response(
        self,
        *,
        req_id: str,
        request: RiskInterpretRequest,
        cached: _CachedRiskResult,
        started: float,
    ) -> RiskInterpretResponse:
        duration_ms = max(0, int(round((monotonic() - started) * 1000)))
        return RiskInterpretResponse(
            request_id=req_id,
            rule_id=request.rule.rule_id,
            flight_no=request.flight.flight_no,
            flight_date=request.flight.flight_date,
            data_as_of=request.flight.data_as_of,
            risk_summary=cached.risk_summary,
            briefing_points=list(cached.briefing_points),
            references=list(cached.references),
            knowledge_truncated=cached.knowledge_truncated,
            processing_duration_ms=duration_ms,
        )

    async def interpret(
        self,
        request: RiskInterpretRequest,
        *,
        request_id: str | None = None,
    ) -> RiskInterpretResponse:
        req_id = request_id or request.request_id or f'req-{uuid4().hex}'
        started = monotonic()
        deadline = started + float(self.settings.risk_interpretation_timeout_seconds)
        knowledge_truncated = False
        attempts = 0
        outcome = 'ok'
        error_type = '-'
        cache_status = 'miss'

        try:
            try:
                budgeted = assemble_budgeted_context(
                    request,
                    context_budget_bytes=self.settings.risk_interpretation_context_budget_bytes,
                    fact_max_bytes=self.settings.risk_interpretation_fact_max_bytes,
                    knowledge_max_bytes=self.settings.risk_interpretation_knowledge_max_bytes,
                )
            except InputTooLargeError as exc:
                effective_limit = min(
                    int(self.settings.risk_interpretation_fact_max_bytes),
                    int(self.settings.risk_interpretation_context_budget_bytes),
                )
                raise RiskServiceError(
                    422,
                    'INPUT_TOO_LARGE',
                    str(exc) or f'事实源数据（flight 与 factors）超出 {effective_limit} 字节安全输入预算，请精简冗余字段后重试。',
                    retryable=False,
                    request_id=req_id,
                ) from None

            knowledge_truncated = budgeted.knowledge_truncated
            semaphore, inflight = self._ensure_loop_state()
            cache_key = _compute_cache_key(
                fact_payload=budgeted.fact_payload,
                knowledge_content=budgeted.knowledge_content,
                knowledge_truncated=budgeted.knowledge_truncated,
                model_tag=self._model_tag,
            )

            # 1. Process-local LRU cache hit (<2ms)
            cached = self._cache_get(cache_key)
            if cached is not None:
                cache_status = 'hit'
                response = self._build_response(req_id=req_id, request=request, cached=cached, started=started)
                await self.record_run_best_effort(
                    request_id=req_id,
                    rule_id=request.rule.rule_id,
                    rule_name=request.rule.rule_name,
                    flight_no=request.flight.flight_no,
                    flight_date=request.flight.flight_date,
                    status='succeeded',
                    http_status=200,
                    knowledge_truncated=cached.knowledge_truncated,
                    processing_duration_ms=response.processing_duration_ms,
                    request_payload=request.model_dump(mode='json'),
                    response_payload=response.model_dump(mode='json'),
                )
                return response

            # 2. Singleflight coalescing for concurrent identical requests
            existing_future = inflight.get(cache_key)
            if existing_future is not None:
                cache_status = 'coalesced'
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise RiskServiceError(
                        504,
                        'MODEL_TIMEOUT',
                        '风险解读处理超时，请稍后重试或点击重新生成。',
                        retryable=True,
                        request_id=req_id,
                    )
                try:
                    shared_result = await asyncio.wait_for(asyncio.shield(existing_future), timeout=remaining)
                except TimeoutError:
                    raise RiskServiceError(
                        504,
                        'MODEL_TIMEOUT',
                        '风险解读处理超时，请稍后重试或点击重新生成。',
                        retryable=True,
                        request_id=req_id,
                    ) from None
                except RiskServiceError as exc:
                    raise RiskServiceError(
                        exc.status,
                        exc.code,
                        exc.message,
                        retryable=exc.retryable,
                        request_id=req_id,
                    ) from None
                response = self._build_response(req_id=req_id, request=request, cached=shared_result, started=started)
                await self.record_run_best_effort(
                    request_id=req_id,
                    rule_id=request.rule.rule_id,
                    rule_name=request.rule.rule_name,
                    flight_no=request.flight.flight_no,
                    flight_date=request.flight.flight_date,
                    status='succeeded',
                    http_status=200,
                    knowledge_truncated=shared_result.knowledge_truncated,
                    processing_duration_ms=response.processing_duration_ms,
                    request_payload=request.model_dump(mode='json'),
                    response_payload=response.model_dump(mode='json'),
                )
                return response

            # 3. Singleflight leader: acquire strict FIFO semaphore, invoke model, release BEFORE audit write!
            loop = asyncio.get_running_loop()
            leader_future: asyncio.Future[_CachedRiskResult] = loop.create_future()
            inflight[cache_key] = leader_future

            # Order shared rule + knowledge prefix ahead of per-flight variable payload for KV Prefix Cache hits.
            base_payload: dict[str, Any] = {
                'rule': budgeted.fact_payload['rule'],
                'knowledge_content': budgeted.knowledge_content or None,
                'knowledge_truncated': budgeted.knowledge_truncated,
                'flight': budgeted.fact_payload['flight'],
                'factors': budgeted.fact_payload['factors'],
            }

            try:
                queue_timeout = min(
                    float(self.settings.risk_interpretation_queue_wait_seconds),
                    max(0.0, deadline - monotonic()),
                )
                try:
                    await semaphore.acquire(queue_timeout)
                except TimeoutError:
                    raise RiskServiceError(
                        429,
                        'RATE_LIMITED',
                        '当前风险解读并发请求过多，请稍后退避重试。',
                        retryable=True,
                        request_id=req_id,
                    ) from None

                result_obj: _CachedRiskResult | None = None
                try:
                    max_model_retries = max(0, int(getattr(self.settings, 'risk_interpretation_model_retries', 3)))
                    max_retries = max(0, int(self.settings.risk_interpretation_validation_retries))
                    max_upstream_submissions = max(1, max(max_model_retries, max_retries) + 1)
                    repair_policy = RetryPolicy(
                        max_retries=max_retries,
                        base_delay=0.3,
                        max_delay=2.0,
                        min_remaining_seconds=_MIN_REPAIR_REMAINING_SECONDS,
                    )
                    prompt = SYSTEM_PROMPT
                    payload = base_payload
                    call_key = f'risk:{request.rule.rule_id}'

                    with track_hiagent_request() as tracker:
                        while True:
                            attempts += 1
                            remaining = deadline - monotonic()
                            previous_output: dict[str, Any] | None = None
                            violations: tuple[str, ...] = ()

                            try:
                                raw_output = await self._invoke_model(
                                    key=call_key,
                                    prompt=prompt,
                                    payload=payload,
                                    remaining=remaining,
                                    tracker=tracker,
                                    max_submissions=max_upstream_submissions,
                                )
                            except ExecutionError as exc:
                                if exc.code != 'MODEL_INVALID_OUTPUT':
                                    raise RiskServiceError(
                                        502,
                                        'MODEL_CALL_FAILED',
                                        '模型服务调用失败，请稍后重试或点击重新生成。',
                                        retryable=True,
                                        request_id=req_id,
                                    ) from None
                                violations = ('输出格式错误：模型未返回符合目标结构的 JSON 对象。',)
                            else:
                                validation = validate_risk_output(raw_output, request, budgeted)
                                if validation.ok and validation.cleaned is not None:
                                    result_obj = _CachedRiskResult(
                                        risk_summary=validation.cleaned.risk_summary,
                                        briefing_points=tuple(validation.cleaned.briefing_points),
                                        references=tuple(validation.cleaned.references),
                                        knowledge_truncated=budgeted.knowledge_truncated,
                                    )
                                    break
                                previous_output = raw_output.model_dump(mode='json')
                                violations = validation.violations

                            remaining_after = deadline - monotonic()
                            if (
                                attempts <= max_retries
                                and tracker['submissions'] < max_upstream_submissions
                                and remaining_after >= _MIN_REPAIR_REMAINING_SECONDS
                            ):
                                delay = compute_backoff(
                                    attempts - 1,
                                    policy=repair_policy,
                                    remaining=max(0.0, remaining_after - _MIN_REPAIR_REMAINING_SECONDS),
                                )
                                if delay > 0:
                                    await asleep_with_cancel(delay)
                                if deadline - monotonic() > 0:
                                    prompt = REPAIR_PROMPT
                                    payload = {
                                        **base_payload,
                                        'previous_output': previous_output,
                                        'violations': list(violations),
                                    }
                                    continue

                            log.warning(
                                'risk_validation_failed request_id=%s rule_id=%s attempts=%d violations=%d',
                                sanitize_log_value(req_id),
                                sanitize_log_value(request.rule.rule_id),
                                attempts,
                                len(violations),
                            )
                            raise RiskServiceError(
                                502,
                                'VALIDATION_FAILED',
                                '模型输出未通过反幻觉事实核验，请稍后重试或点击重新生成。',
                                retryable=True,
                                request_id=req_id,
                            )
                finally:
                    # Release concurrency permit immediately BEFORE audit logging!
                    semaphore.release()

                assert result_obj is not None
                self._cache_put(cache_key, result_obj)
                if not leader_future.done():
                    leader_future.set_result(result_obj)
            except asyncio.CancelledError:
                if not leader_future.done():
                    leader_future.set_exception(
                        RiskServiceError(
                            503,
                            'SERVICE_UNAVAILABLE',
                            '并发风险解读请求已取消，请稍后重试。',
                            retryable=True,
                        )
                    )
                    # Retrieve exception once to silence "Future exception was never retrieved" when unshared.
                    leader_future.exception()
                raise
            except BaseException as exc:
                if not leader_future.done():
                    leader_future.set_exception(exc)
                    # Retrieve exception once to silence "Future exception was never retrieved" when unshared.
                    leader_future.exception()
                raise
            finally:
                if inflight.get(cache_key) is leader_future:
                    del inflight[cache_key]

            response = self._build_response(req_id=req_id, request=request, cached=result_obj, started=started)
            await self.record_run_best_effort(
                request_id=req_id,
                rule_id=request.rule.rule_id,
                rule_name=request.rule.rule_name,
                flight_no=request.flight.flight_no,
                flight_date=request.flight.flight_date,
                status='succeeded',
                http_status=200,
                knowledge_truncated=result_obj.knowledge_truncated,
                processing_duration_ms=response.processing_duration_ms,
                request_payload=request.model_dump(mode='json'),
                response_payload=response.model_dump(mode='json'),
            )
            return response
        except RiskServiceError as exc:
            outcome = exc.code
            error_type = type(exc).__name__
            if exc.request_id is None:
                exc.request_id = req_id
            duration_ms = max(0, int(round((monotonic() - started) * 1000)))
            await self.record_run_best_effort(
                request_id=exc.request_id,
                rule_id=request.rule.rule_id,
                rule_name=request.rule.rule_name,
                flight_no=request.flight.flight_no,
                flight_date=request.flight.flight_date,
                status='failed',
                http_status=exc.status,
                error_code=exc.code,
                retryable=exc.retryable,
                knowledge_truncated=knowledge_truncated,
                processing_duration_ms=duration_ms,
                request_payload=None if exc.status in (422, 429) else request.model_dump(mode='json'),
                response_payload={
                    'code': exc.code,
                    'message': exc.message,
                    'request_id': exc.request_id,
                    'retryable': exc.retryable,
                },
            )
            raise
        except Exception as exc:
            outcome = 'INTERNAL_ERROR'
            error_type = type(exc).__name__
            raise
        finally:
            duration_ms = int(round((monotonic() - started) * 1000))
            log.info(
                'risk_interpret request_id=%s flight_id=%s flight_no=%s rule_id=%s '
                'factor_count=%d knowledge_truncated=%s attempts=%d cache=%s duration_ms=%d outcome=%s error_type=%s',
                sanitize_log_value(req_id),
                sanitize_log_value(request.flight.flight_id or '-'),
                sanitize_log_value(request.flight.flight_no),
                sanitize_log_value(request.rule.rule_id),
                len(request.factors),
                knowledge_truncated,
                attempts,
                cache_status,
                duration_ms,
                outcome,
                error_type,
            )
