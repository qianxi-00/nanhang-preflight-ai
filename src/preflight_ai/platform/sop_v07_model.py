import json
import logging
from contextvars import ContextVar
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


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


class ProbeItem(BaseModel):
    status: Literal['ok']
    quote: str = '合成'


class ProbeResult(BaseModel):
    items: list[ProbeItem]


class StructuredModel:
    def __init__(self, settings, *, http_client=None):
        self.settings = settings
        self.method = None
        self.lock = Lock()
        key = settings.model_api_key.get_secret_value()

        def remove_dummy_key(request):
            request.headers.pop('authorization', None)

        socket = settings.v07_model_unix_socket
        if http_client is None:
            transport = httpx.HTTPTransport(uds=socket) if socket else None
            http_client = httpx.Client(transport=transport, trust_env=not socket)
        self.http = http_client
        if not key:
            self.http.event_hooks['request'].append(remove_dummy_key)
        self.key = key or 'no-key-configured'

    def close(self):
        self.http.close()

    @staticmethod
    def messages(prompt, payload, schema, method):
        if method == 'json_mode':
            prompt += '\n请只返回 JSON 对象，符合以下结构：\n' + encoded(schema.model_json_schema())
        return [('system', prompt), ('human', encoded(payload))]

    def _invoke(self, method, prompt, payload, schema, timeout, output_tokens):
        started = monotonic()
        metrics = {'status': None, 'input_tokens': None, 'output_tokens': None, 'outcome': 'ok'}
        try:
            return self._request(method, prompt, payload, schema, timeout, output_tokens, metrics)
        except ExecutionError as exc:
            metrics['outcome'] = exc.code
            raise
        except Exception:
            metrics['outcome'] = 'INTERNAL_ERROR'
            raise
        finally:
            log.info('model_call task_id=%s status=%s input_tokens=%s output_tokens=%s duration_ms=%.1f outcome=%s',
                     model_task.get(), metrics['status'], metrics['input_tokens'], metrics['output_tokens'],
                     (monotonic() - started) * 1000, metrics['outcome'])

    def _request(self, method, prompt, payload, schema, timeout, output_tokens, metrics):
        if not self.settings.model_base_url or not self.settings.model_name:
            raise ExecutionError('MODEL_NOT_CONFIGURED')
        try:
            extra_body = {'thinking': {'type': self.settings.v07_model_thinking}} if self.settings.v07_model_thinking else None
            model = ChatOpenAI(
                model=self.settings.model_name, base_url=self.settings.model_base_url.rstrip('/'), api_key=self.key,
                temperature=0, max_tokens=output_tokens, timeout=timeout, max_retries=0, http_client=self.http,
                use_responses_api=False, extra_body=extra_body,
            )
            options = {'strict': False} if method != 'json_mode' else {}
            with tracing_context(enabled=False):
                result = model.with_structured_output(schema, method=method, include_raw=True, **options).invoke(
                    self.messages(prompt, payload, schema, method),
                )
            metrics['status'] = 200
            usage = result['raw'].usage_metadata or {}
            metrics.update(input_tokens=usage.get('input_tokens'), output_tokens=usage.get('output_tokens'))
            if result['raw'].response_metadata.get('finish_reason') == 'length':
                raise ExecutionError('MODEL_OUTPUT_LIMIT', retryable=True)
            if result['parsing_error'] or not isinstance(result['parsed'], schema):
                raise ExecutionError('MODEL_INVALID_OUTPUT', retryable=True)
            return result['parsed']
        except LengthFinishReasonError as exc:
            metrics['status'] = 200
            usage = exc.completion.usage
            if usage is not None:
                metrics.update(input_tokens=usage.prompt_tokens, output_tokens=usage.completion_tokens)
            raise ExecutionError('MODEL_OUTPUT_LIMIT', retryable=True) from None
        except (APITimeoutError, httpx.TimeoutException):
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
        if self.method is not None:
            return self.method
        with self.lock:
            if self.method is not None:
                return self.method
            configured = self.settings.v07_model_structure
            methods = ('json_schema', 'function_calling', 'json_mode') if configured == 'auto' else (configured,)
            last = None
            for candidate in methods:
                try:
                    self._invoke(candidate, '结构化能力探测。返回 items，内含一条 status 为 ok、quote 为合成的记录。',
                                 {'sample': '合成'}, ProbeResult, timeout, 512)
                except ExecutionError as exc:
                    if exc.code not in ('MODEL_STRUCTURE_UNSUPPORTED', 'MODEL_INVALID_OUTPUT'):
                        raise
                    last = exc
                else:
                    self.method = candidate
                    return candidate
            raise last

    def __call__(self, key, prompt, payload, schema, *, timeout, output_tokens):
        method = self.method or self.probe(timeout)
        return self._invoke(method, prompt, payload, schema, timeout, output_tokens)


def fit_input(prompt, payload, schema):
    # Conservative estimate for gateways whose tokenizer is unspecified. Include schema and protocol overhead.
    packet = [prompt, payload, schema.model_json_schema()]
    return len(encoded(packet).encode('utf-8')) + 512
