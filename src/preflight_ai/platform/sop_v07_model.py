import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
import json
import logging
from math import isfinite
import socket
from threading import Event, Lock, Thread
from time import monotonic
from typing import Literal

import httpx
from langchain_openai import ChatOpenAI
from langsmith import tracing_context
from openai import APIConnectionError, APIStatusError, APITimeoutError, LengthFinishReasonError
from pydantic import BaseModel, ValidationError

from preflight_ai.platform.retry import (
    RetryPolicy,
    arun_with_retry,
    is_retryable_model_error,
    run_with_retry,
)


log = logging.getLogger('sop.v07.model')
model_task = ContextVar('sop_model_task', default=None)
_MODEL_DNS = ThreadPoolExecutor(max_workers=4, thread_name_prefix='model-dns')
_DEFAULT_HTTP_LIMITS = httpx.Limits(
    max_connections=128,
    max_keepalive_connections=64,
    keepalive_expiry=30.0,
)


async def _remove_dummy_key(req):
    req.headers.pop('authorization', None)


def _is_cancelled(cancel_event) -> bool:
    return cancel_event is not None and cancel_event.is_set()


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
    return min(seconds, 30.0) if isfinite(seconds) and seconds >= 0 else None


def _extract_raw_output(raw_message, method: str):
    if raw_message is None:
        return None
    if method == 'function_calling':
        tool_calls = getattr(raw_message, 'tool_calls', None)
        if isinstance(tool_calls, list) and tool_calls and isinstance(tool_calls[0], dict):
            args = tool_calls[0].get('args')
            if isinstance(args, (dict, str)):
                return args
        invalid_calls = getattr(raw_message, 'invalid_tool_calls', None)
        if isinstance(invalid_calls, list) and invalid_calls and isinstance(invalid_calls[0], dict):
            args = invalid_calls[0].get('args')
            if isinstance(args, str):
                return args
    content = getattr(raw_message, 'content', None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            part.get('text', '') if isinstance(part, dict) else part
            for part in content
            if isinstance(part, str) or (isinstance(part, dict) and isinstance(part.get('text'), str))
        ]
        if parts:
            return ''.join(parts)
    return None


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
        self._state_lock = Lock()
        key = settings.model_api_key.get_secret_value()

        self._custom_http_factory = http_client_factory
        self.http_client_factory = http_client_factory or self._new_async_client
        self.closed = False
        self.has_key = bool(key)
        self.key = key or 'no-key-configured'

        # Reusable clients & persistent background event loop for sync callers.
        self._sync_http: httpx.Client | None = None
        self._loop: _ModelLoop | None = None
        self._loop_thread: Thread | None = None
        self._bg_async_http: httpx.AsyncClient | None = None
        self._async_http: httpx.AsyncClient | None = None
        self._async_http_loop: asyncio.AbstractEventLoop | None = None
        self._aprobe_lock_loop: asyncio.AbstractEventLoop | None = None
        self._aprobe_lock: asyncio.Lock | None = None

    def _new_async_client(self) -> httpx.AsyncClient:
        hooks = {'request': [_remove_dummy_key]} if not self.has_key else None
        return httpx.AsyncClient(
            trust_env=False,
            limits=_DEFAULT_HTTP_LIMITS,
            event_hooks=hooks,
        )

    def _get_sync_http(self) -> httpx.Client:
        if self._sync_http is not None:
            return self._sync_http
        with self._state_lock:
            if self.closed:
                raise TransportError('MODEL_UNAVAILABLE')
            if self._sync_http is None:
                self._sync_http = httpx.Client(trust_env=False, limits=_DEFAULT_HTTP_LIMITS)
            return self._sync_http

    def _ensure_bg_loop(self) -> _ModelLoop:
        if self._loop is not None and not self._loop.is_closed():
            return self._loop
        with self._state_lock:
            if self.closed:
                raise TransportError('MODEL_UNAVAILABLE')
            if self._loop is not None and not self._loop.is_closed():
                return self._loop
            ready = Event()
            holder: dict[str, _ModelLoop] = {}

            def _runner() -> None:
                loop = _ModelLoop()
                asyncio.set_event_loop(loop)
                holder['loop'] = loop
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    try:
                        pending = asyncio.all_tasks(loop)
                        for task in pending:
                            task.cancel()
                        if pending:
                            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                        loop.run_until_complete(loop.shutdown_asyncgens())
                    except Exception:
                        pass
                    finally:
                        loop.close()

            thread = Thread(target=_runner, name='sop-model-loop', daemon=True)
            thread.start()
            ready.wait()
            self._loop = holder['loop']
            self._loop_thread = thread
            return self._loop

    def _get_persistent_async_http(self, *, background: bool) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        with self._state_lock:
            if self.closed:
                raise TransportError('MODEL_UNAVAILABLE')
            if background:
                if self._bg_async_http is None or self._bg_async_http.is_closed:
                    self._bg_async_http = self._new_async_client()
                return self._bg_async_http
            if (
                self._async_http is not None
                and not self._async_http.is_closed
                and self._async_http_loop is loop
            ):
                return self._async_http
            self._async_http = self._new_async_client()
            self._async_http_loop = loop
            return self._async_http

    def _get_aprobe_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._aprobe_lock is None or self._aprobe_lock_loop is not loop:
            self._aprobe_lock = asyncio.Lock()
            self._aprobe_lock_loop = loop
        return self._aprobe_lock

    def close(self):
        with self._state_lock:
            self.closed = True
            loop = self._loop
            thread = self._loop_thread
            bg_http = self._bg_async_http
            sync_http = self._sync_http
            self._loop = None
            self._loop_thread = None
            self._bg_async_http = None
            self._sync_http = None
        if loop is not None and not loop.is_closed():
            if bg_http is not None and not bg_http.is_closed:
                try:
                    asyncio.run_coroutine_threadsafe(bg_http.aclose(), loop).result(timeout=2.0)
                except Exception:
                    pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
            if thread is not None and thread.is_alive():
                thread.join(timeout=2.0)
        if sync_http is not None:
            try:
                sync_http.close()
            except Exception:
                pass

    async def aclose(self):
        with self._state_lock:
            self.closed = True
            async_http = self._async_http
            async_loop = self._async_http_loop
            self._async_http = None
            self._async_http_loop = None
        if async_http is not None and not async_http.is_closed:
            try:
                if async_loop is None or (not async_loop.is_closed() and async_loop is asyncio.get_running_loop()):
                    await async_http.aclose()
            except Exception:
                pass
        self.close()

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

    async def _ainvoke(self, method, prompt, payload, schema, timeout, output_tokens, *, capability=None, cancel_event=None):
        started = monotonic()
        metrics = {'status': None, 'input_tokens': None, 'output_tokens': None, 'reasoning_tokens': None, 'outcome': 'ok'}
        try:
            return await self._arequest(
                method, prompt, payload, schema, timeout, output_tokens, metrics,
                capability=capability, cancel_event=cancel_event, background=False,
            )
        except (CallCancelled, asyncio.CancelledError):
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

    async def _arequest(self, method, prompt, payload, schema, timeout, output_tokens, metrics,
                        *, capability=None, cancel_event=None, background=False):
        route = self.settings.capability_route(capability) if hasattr(self.settings, 'capability_route') else None
        model_name = route.model_name if route else self.settings.model_name
        thinking = route.thinking if route else self.settings.v07_model_thinking
        if not self.settings.model_base_url or not model_name:
            raise ExecutionError('MODEL_NOT_CONFIGURED')
        if self.closed:
            raise TransportError('MODEL_UNAVAILABLE')
        if _is_cancelled(cancel_event):
            raise CallCancelled
        deadline = monotonic() + timeout
        sync_http = self._get_sync_http()
        extra_body = {'thinking': {'type': thinking}} if thinking else None
        options = {'strict': False} if method != 'json_mode' else {}
        msgs = self.messages(prompt, payload, schema, method)

        async def _call_with_client(client: httpx.AsyncClient):
            model = ChatOpenAI(
                model=model_name, base_url=self.settings.model_base_url.rstrip('/'), api_key=self.key,
                temperature=0, max_tokens=output_tokens, timeout=_remaining(deadline), max_retries=0,
                http_client=sync_http, http_async_client=client, use_responses_api=False, extra_body=extra_body,
            )
            with tracing_context(enabled=False):
                return await model.with_structured_output(schema, method=method, include_raw=True, **options).ainvoke(msgs)

        async def request():
            if self._custom_http_factory is not None:
                async with self._custom_http_factory() as client:
                    if not self.has_key:
                        client.event_hooks['request'].append(_remove_dummy_key)
                    return await _call_with_client(client)
            client = self._get_persistent_async_http(background=background)
            return await _call_with_client(client)

        async def bounded():
            if cancel_event is None:
                return await asyncio.wait_for(request(), timeout=_remaining(deadline))
            task = asyncio.create_task(request())
            try:
                while not task.done():
                    if _is_cancelled(cancel_event):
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
            result = await bounded()
            metrics['status'] = 200
            usage = result['raw'].usage_metadata or {}
            out_details = usage.get('output_token_details') or {}
            metrics.update(
                input_tokens=usage.get('input_tokens'),
                output_tokens=usage.get('output_tokens'),
                reasoning_tokens=out_details.get('reasoning'),
            )
            _remaining(deadline)
            raw_msg = result['raw']
            if (getattr(raw_msg, 'response_metadata', None) or {}).get('finish_reason') == 'length':
                raise ExecutionError('MODEL_OUTPUT_LIMIT', retryable=True)
            if result['parsing_error'] or not isinstance(result['parsed'], schema):
                from preflight_ai.platform.hiagent_model import (
                    _format_validation_detail,
                    _raw_output_len,
                    _validate_structured_output,
                )

                raw_output = _extract_raw_output(raw_msg, method)
                recovered, stage, detail = _validate_structured_output(raw_output, schema)
                if recovered is not None:
                    return recovered
                if detail == 'not_str_or_dict' and result['parsing_error'] is not None:
                    detail = _format_validation_detail(result['parsing_error'])
                log.warning(
                    'model_invalid_output task_id=%s capability=%s method=%s schema=%s stage=%s detail=%s raw_len=%d',
                    model_task.get(),
                    capability or '-',
                    method,
                    getattr(schema, '__name__', type(schema).__name__),
                    stage,
                    detail,
                    _raw_output_len(raw_output),
                )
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
        except (ValidationError, json.JSONDecodeError) as exc:
            from preflight_ai.platform.hiagent_model import _format_validation_detail

            stage = 'json_parse' if isinstance(exc, json.JSONDecodeError) else 'schema_validate'
            detail = 'json_decode_error' if isinstance(exc, json.JSONDecodeError) else _format_validation_detail(exc)
            log.warning(
                'model_invalid_output task_id=%s capability=%s method=%s schema=%s stage=%s detail=%s raw_len=-1',
                model_task.get(),
                capability or '-',
                method,
                getattr(schema, '__name__', type(schema).__name__),
                stage,
                detail,
            )
            raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True) from None

    def _request(self, method, prompt, payload, schema, timeout, output_tokens, metrics,
                 *, capability=None, cancel_event=None):
        loop = self._ensure_bg_loop()
        coro = self._arequest(
            method, prompt, payload, schema, timeout, output_tokens, metrics,
            capability=capability, cancel_event=cancel_event, background=True,
        )
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return future.result()
        except BaseException:
            if not future.done():
                future.cancel()
            raise

    def _probe_retry_policy(self) -> RetryPolicy:
        return RetryPolicy(
            max_retries=min(3, max(0, int(getattr(self.settings, 'v07_model_retries', 3)))),
            base_delay=0.3,
            max_delay=4.0,
            min_remaining_seconds=0.5,
        )

    def _probe(self, deadline: float, *, capability: str | None = None, cancel_event=None, allow_retry: bool = False):
        if self.method is not None:
            return self.method
        if _is_cancelled(cancel_event):
            raise CallCancelled
        if not self.lock.acquire(timeout=_remaining(deadline)):
            raise TransportError('MODEL_TIMEOUT')
        try:
            if self.method is not None:
                return self.method
            configured = self.settings.v07_model_structure
            methods = ('json_schema', 'function_calling', 'json_mode') if configured == 'auto' else (configured,)
            include_invalid = len(methods) == 1
            policy = self._probe_retry_policy() if allow_retry else None
            last = None
            for candidate in methods:
                def _attempt(method=candidate):
                    if capability is None and cancel_event is None:
                        return self._invoke(
                            method,
                            '结构化能力探测。返回 items，内含一条 status 为 ok、quote 为合成的记录。',
                            {'sample': '合成'},
                            ProbeResult,
                            _remaining(deadline),
                            512,
                        )
                    return self._invoke(
                        method,
                        '结构化能力探测。返回 items，内含一条 status 为 ok、quote 为合成的记录。',
                        {'sample': '合成'},
                        ProbeResult,
                        _remaining(deadline),
                        512,
                        capability=capability,
                        cancel_event=cancel_event,
                    )

                try:
                    if policy is not None:
                        run_with_retry(
                            _attempt,
                            policy=policy,
                            is_retryable=lambda exc: is_retryable_model_error(
                                exc, include_invalid_output=include_invalid,
                            ),
                            remaining_fn=lambda: max(0.0, deadline - monotonic()),
                            cancel_event=cancel_event,
                            on_retry=lambda attempt, delay, exc, m=candidate: log.warning(
                                'model_probe_retry method=%s capability=%s attempt=%d delay=%.2f code=%s',
                                m, capability or '-', attempt, delay, getattr(exc, 'code', type(exc).__name__),
                            ),
                        )
                    else:
                        _attempt()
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

    async def _aprobe(self, deadline: float, *, capability: str | None = None, cancel_event=None, allow_retry: bool = False):
        if self.method is not None:
            return self.method
        if _is_cancelled(cancel_event):
            raise CallCancelled
        alock = self._get_aprobe_lock()
        try:
            await asyncio.wait_for(alock.acquire(), timeout=_remaining(deadline))
        except TimeoutError:
            raise TransportError('MODEL_TIMEOUT') from None
        try:
            if self.method is not None:
                return self.method
            configured = self.settings.v07_model_structure
            methods = ('json_schema', 'function_calling', 'json_mode') if configured == 'auto' else (configured,)
            include_invalid = len(methods) == 1
            policy = self._probe_retry_policy() if allow_retry else None
            last = None
            for candidate in methods:
                async def _aattempt(method=candidate):
                    return await self._ainvoke(
                        method,
                        '结构化能力探测。返回 items，内含一条 status 为 ok、quote 为合成的记录。',
                        {'sample': '合成'},
                        ProbeResult,
                        _remaining(deadline),
                        512,
                        capability=capability,
                        cancel_event=cancel_event,
                    )

                try:
                    if policy is not None:
                        await arun_with_retry(
                            _aattempt,
                            policy=policy,
                            is_retryable=lambda exc: is_retryable_model_error(
                                exc, include_invalid_output=include_invalid,
                            ),
                            remaining_fn=lambda: max(0.0, deadline - monotonic()),
                            cancel_event=cancel_event,
                            on_retry=lambda attempt, delay, exc, m=candidate: log.warning(
                                'model_probe_retry method=%s capability=%s attempt=%d delay=%.2f code=%s',
                                m, capability or '-', attempt, delay, getattr(exc, 'code', type(exc).__name__),
                            ),
                        )
                    else:
                        await _aattempt()
                except ExecutionError as exc:
                    if exc.code not in ('MODEL_STRUCTURE_UNSUPPORTED', 'MODEL_INVALID_OUTPUT'):
                        raise
                    last = exc
                else:
                    self.method = candidate
                    return candidate
            raise last
        finally:
            alock.release()

    def probe(self, timeout, *, capability: str | None = None, cancel_event=None):
        deadline = monotonic() + timeout
        return self._probe(deadline, capability=capability, cancel_event=cancel_event, allow_retry=True)

    async def aprobe(self, timeout: float, *, capability: str | None = None, cancel_event=None):
        deadline = monotonic() + timeout
        return await self._aprobe(deadline, capability=capability, cancel_event=cancel_event, allow_retry=True)

    def __call__(self, key, prompt, payload, schema, *, timeout, output_tokens, capability=None, cancel_event=None):
        deadline = monotonic() + timeout
        method = self.method or self._probe(deadline, capability=capability, cancel_event=cancel_event, allow_retry=False)
        if capability is None and cancel_event is None:
            return self._invoke(method, prompt, payload, schema, _remaining(deadline), output_tokens)
        return self._invoke(method, prompt, payload, schema, _remaining(deadline), output_tokens,
                            capability=capability, cancel_event=cancel_event)

    async def ainvoke(self, key, prompt, payload, schema, *, timeout, output_tokens, capability=None, cancel_event=None):
        deadline = monotonic() + timeout
        method = self.method or await self._aprobe(deadline, capability=capability, cancel_event=cancel_event, allow_retry=False)
        return await self._ainvoke(
            method, prompt, payload, schema, _remaining(deadline), output_tokens,
            capability=capability, cancel_event=cancel_event,
        )


def fit_input(prompt, payload, schema):
    # Conservative estimate for gateways whose tokenizer is unspecified. Include schema and protocol overhead.
    packet = [prompt, payload, schema.model_json_schema()]
    return len(encoded(packet).encode('utf-8')) + 512


def create_structured_model(settings, *, http_client=None, async_http_client=None, http_client_factory=None, observer=None):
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
        return HiAgentStructuredModel(
            settings,
            http_client=http_client,
            async_http_client=async_http_client,
            observer=observer,
        )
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
