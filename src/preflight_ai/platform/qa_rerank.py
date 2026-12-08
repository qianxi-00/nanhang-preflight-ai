"""Optional reranking through the `/rerank` API offered by SiliconFlow, Jina and vLLM."""
import logging
from math import isfinite
import ssl

import httpx

from preflight_ai.platform.qa_provider import http_url
from preflight_ai.platform.retry import RetryPolicy, is_retryable_http_status, run_with_retry


log = logging.getLogger(__name__)


class RerankError(RuntimeError):
    pass


class _TransientRerankError(Exception):
    def __init__(self, status_code: int, retry_after: float | None = None):
        super().__init__(f'transient rerank status {status_code}')
        self.status_code = status_code
        self.retry_after = retry_after


def _retry_after_seconds(response: httpx.Response) -> float | None:
    raw = response.headers.get('retry-after')
    if not raw:
        return None
    try:
        seconds = float(raw.strip())
    except ValueError:
        return None
    return seconds if isfinite(seconds) and seconds >= 0 else None


def _scores(results, count):
    scores = [None] * count
    for item in results:
        index, score = item['index'], item['relevance_score']
        if (type(index) is not int or not 0 <= index < count or scores[index] is not None
                or type(score) not in (int, float) or not isfinite(score)):
            raise ValueError('invalid rerank result')
        scores[index] = score
    if None in scores:
        raise ValueError('incomplete rerank result')
    return scores


class Reranker:
    def __init__(self, base_url, model, api_key, *, timeout, transport=None, ca_file='', max_retries=3):
        url = http_url(base_url)
        self.url = url.copy_with(path=url.path.rstrip('/') + '/rerank')
        self.model = model
        self.timeout = float(timeout)
        self.max_retries = max(0, int(max_retries))
        ca_path = (ca_file or '').strip()
        verify = ssl.create_default_context(cafile=ca_path) if ca_path else True
        # Connect directly: proxy variables in the environment are ignored and redirects are not followed.
        self.client = httpx.Client(transport=transport, trust_env=False, timeout=timeout, verify=verify,
                                   headers={'Authorization': 'Bearer ' + api_key})

    def close(self):
        self.client.close()

    def __call__(self, query, documents):
        """Return one relevance score per document, in input order."""
        from preflight_ai.modules.qa.turns import remaining_seconds

        policy = RetryPolicy(
            max_retries=self.max_retries,
            base_delay=0.3,
            max_delay=2.0,
            min_remaining_seconds=0.5,
        )

        def _once():
            left = remaining_seconds()
            if left is not None and left <= 0:
                raise RerankError('重排服务暂不可用。')
            req_timeout = min(self.timeout, left) if left is not None else self.timeout
            response = self.client.post(
                self.url,
                json={
                    'model': self.model, 'query': query, 'documents': documents,
                    'top_n': len(documents), 'return_documents': False,
                },
                timeout=req_timeout,
            )
            if response.status_code != 200:
                if is_retryable_http_status(response.status_code):
                    raise _TransientRerankError(response.status_code, _retry_after_seconds(response))
                raise ValueError('unexpected rerank status')
            return _scores(response.json()['results'], len(documents))

        def _on_retry(attempt: int, delay: float, exc: Exception) -> None:
            status = getattr(exc, 'status_code', None)
            log.warning(
                'qa_rerank_retry attempt=%d delay=%.2f error=%s status=%s',
                attempt, delay, type(exc).__name__, status if status is not None else '-',
            )

        try:
            return run_with_retry(
                _once,
                policy=policy,
                is_retryable=lambda exc: isinstance(exc, (httpx.TransportError, httpx.TimeoutException, _TransientRerankError)),
                remaining_fn=remaining_seconds,
                on_retry=_on_retry,
            )
        except (httpx.HTTPError, _TransientRerankError, KeyError, TypeError, ValueError):
            raise RerankError('重排服务暂不可用。') from None
