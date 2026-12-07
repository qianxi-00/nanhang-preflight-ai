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
    '   - 若输入提供了非空 knowledge_content 且含手册名或章节条款号，须主动提取实际依据的 1 至 4 条出处填入 references（如《客舱乘务员手册》3.3.1.5），严禁留空，且每条须严格出自 knowledge_content 原文。\n'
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
