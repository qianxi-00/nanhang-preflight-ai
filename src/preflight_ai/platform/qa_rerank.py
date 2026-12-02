"""Optional reranking through the `/rerank` API offered by SiliconFlow, Jina and vLLM."""
from math import isfinite

import httpx

from preflight_ai.platform.qa_provider import http_url


class RerankError(RuntimeError):
    pass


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
    def __init__(self, base_url, model, api_key, *, timeout, transport=None):
        url = http_url(base_url)
        self.url = url.copy_with(path=url.path.rstrip('/') + '/rerank')
        self.model = model
        # Connect directly: proxy variables in the environment are ignored and redirects are not followed.
        self.client = httpx.Client(transport=transport, trust_env=False, timeout=timeout,
                                   headers={'Authorization': 'Bearer ' + api_key})

    def close(self):
        self.client.close()

    def __call__(self, query, documents):
        """Return one relevance score per document, in input order."""
        try:
            response = self.client.post(self.url, json={
                'model': self.model, 'query': query, 'documents': documents,
                'top_n': len(documents), 'return_documents': False,
            })
            if response.status_code != 200:
                raise ValueError('unexpected rerank status')
            return _scores(response.json()['results'], len(documents))
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            raise RerankError('重排服务暂不可用。') from None
