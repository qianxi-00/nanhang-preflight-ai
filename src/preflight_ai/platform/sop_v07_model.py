import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
import json
import logging
import socket
from threading import Lock
from time import monotonic
from typing import Literal

import httpx
from langchain_openai import ChatOpenAI
from langsmith import tracing_context
from openai import APIConnectionError, APIStatusError, APITimeoutError, LengthFinishReasonError
from pydantic import BaseModel


log = logging.getLogger('sop.v07.model')
model_task = ContextVar('sop_model_task', default=None)
_MODEL_DNS = ThreadPoolExecutor(max_workers=4, thread_name_prefix='model-dns')


class _ModelLoop(asyncio.SelectorEventLoop):
    async def getaddrinfo(self, host, port, *, family=0, type=0, proto=0, flags=0):
        return await self.run_in_executor(_MODEL_DNS, socket.getaddrinfo, host, port, family, type, proto, flags)


class CallCancelled(Exception):
    """Raised when an in-flight model call is cooperatively cancelled by preemption."""


class ExecutionError(Exception):
    def __init__(self, code, *, retryable=False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class TransportError(ExecutionError):
    def __init__(self, code, *, status=None, retry_after=None):
        super().__init__(code, retryable=True)
        self.status = status
        self.retry_after = retry_after


def _retry_after(response):
    # Only the delta-seconds form is honoured; one gateway hint must not stall a task for long.
    try:
        seconds = float(response.headers.get('retry-after', ''))
    except ValueError:
        return None
    return min(seconds, 30.0) if seconds >= 0 else None


def _remaining(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TransportError('MODEL_TIMEOUT')
    return seconds


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


class ProbeItem(BaseModel):
    status: Literal['ok']
    quote: str = '合成'


class ProbeResult(BaseModel):
    items: list[ProbeItem]


class StructuredModel:
    def __init__(self, settings, *, http_client_factory=None):
        self.settings = settings
        self.method = None
        self.lock = Lock()
        key = settings.model_api_key.get_secret_value()

        socket_path = settings.v07_model_unix_socket
        self.http_client_factory = http_client_factory or (lambda: httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=socket_path) if socket_path else None, trust_env=False))
        self.closed = False
        self.has_key = bool(key)
        self.key = key or 'no-key-configured'

    def close(self):
        self.closed = True

    @staticmethod
    def messages(prompt, payload, schema, method):
        if method == 'json_mode':
            prompt += '\n请只返回 JSON 对象，符合以下结构：\n' + encoded(schema.model_json_schema())
        return [('system', prompt), ('human', encoded(payload))]

    def _invoke(self, method, prompt, payload, schema, timeout, output_tokens, *, capability=None, cancel_event=None):
        started = monotonic()
        metrics = {'status': None, 'input_tokens': None, 'output_tokens': None, 'reasoning_tokens': None, 'outcome': 'ok'}
        try:
            return self._request(method, prompt, payload, schema, timeout, output_tokens, metrics,
                                 capability=capability, cancel_event=cancel_event)
        except CallCancelled:
            metrics['outcome'] = 'CANCELLED'
            raise
        except ExecutionError as exc:
            metrics['outcome'] = exc.code
            raise
        except Exception:
            metrics['outcome'] = 'INTERNAL_ERROR'
            raise
        finally:
            log.info(
                'model_call task_id=%s capability=%s status=%s input_tokens=%s output_tokens=%s '
                'reasoning_tokens=%s duration_ms=%.1f outcome=%s',
                model_task.get(), capability or '-', metrics['status'], metrics['input_tokens'],
                metrics['output_tokens'], metrics['reasoning_tokens'], (monotonic() - started) * 1000, metrics['outcome'],
            )

    def _request(self, method, prompt, payload, schema, timeout, output_tokens, metrics,
                 *, capability=None, cancel_event=None):
        route = self.settings.capability_route(capability) if hasattr(self.settings, 'capability_route') else None
        model_name = route.model_name if route else self.settings.model_name
        thinking = route.thinking if route else self.settings.v07_model_thinking
        if not self.settings.model_base_url or not model_name:
            raise ExecutionError('MODEL_NOT_CONFIGURED')
        if self.closed:
            raise TransportError('MODEL_UNAVAILABLE')
        deadline = monotonic() + timeout

        async def request():
            async def remove_dummy_key(req):
                req.headers.pop('authorization', None)

            async with self.http_client_factory() as client:
                if not self.has_key:
                    client.event_hooks['request'].append(remove_dummy_key)
                with httpx.Client(trust_env=False) as sync_client:
                    extra_body = {'thinking': {'type': thinking}} if thinking else None
                    model = ChatOpenAI(
                        model=model_name, base_url=self.settings.model_base_url.rstrip('/'), api_key=self.key,
                        temperature=0, max_tokens=output_tokens, timeout=_remaining(deadline), max_retries=0,
                        http_client=sync_client, http_async_client=client, use_responses_api=False, extra_body=extra_body,
                    )
                    options = {'strict': False} if method != 'json_mode' else {}
                    with tracing_context(enabled=False):
                        return await model.with_structured_output(schema, method=method, include_raw=True, **options).ainvoke(
                            self.messages(prompt, payload, schema, method),
                        )

        async def bounded():
            if cancel_event is None:
                return await asyncio.wait_for(request(), timeout=_remaining(deadline))
            task = asyncio.create_task(request())
            try:
                while not task.done():
                    if cancel_event.is_set():
                        task.cancel()
                        raise CallCancelled
                    rem = _remaining(deadline)
                    done, _ = await asyncio.wait({task}, timeout=min(0.15, rem))
                    if done:
                        break
                if not task.done():
                    task.cancel()
                    raise TransportError('MODEL_TIMEOUT')
                return await task
            except BaseException:
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except BaseException:
                        pass
                raise

        try:
            with asyncio.Runner(loop_factory=_ModelLoop) as runner:
                result = runner.run(bounded())
            metrics['status'] = 200
            usage = result['raw'].usage_metadata or {}
            out_details = usage.get('output_token_details') or {}
            metrics.update(
                input_tokens=usage.get('input_tokens'),
                output_tokens=usage.get('output_tokens'),
                reasoning_tokens=out_details.get('reasoning'),
            )
            _remaining(deadline)
            if result['raw'].response_metadata.get('finish_reason') == 'length':
                raise ExecutionError('MODEL_OUTPUT_LIMIT', retryable=True)
            if result['parsing_error'] or not isinstance(result['parsed'], schema):
                raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
            return result['parsed']
        except LengthFinishReasonError as exc:
            metrics['status'] = 200
            usage = exc.completion.usage
            if usage is not None:
                details = getattr(usage, 'completion_tokens_details', None)
                metrics.update(
                    input_tokens=usage.prompt_tokens,
                    output_tokens=usage.completion_tokens,
                    reasoning_tokens=getattr(details, 'reasoning_tokens', None) if details else None,
                )
            raise ExecutionError('MODEL_OUTPUT_LIMIT', retryable=True) from None
        except (TimeoutError, APITimeoutError, httpx.TimeoutException):
            raise TransportError('MODEL_TIMEOUT') from None
        except (APIConnectionError, httpx.TransportError):
            raise TransportError('MODEL_UNAVAILABLE') from None
        except APIStatusError as exc:
            metrics['status'] = exc.status_code
            if exc.status_code in (408, 429) or exc.status_code >= 500:
                raise TransportError('MODEL_UNAVAILABLE', status=exc.status_code,
                                     retry_after=_retry_after(exc.response)) from None
            if exc.status_code in (400, 415, 422):
                if exc.status_code == 400:
                    body = exc.body if isinstance(exc.body, dict) else {}
                    body = body.get('error', body)
                    fields = {name: body.get(name) if isinstance(body, dict) else None
                              for name in ('type', 'code', 'param')}
                    fields = {name: str(value)[:128] if isinstance(value, (str, int)) else None
                              for name, value in fields.items()}
                    log.warning('model_request_diagnostic task_id=%s type=%r code=%r param=%r',
                                model_task.get(), fields['type'], fields['code'], fields['param'])
                raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED') from None
            raise ExecutionError('MODEL_REQUEST_REJECTED') from None
        except (TypeError, ValueError):
            raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True) from None

    def probe(self, timeout):
        deadline = monotonic() + timeout
        if self.method is not None:
            return self.method
        if not self.lock.acquire(timeout=_remaining(deadline)):
            raise TransportError('MODEL_TIMEOUT')
        try:
            if self.method is not None:
                return self.method
            configured = self.settings.v07_model_structure
            methods = ('json_schema', 'function_calling', 'json_mode') if configured == 'auto' else (configured,)
            last = None
            for candidate in methods:
                try:
                    self._invoke(candidate, '结构化能力探测。返回 items，内含一条 status 为 ok、quote 为合成的记录。',
                                 {'sample': '合成'}, ProbeResult, _remaining(deadline), 512)
                except ExecutionError as exc:
                    if exc.code not in ('MODEL_STRUCTURE_UNSUPPORTED', 'MODEL_INVALID_OUTPUT'):
                        raise
                    last = exc
                else:
                    self.method = candidate
                    return candidate
            raise last
        finally:
            self.lock.release()

    def __call__(self, key, prompt, payload, schema, *, timeout, output_tokens, capability=None, cancel_event=None):
        deadline = monotonic() + timeout
        method = self.method or self.probe(_remaining(deadline))
        if capability is None and cancel_event is None:
            return self._invoke(method, prompt, payload, schema, _remaining(deadline), output_tokens)
        return self._invoke(method, prompt, payload, schema, _remaining(deadline), output_tokens,
                            capability=capability, cancel_event=cancel_event)


def fit_input(prompt, payload, schema):
    # Conservative estimate for gateways whose tokenizer is unspecified. Include schema and protocol overhead.
    packet = [prompt, payload, schema.model_json_schema()]
    return len(encoded(packet).encode('utf-8')) + 512


def create_structured_model(settings, *, http_client=None, http_client_factory=None, observer=None):
    # Lazy imports: dify_model and hiagent_model import this module's errors, ProbeResult and StructuredModel.
    if settings.model_backend == 'dify_workflow':
        if http_client_factory is not None:
            raise ValueError('http_client_factory is only supported by the OpenAI backend; use http_client for Dify.')
        from preflight_ai.platform.dify_model import DifyStructuredModel
        return DifyStructuredModel(settings, http_client=http_client)
    if settings.model_backend == 'hiagent_workflow':
        if http_client_factory is not None:
            raise ValueError('http_client_factory is only supported by the OpenAI backend; use http_client for HiAgent.')
        from preflight_ai.platform.hiagent_model import HiAgentStructuredModel
        return HiAgentStructuredModel(settings, http_client=http_client, observer=observer)
    if http_client is not None:
        raise ValueError('http_client is only supported by the Dify/HiAgent backends; use http_client_factory for OpenAI.')
    return StructuredModel(settings, http_client_factory=http_client_factory)


def model_binding(settings):
    if settings.model_backend == 'dify_workflow':
        from preflight_ai.platform.dify_model import binding
        return binding(settings)
    if settings.model_backend == 'hiagent_workflow':
        from preflight_ai.platform.hiagent_model import binding
        return binding(settings)
    return {'backend': 'openai'}


def model_identity(settings):
    if settings.model_backend == 'dify_workflow':
        return f'dify:{settings.dify_profile_id or settings.dify_workflow_id or settings.model_name or "workflow"}'
    if settings.model_backend == 'hiagent_workflow':
        return f'hiagent:{settings.model_name or settings.hiagent_transport_mode or "workflow"}'
    return settings.model_name
