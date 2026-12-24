"""Optional reranking through the `/rerank` API offered by SiliconFlow, Jina and vLLM."""
import json
import logging
from math import isfinite
import ssl

import httpx

from preflight_ai.platform.qa_provider import http_url
from preflight_ai.platform.retry import (
    RetryPolicy,
    is_retryable_http_status,
    parse_retry_after,
    run_with_retry,
)


log = logging.getLogger(__name__)
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


def _read_bounded_json(response: httpx.Response, *, max_bytes: int):
    raw_len = response.headers.get('content-length')
    if raw_len:
        stripped = raw_len.strip()
        if stripped.isascii() and stripped.isdigit() and int(stripped) > max_bytes:
            raise ValueError('rerank response exceeded size limit')
    buf = bytearray()
    for chunk in response.iter_bytes():
        if len(buf) + len(chunk) > max_bytes:
            raise ValueError('rerank response exceeded size limit')
        buf.extend(chunk)
    try:
        return json.loads(buf)
    except (ValueError, RecursionError):
        raise ValueError('invalid rerank json') from None


class RerankError(RuntimeError):
    pass


class _RerankStatusError(ValueError):
    def __init__(self, status_code: int):
        super().__init__(f'unexpected rerank status {status_code}')
        self.status_code = status_code


class _TransientRerankError(Exception):
    def __init__(self, status_code: int, retry_after: float | None = None):
        super().__init__(f'transient rerank status {status_code}')
        self.status_code = status_code
        self.retry_after = retry_after


def _rerank_url(base_url: str) -> httpx.URL:
    url = http_url(base_url)
    path = url.path.rstrip('/')
    if not path.endswith('/rerank'):
        path = path + '/rerank'
    return url.copy_with(path=path)


def _scores(results, count: int) -> list[float]:
    if count <= 0:
        return []
    if not isinstance(results, list) or not results:
        raise ValueError('empty rerank result')
    scores: list[float | None] = [None] * count
    for item in results:
        if not isinstance(item, dict):
            raise ValueError('invalid rerank item')
        index, score = item['index'], item['relevance_score']
        if (type(index) is not int or not 0 <= index < count or scores[index] is not None
                or type(score) not in (int, float) or not isfinite(score)):
            raise ValueError('invalid rerank result')
        scores[index] = float(score)
    # Tolerate partial results (< len(documents)) from SiliconFlow/Jina by padding omitted items with 0.0.
    return [0.0 if val is None else val for val in scores]


class Reranker:
    def __init__(
        self,
        base_url,
        model,
        api_key,
        *,
        timeout,
        transport=None,
        ca_file='',
        max_retries=3,
        instruction: str = '',
    ):
        self.url = _rerank_url(base_url)
        self.model = model
        self.timeout = float(timeout)
        self.max_retries = max(0, int(max_retries))
        self.instruction = (instruction or '').strip()
        ca_path = (ca_file or '').strip()
        verify = ssl.create_default_context(cafile=ca_path) if ca_path else True
        # Connect directly: proxy variables in the environment are ignored and redirects are not followed.
        self.client = httpx.Client(
            transport=transport,
            trust_env=False,
            timeout=timeout,
            verify=verify,
            follow_redirects=False,
            headers={'Authorization': 'Bearer ' + api_key},
        )

    def close(self):
        self.client.close()

    def __call__(self, query, documents):
        """Return one relevance score per document, in input order."""
        if not documents:
            return []
        from preflight_ai.modules.qa.turns import remaining_seconds

        policy = RetryPolicy(
            max_retries=self.max_retries,
            base_delay=0.3,
            max_delay=2.0,
            min_remaining_seconds=0.5,
        )
        payload = {
            'model': self.model,
            'query': query,
            'documents': documents,
            'top_n': len(documents),
            'return_documents': False,
        }
        if self.instruction:
            payload['instruction'] = self.instruction

        def _once():
            left = remaining_seconds()
            if left is not None and left <= 0:
                raise RerankError('重排服务暂不可用。')
            req_timeout = min(self.timeout, left) if left is not None else self.timeout
            with self.client.stream('POST', self.url, json=payload, timeout=req_timeout) as response:
                if response.status_code != 200:
                    if is_retryable_http_status(response.status_code):
                        raise _TransientRerankError(
                            response.status_code,
                            parse_retry_after(response, max_seconds=30.0),
                        )
                    raise _RerankStatusError(response.status_code)
                body = _read_bounded_json(response, max_bytes=_MAX_RESPONSE_BYTES)
            if not isinstance(body, dict) or 'results' not in body:
                raise ValueError('missing rerank results')
            return _scores(body['results'], len(documents))

        def _on_retry(attempt: int, delay: float, exc: Exception) -> None:
            status = getattr(exc, 'status_code', None)
            log.warning(
                'qa_rerank_retry model=%s attempt=%d delay=%.2f error=%s status=%s',
                self.model, attempt, delay, type(exc).__name__, status if status is not None else '-',
            )

        try:
            return run_with_retry(
                _once,
                policy=policy,
                is_retryable=lambda exc: isinstance(exc, (httpx.TransportError, httpx.TimeoutException, _TransientRerankError)),
                remaining_fn=remaining_seconds,
                on_retry=_on_retry,
            )
        except RerankError:
            log.warning('qa_rerank_failed model=%s error=DeadlineExceeded status=-', self.model)
            raise
        except (httpx.HTTPError, _TransientRerankError, KeyError, TypeError, ValueError) as exc:
            status = getattr(exc, 'status_code', None)
            log.warning(
                'qa_rerank_failed model=%s error=%s status=%s',
                self.model, type(exc).__name__, status if status is not None else '-',
            )
            raise RerankError('重排服务暂不可用。') from None
