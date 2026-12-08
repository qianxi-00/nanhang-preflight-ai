import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import ContextVar
from functools import lru_cache
import json
import logging
import socket
from threading import Event, Lock, Thread
from time import monotonic
from typing import Literal

import httpx
from pydantic import BaseModel

from preflight_ai.platform.retry import (
    RetryPolicy,
    arun_with_retry,
    is_retryable_model_error,
    parse_retry_after,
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


def _remaining(deadline: float) -> float:
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TransportError('MODEL_TIMEOUT')
    return seconds


def encoded(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


@lru_cache(maxsize=128)
def _cached_schema_dict(schema: type[BaseModel]) -> dict:
    return schema.model_json_schema()


@lru_cache(maxsize=128)
def schema_json(schema: type[BaseModel]) -> str:
    return encoded(_cached_schema_dict(schema))


def _extract_choice_raw_output(message: dict, method: str):
    if not isinstance(message, dict):
        return None
    if method == 'function_calling':
        tool_calls = message.get('tool_calls')
        if isinstance(tool_calls, list) and tool_calls and isinstance(tool_calls[0], dict):
            fn = tool_calls[0].get('function')
            if isinstance(fn, dict):
                args = fn.get('arguments')
                if isinstance(args, (dict, str)):
                    return args
    content = message.get('content')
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


class ProbeItem(BaseModel):
    status: Literal['ok']
    quote: str = '合成'


class ProbeResult(BaseModel):
    items: list[ProbeItem]


class StructuredModel:
    """Native httpx OpenAI-compatible /chat/completions structured output adapter."""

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
        self.key = key

        # Reusable clients & persistent background event loop for sync callers.
        self._loop: _ModelLoop | None = None
        self._loop_thread: Thread | None = None
        self._bg_async_http: httpx.AsyncClient | None = None
        self._bg_in_flight = 0
        self._async_http: httpx.AsyncClient | None = None
        self._async_http_loop: asyncio.AbstractEventLoop | None = None
        self._async_in_flight: dict[httpx.AsyncClient, int] = {}
        self._aprobe_lock_loop: asyncio.AbstractEventLoop | None = None
        self._aprobe_lock: asyncio.Lock | None = None

    def _new_async_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            trust_env=False,
            limits=_DEFAULT_HTTP_LIMITS,
            follow_redirects=False,
        )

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

    @asynccontextmanager
    async def _acquire_persistent_async_http(self, *, background: bool):
        loop = asyncio.get_running_loop()
        stale_to_close: httpx.AsyncClient | None = None
        stale_loop: asyncio.AbstractEventLoop | None = None
        with self._state_lock:
            if self.closed:
                raise TransportError('MODEL_UNAVAILABLE')
            if background:
                if self._bg_async_http is None or self._bg_async_http.is_closed:
                    self._bg_async_http = self._new_async_client()
                client = self._bg_async_http
                self._bg_in_flight += 1
            else:
                if self._async_http is not None and (
                    self._async_http.is_closed or self._async_http_loop is not loop
                ):
                    if self._async_in_flight.get(self._async_http, 0) == 0 and not self._async_http.is_closed:
                        stale_to_close = self._async_http
                        stale_loop = self._async_http_loop
                    self._async_http = None
                    self._async_http_loop = None
                if self._async_http is None:
                    self._async_http = self._new_async_client()
                    self._async_http_loop = loop
                client = self._async_http
                self._async_in_flight[client] = self._async_in_flight.get(client, 0) + 1

        if stale_to_close is not None and not stale_to_close.is_closed:
            try:
                if stale_loop is not None and not stale_loop.is_closed() and stale_loop is not loop:
                    if stale_loop.is_running():
                        asyncio.run_coroutine_threadsafe(stale_to_close.aclose(), stale_loop)
                else:
                    await stale_to_close.aclose()
            except Exception:
                pass

        try:
            yield client
        finally:
            to_close: httpx.AsyncClient | None = None
            stop_bg_loop: _ModelLoop | None = None
            with self._state_lock:
                if background:
                    self._bg_in_flight -= 1
                    if self.closed and self._bg_in_flight == 0:
                        if self._bg_async_http is not None:
                            to_close = self._bg_async_http
                            self._bg_async_http = None
                        if self._loop is not None and not self._loop.is_closed():
                            stop_bg_loop = self._loop
                            self._loop = None
                            self._loop_thread = None
                else:
                    remaining = self._async_in_flight.get(client, 1) - 1
                    if remaining <= 0:
                        self._async_in_flight.pop(client, None)
                    else:
                        self._async_in_flight[client] = remaining
                    if self._async_http is client:
                        if self.closed and remaining <= 0:
                            to_close = self._async_http
                            self._async_http = None
                            self._async_http_loop = None
                    elif remaining <= 0:
                        to_close = client
            if to_close is not None and not to_close.is_closed:
                try:
                    await to_close.aclose()
                except Exception:
                    pass
            if stop_bg_loop is not None and not stop_bg_loop.is_closed():
                try:
                    stop_bg_loop.call_soon_threadsafe(stop_bg_loop.stop)
                except RuntimeError:
                    pass

    def _get_aprobe_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._aprobe_lock is None or self._aprobe_lock_loop is not loop:
            self._aprobe_lock = asyncio.Lock()
            self._aprobe_lock_loop = loop
        return self._aprobe_lock

    def close(self):
        loop = None
        thread = None
        bg_http = None
        async_http = None
        async_loop = None
        with self._state_lock:
            self.closed = True
            if self._bg_in_flight == 0:
                loop = self._loop
                thread = self._loop_thread
                bg_http = self._bg_async_http
                self._loop = None
                self._loop_thread = None
                self._bg_async_http = None
            if self._async_http is not None and self._async_in_flight.get(self._async_http, 0) == 0:
                async_http = self._async_http
                async_loop = self._async_http_loop
                self._async_http = None
                self._async_http_loop = None
        if async_http is not None and not async_http.is_closed:
            try:
                if async_loop is not None and not async_loop.is_closed() and async_loop.is_running():
                    asyncio.run_coroutine_threadsafe(async_http.aclose(), async_loop).result(timeout=2.0)
                else:
                    try:
                        asyncio.get_running_loop()
                    except RuntimeError:
                        asyncio.run(async_http.aclose())
            except Exception:
                pass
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

    async def aclose(self):
        async_http = None
        async_loop = None
        with self._state_lock:
            self.closed = True
            if self._async_http is not None and self._async_in_flight.get(self._async_http, 0) == 0:
                async_http = self._async_http
                async_loop = self._async_http_loop
                self._async_http = None
                self._async_http_loop = None
        if async_http is not None and not async_http.is_closed:
            try:
                if async_loop is None or (not async_loop.is_closed() and async_loop is asyncio.get_running_loop()):
                    await async_http.aclose()
                elif not async_loop.is_closed() and async_loop.is_running():
                    asyncio.run_coroutine_threadsafe(async_http.aclose(), async_loop)
            except Exception:
                pass
        self.close()

    @staticmethod
    def messages(prompt, payload, schema, method):
        if method == 'json_mode':
            prompt += '\n请只返回 JSON 对象，符合以下结构：\n' + schema_json(schema)
        return [('system', prompt), ('human', encoded(payload))]

    def _build_request_body(self, method: str, model_name: str, thinking, prompt, payload, schema, output_tokens: int) -> dict:
        (_, sys_text), (_, user_text) = self.messages(prompt, payload, schema, method)
        body: dict = {
            'model': model_name,
            'messages': [
                {'role': 'system', 'content': sys_text},
                {'role': 'user', 'content': user_text},
            ],
            'temperature': 0,
            'max_tokens': output_tokens,
        }
        if thinking:
            body['thinking'] = {'type': thinking}
        if method == 'json_schema':
            body['response_format'] = {
                'type': 'json_schema',
                'json_schema': {
                    'name': schema.__name__,
                    'schema': _cached_schema_dict(schema),
                    'strict': False,
                },
            }
        elif method == 'function_calling':
            tool_name = schema.__name__
            body['tools'] = [{
                'type': 'function',
                'function': {
                    'name': tool_name,
                    'description': (schema.__doc__ or '').strip() or f'Return structured {tool_name} output.',
                    'parameters': _cached_schema_dict(schema),
                },
            }]
            body['tool_choice'] = {'type': 'function', 'function': {'name': tool_name}}
        elif method == 'json_mode':
            body['response_format'] = {'type': 'json_object'}
        return body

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
        url = self.settings.model_base_url.rstrip('/') + '/chat/completions'
        headers = {'Content-Type': 'application/json'}
        if self.has_key:
            headers['Authorization'] = f'Bearer {self.key}'
        body = self._build_request_body(method, model_name, thinking, prompt, payload, schema, output_tokens)

        async def _call_with_client(client: httpx.AsyncClient) -> httpx.Response:
            rem = _remaining(deadline)
            timeout_cfg = httpx.Timeout(rem, connect=min(10.0, rem), pool=min(10.0, rem))
            return await client.post(url, json=body, headers=headers, timeout=timeout_cfg, follow_redirects=False)

        async def request() -> httpx.Response:
            if self._custom_http_factory is not None:
                async with self._custom_http_factory() as client:
                    return await _call_with_client(client)
            async with self._acquire_persistent_async_http(background=background) as client:
                return await _call_with_client(client)

        async def bounded() -> httpx.Response:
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
            response = await bounded()
        except (TimeoutError, httpx.TimeoutException):
            raise TransportError('MODEL_TIMEOUT') from None
        except httpx.TransportError:
            raise TransportError('MODEL_UNAVAILABLE') from None

        status = response.status_code
        metrics['status'] = status
        if status in (408, 429) or status >= 500:
            raise TransportError(
                'MODEL_UNAVAILABLE',
                status=status,
                retry_after=parse_retry_after(response, max_seconds=30.0),
            )
        if not 200 <= status < 300:
            if status in (400, 415, 422):
                if status == 400:
                    try:
                        err_body = response.json()
                    except ValueError:
                        err_body = {}
                    err_obj = err_body.get('error', err_body) if isinstance(err_body, dict) else {}
                    fields = {
                        name: str(err_obj.get(name))[:128] if isinstance(err_obj.get(name), (str, int)) else None
                        for name in ('type', 'code', 'param')
                    } if isinstance(err_obj, dict) else {'type': None, 'code': None, 'param': None}
                    log.warning(
                        'model_request_diagnostic task_id=%s type=%r code=%r param=%r',
                        model_task.get(), fields['type'], fields['code'], fields['param'],
                    )
                raise ExecutionError('MODEL_STRUCTURE_UNSUPPORTED')
            raise ExecutionError('MODEL_REQUEST_REJECTED')

        try:
            data = response.json()
        except ValueError:
            log.warning(
                'model_invalid_output task_id=%s capability=%s method=%s schema=%s stage=json_parse detail=response_not_json raw_len=%d',
                model_task.get(), capability or '-', method,
                getattr(schema, '__name__', type(schema).__name__), len(response.content),
            )
            raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True) from None

        if not isinstance(data, dict):
            raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)

        usage = data.get('usage')
        if isinstance(usage, dict):
            details = usage.get('completion_tokens_details')
            metrics.update(
                input_tokens=usage.get('prompt_tokens'),
                output_tokens=usage.get('completion_tokens'),
                reasoning_tokens=details.get('reasoning_tokens') if isinstance(details, dict) else None,
            )

        _remaining(deadline)
        choices = data.get('choices')
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
        choice = choices[0]
        if choice.get('finish_reason') == 'length':
            raise ExecutionError('MODEL_OUTPUT_LIMIT', retryable=True)

        from preflight_ai.platform.hiagent_model import (
            _raw_output_len,
            _validate_structured_output,
        )

        raw_output = _extract_choice_raw_output(choice.get('message') or {}, method)
        parsed, stage, detail = _validate_structured_output(raw_output, schema)
        if parsed is not None:
            return parsed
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
    return (
        len(encoded(prompt).encode('utf-8'))
        + len(encoded(payload).encode('utf-8'))
        + len(schema_json(schema).encode('utf-8'))
        + 516
    )


def create_structured_model(settings, *, http_client=None, async_http_client=None, http_client_factory=None, observer=None):
    # Lazy import: hiagent_model imports this module's errors, ProbeResult and StructuredModel.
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
        raise ValueError('http_client is only supported by the HiAgent backend; use http_client_factory for OpenAI.')
    return StructuredModel(settings, http_client_factory=http_client_factory)


def model_binding(settings):
    if settings.model_backend == 'hiagent_workflow':
        from preflight_ai.platform.hiagent_model import binding
        return binding(settings)
    return {'backend': 'openai'}


def model_identity(settings):
    if settings.model_backend == 'hiagent_workflow':
        return f'hiagent:{settings.model_name or settings.hiagent_transport_mode or "workflow"}'
    return settings.model_name
