import asyncio
import logging
from threading import Event
from time import monotonic
from typing import Any
from uuid import uuid4

from preflight_ai.contracts.risk_interpretation import (
    RiskErrorCode,
    RiskInterpretRequest,
    RiskInterpretResponse,
    RiskModelOutput,
)
from preflight_ai.modules.risk_interpretation.budget import InputTooLargeError, assemble_budgeted_context
from preflight_ai.modules.risk_interpretation.validator import validate_risk_output
from preflight_ai.platform.sop_v07_model import (
    CallCancelled,
    ExecutionError,
    TransportError,
    create_structured_model,
)


log = logging.getLogger('preflight.risk')
_MIN_REPAIR_REMAINING_SECONDS = 5.0

SYSTEM_PROMPT = (
    '你是南航航前协作「AI 风险解读」助手。请基于已确认的航班背景、命中的风险规则和单因子源数据，'
    '输出供乘务长及乘务组在航前协作会阅读的风险展示内容与建议宣讲要点。\n'
    '严格要求：\n'
    '1. 事实零编造：仅陈述输入 flight 与 factors 中已确认的事实，严禁编造或篡改任何座位号、舱门号、号位代号、人员、设备故障或数值指标。\n'
    '2. 提示词仅作指导：rule.ai_prompt 用于明确表达侧重点，严禁原样复述其指令语句，严禁输出 {{...}} 占位符或“风险解读要求：”“建议宣讲要点：”等样板标签。\n'
    '3. 输出内容精炼可执行：risk_summary 为一段非空中文风险摘要（写明命中事实、关键数值与业务影响）；'
    'briefing_points 为 1 至 8 条面向岗位分工与会中宣讲的非空要点。\n'
    '4. 手册出处严格溯源：若输入未提供 knowledge_content 或其为空，references 必须为空数组 []，且正文与要点中严禁出现任何手册名或多级条款号（如 3.3.1.5）；'
    '若提供了 knowledge_content，references 与正文引用的条款号必须严格出自该 knowledge_content 原文。\n'
    '5. 仅输出符合目标 JSON Schema 的单个 JSON 对象，不要输出任何额外解释文本。'
)

REPAIR_PROMPT = (
    SYSTEM_PROMPT
    + '\n\n上一次输出未通过反幻觉核验。请根据 payload 中的 previous_output 与 violations 逐项修正违规点，'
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


class RiskInterpretationService:
    """Stateless synchronous AI risk interpretation orchestrator."""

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
        self._semaphore = asyncio.Semaphore(settings.risk_interpretation_max_concurrency)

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
        if self._run_store is None or not getattr(self.settings, 'risk_interpretation_record_history', True):
            return
        try:
            await asyncio.to_thread(
                self._run_store.record_run,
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
            )
        except Exception as exc:
            log.warning(
                'risk_history_write_failed request_id=%s error_type=%s',
                request_id,
                type(exc).__name__,
            )

    def close(self) -> None:
        if self._owns_model and self._model is not None and hasattr(self._model, 'close'):
            self._model.close()

    async def _invoke_model(
        self,
        *,
        key: str,
        prompt: str,
        payload: dict[str, Any],
        remaining: float,
    ) -> RiskModelOutput:
        if remaining <= 0:
            raise RiskServiceError(
                504,
                'MODEL_TIMEOUT',
                '风险解读处理超时，请稍后重试或点击重新生成。',
                retryable=True,
            )

        cancel_event = Event()

        def _call() -> RiskModelOutput:
            return self._model(
                key,
                prompt,
                payload,
                RiskModelOutput,
                timeout=remaining,
                output_tokens=self.settings.risk_interpretation_output_tokens,
                capability='risk_interpretation',
                cancel_event=cancel_event,
            )

        try:
            result = await asyncio.wait_for(asyncio.to_thread(_call), timeout=remaining)
        except TimeoutError:
            cancel_event.set()
            raise RiskServiceError(
                504,
                'MODEL_TIMEOUT',
                '风险解读处理超时，请稍后重试或点击重新生成。',
                retryable=True,
            ) from None
        except asyncio.CancelledError:
            cancel_event.set()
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
            raise RiskServiceError(
                502,
                'MODEL_CALL_FAILED',
                '模型服务调用失败，请稍后重试或点击重新生成。',
                retryable=True,
            ) from exc

        if isinstance(result, RiskModelOutput):
            return result
        if isinstance(result, dict):
            return RiskModelOutput.model_validate(result)
        raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)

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

        try:
            try:
                budgeted = assemble_budgeted_context(
                    request,
                    context_budget_bytes=self.settings.risk_interpretation_context_budget_bytes,
                    fact_max_bytes=self.settings.risk_interpretation_fact_max_bytes,
                    knowledge_max_bytes=self.settings.risk_interpretation_knowledge_max_bytes,
                )
            except InputTooLargeError:
                raise RiskServiceError(
                    422,
                    'INPUT_TOO_LARGE',
                    '事实源数据（flight 与 factors）超出 32k 安全输入预算，请精简冗余字段后重试。',
                    retryable=False,
                    request_id=req_id,
                ) from None

            knowledge_truncated = budgeted.knowledge_truncated
            base_payload: dict[str, Any] = {
                **budgeted.fact_payload,
                'knowledge_content': budgeted.knowledge_content or None,
                'knowledge_truncated': budgeted.knowledge_truncated,
            }

            if not self._semaphore.locked():
                await self._semaphore.acquire()
            else:
                queue_timeout = min(
                    float(self.settings.risk_interpretation_queue_wait_seconds),
                    max(0.0, deadline - monotonic()),
                )
                if queue_timeout <= 0:
                    raise RiskServiceError(
                        429,
                        'RATE_LIMITED',
                        '当前风险解读并发请求过多，请稍后退避重试。',
                        retryable=True,
                        request_id=req_id,
                    )
                try:
                    await asyncio.wait_for(self._semaphore.acquire(), timeout=queue_timeout)
                except TimeoutError:
                    raise RiskServiceError(
                        429,
                        'RATE_LIMITED',
                        '当前风险解读并发请求过多，请稍后退避重试。',
                        retryable=True,
                        request_id=req_id,
                    ) from None

            try:
                max_retries = int(self.settings.risk_interpretation_validation_retries)
                prompt = SYSTEM_PROMPT
                payload = base_payload
                call_key = f'risk:{request.rule.rule_id}'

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
                            duration_ms = max(0, int(round((monotonic() - started) * 1000)))
                            response = RiskInterpretResponse(
                                request_id=req_id,
                                rule_id=request.rule.rule_id,
                                flight_no=request.flight.flight_no,
                                flight_date=request.flight.flight_date,
                                data_as_of=request.flight.data_as_of,
                                risk_summary=validation.cleaned.risk_summary,
                                briefing_points=validation.cleaned.briefing_points,
                                references=validation.cleaned.references,
                                knowledge_truncated=budgeted.knowledge_truncated,
                                processing_duration_ms=duration_ms,
                            )
                            await self.record_run_best_effort(
                                request_id=req_id,
                                rule_id=request.rule.rule_id,
                                rule_name=request.rule.rule_name,
                                flight_no=request.flight.flight_no,
                                flight_date=request.flight.flight_date,
                                status='succeeded',
                                http_status=200,
                                knowledge_truncated=budgeted.knowledge_truncated,
                                processing_duration_ms=duration_ms,
                                request_payload=request.model_dump(mode='json'),
                                response_payload=response.model_dump(mode='json'),
                            )
                            return response
                        previous_output = raw_output.model_dump(mode='json')
                        violations = validation.violations

                    remaining_after = deadline - monotonic()
                    if attempts <= max_retries and remaining_after >= _MIN_REPAIR_REMAINING_SECONDS:
                        prompt = REPAIR_PROMPT
                        payload = {
                            **base_payload,
                            'previous_output': previous_output,
                            'violations': list(violations),
                        }
                        continue

                    raise RiskServiceError(
                        502,
                        'VALIDATION_FAILED',
                        '模型输出未通过反幻觉事实核验，请稍后重试或点击重新生成。',
                        retryable=True,
                        request_id=req_id,
                    )
            finally:
                self._semaphore.release()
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
                request_payload=request.model_dump(mode='json'),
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
                'factor_count=%d knowledge_truncated=%s attempts=%d duration_ms=%d outcome=%s error_type=%s',
                req_id,
                request.flight.flight_id or '-',
                request.flight.flight_no,
                request.rule.rule_id,
                len(request.factors),
                knowledge_truncated,
                attempts,
                duration_ms,
                outcome,
                error_type,
            )
