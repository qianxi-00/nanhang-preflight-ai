"""Native httpx OpenAI-compatible Embeddings client with Qwen3 instruction and retry support."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import json
import logging
from math import isfinite
import ssl
from typing import Any

import httpx

from preflight_ai.platform.qa_provider import http_url
from preflight_ai.platform.retry import (
    RetryPolicy,
    is_retryable_http_status,
    parse_retry_after,
    run_with_retry,
)


__all__ = [
    'DEFAULT_QWEN3_QUERY_INSTRUCTION',
    'EmbeddingError',
    'EmbeddingClient',
]

log = logging.getLogger('preflight.qa.embedding')

DEFAULT_QWEN3_QUERY_INSTRUCTION = (
    'Given a web search query, retrieve relevant passages that answer the query'
)

_DEFAULT_HTTP_LIMITS = httpx.Limits(
    max_connections=32,
    max_keepalive_connections=16,
    keepalive_expiry=30.0,
)
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024


def _read_bounded_json(response: httpx.Response, *, max_bytes: int, status: int) -> Any:
    raw_len = response.headers.get('content-length')
    if raw_len:
        stripped = raw_len.strip()
        if stripped.isascii() and stripped.isdigit() and int(stripped) > max_bytes:
            raise EmbeddingError('embedding response exceeded size limit', status_code=status)
    buf = bytearray()
    for chunk in response.iter_bytes():
        if len(buf) + len(chunk) > max_bytes:
            raise EmbeddingError('embedding response exceeded size limit', status_code=status)
        buf.extend(chunk)
    try:
        return json.loads(buf)
    except (ValueError, RecursionError):
        raise EmbeddingError('embedding endpoint returned invalid JSON', status_code=status) from None


class EmbeddingError(RuntimeError):
    """Sanitized failure from an OpenAI-compatible /embeddings endpoint."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.retryable = retryable


def _embeddings_url(base_url: str) -> httpx.URL:
    url = http_url(base_url)
    path = url.path.rstrip('/')
    if not path.endswith('/embeddings'):
        path = path + '/embeddings'
    return url.copy_with(path=path)


def _is_retryable_embedding_error(exc: Exception) -> bool:
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return True
    if isinstance(exc, EmbeddingError):
        return bool(exc.retryable)
    return False


class EmbeddingClient:
    """Native httpx client for OpenAI-compatible ``POST /embeddings`` APIs."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str,
        *,
        dimensions: int | None = None,
        timeout: float = 15.0,
        max_retries: int = 3,
        ca_file: str = '',
        trust_env: bool = False,
        query_instruction: str = '',
        transport: httpx.BaseTransport | None = None,
        remaining_fn: Callable[[], float | None] | None = None,
    ) -> None:
        if not model or not str(model).strip():
            raise ValueError('embedding model name is required')
        if not api_key or not str(api_key).strip():
            raise ValueError('embedding api_key is required')
        self.url = _embeddings_url(base_url)
        self.model = str(model).strip()
        self.dimensions = int(dimensions) if dimensions is not None else None
        self.timeout = float(timeout)
        self.max_retries = max(0, int(max_retries))
        self._remaining_fn = remaining_fn

        explicit_inst = (query_instruction or '').strip()
        if explicit_inst:
            self.query_instruction = explicit_inst
        elif 'qwen3-embedding' in self.model.lower():
            self.query_instruction = DEFAULT_QWEN3_QUERY_INSTRUCTION
        else:
            self.query_instruction = ''

        ca_path = (ca_file or '').strip()
        verify = ssl.create_default_context(cafile=ca_path) if ca_path else True
        self.client = httpx.Client(
            transport=transport,
            trust_env=bool(trust_env),
            verify=verify,
            follow_redirects=False,
            limits=_DEFAULT_HTTP_LIMITS,
            headers={'Authorization': f'Bearer {api_key}'},
        )
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self.client.close()

    def __enter__(self) -> EmbeddingClient:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def format_query(self, text: str) -> str:
        """Apply configured asymmetric query instruction when active."""
        if not self.query_instruction or text.startswith('Instruct: '):
            return text
        return f'Instruct: {self.query_instruction}\nQuery: {text}'

    def _parse_vectors(self, body: Any, expected_count: int) -> list[list[float]]:
        if not isinstance(body, dict) or not isinstance(body.get('data'), list):
            raise EmbeddingError('invalid embedding response payload')
        items = body['data']
        if len(items) != expected_count:
            raise EmbeddingError(
                f'embedding count mismatch: expected {expected_count}, got {len(items)}'
            )
        ordered: list[list[float] | None] = [None] * expected_count
        for pos, item in enumerate(items):
            if not isinstance(item, dict):
                raise EmbeddingError('invalid embedding item')
            idx = item.get('index', pos)
            if type(idx) is not int or not 0 <= idx < expected_count or ordered[idx] is not None:
                raise EmbeddingError('invalid or duplicate embedding index')
            vec = item.get('embedding')
            if not isinstance(vec, list) or not vec:
                raise EmbeddingError('missing float embedding vector')
            floats: list[float] = []
            for num in vec:
                if type(num) not in (int, float) or not isfinite(num):
                    raise EmbeddingError('non-finite embedding value')
                floats.append(float(num))
            if self.dimensions is not None and len(floats) != self.dimensions:
                raise ValueError('embedding size differs from QA_EMBEDDING_DIMENSIONS')
            ordered[idx] = floats
        return [vec for vec in ordered if vec is not None]

    def embed(
        self,
        texts: Sequence[str],
        *,
        is_query: bool = False,
        remaining_fn: Callable[[], float | None] | None = None,
    ) -> list[list[float]]:
        """Embed a sequence of texts, returning float vectors in input order."""
        items = list(texts)
        if not items:
            return []
        if self._closed:
            raise EmbeddingError('embedding client is closed')

        prepared = [self.format_query(text) for text in items] if is_query else items
        payload: dict[str, Any] = {
            'model': self.model,
            'input': prepared,
            'encoding_format': 'float',
        }
        if self.dimensions is not None:
            payload['dimensions'] = self.dimensions

        rem_cb = remaining_fn if remaining_fn is not None else self._remaining_fn
        policy = RetryPolicy(
            max_retries=self.max_retries,
            base_delay=0.5,
            max_delay=4.0,
            min_remaining_seconds=0.5,
        )

        def _once() -> list[list[float]]:
            left = rem_cb() if rem_cb is not None else None
            if left is not None and left <= 0:
                raise TimeoutError('embedding deadline exceeded')
            req_timeout = min(self.timeout, left) if left is not None else self.timeout
            timeout_cfg = httpx.Timeout(
                req_timeout,
                connect=min(10.0, req_timeout),
                pool=min(10.0, req_timeout),
            )
            with self.client.stream('POST', self.url, json=payload, timeout=timeout_cfg) as response:
                status = response.status_code
                if status != 200:
                    retryable = is_retryable_http_status(status)
                    retry_after = parse_retry_after(response, max_seconds=30.0) if retryable else None
                    raise EmbeddingError(
                        f'embedding endpoint returned HTTP {status}',
                        status_code=status,
                        retry_after=retry_after,
                        retryable=retryable,
                    )
                body = _read_bounded_json(response, max_bytes=_MAX_RESPONSE_BYTES, status=status)
            return self._parse_vectors(body, len(prepared))

        def _on_retry(attempt: int, delay: float, exc: Exception) -> None:
            status = getattr(exc, 'status_code', None)
            log.warning(
                'qa_embedding_retry model=%s attempt=%d delay=%.2f error=%s status=%s',
                self.model,
                attempt,
                delay,
                type(exc).__name__,
                status if status is not None else '-',
            )

        try:
            return run_with_retry(
                _once,
                policy=policy,
                is_retryable=_is_retryable_embedding_error,
                remaining_fn=rem_cb,
                on_retry=_on_retry,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            log.warning(
                'qa_embedding_transport_failed model=%s error=%s',
                self.model,
                type(exc).__name__,
            )
            raise
        except EmbeddingError as exc:
            log.warning(
                'qa_embedding_failed model=%s status=%s retryable=%s',
                self.model,
                exc.status_code if exc.status_code is not None else '-',
                exc.retryable,
            )
            raise

    def embed_query(
        self,
        text: str,
        *,
        remaining_fn: Callable[[], float | None] | None = None,
    ) -> list[float]:
        """Embed a single retrieval query with asymmetric instruction framing if enabled."""
        vectors = self.embed([text], is_query=True, remaining_fn=remaining_fn)
        return vectors[0]

    def __call__(
        self,
        texts: Sequence[str],
        *,
        is_query: bool = False,
        remaining_fn: Callable[[], float | None] | None = None,
    ) -> list[list[float]]:
        return self.embed(texts, is_query=is_query, remaining_fn=remaining_fn)
