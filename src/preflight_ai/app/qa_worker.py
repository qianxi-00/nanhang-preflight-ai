import argparse
import inspect
import json
import logging
from math import isfinite
import os
import signal
import ssl
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Event
from time import monotonic

import httpx
from langchain_openai import OpenAIEmbeddings
from langsmith import tracing_context
from openai import APIConnectionError, APIStatusError, APITimeoutError

from preflight_ai.modules.qa.knowledge import Knowledge
from preflight_ai.modules.qa.turns import PROMPTS, Turns, remaining_seconds
from preflight_ai.platform.config import Settings
from preflight_ai.platform.db_compat import is_server_dialect
from preflight_ai.platform.logging_setup import configure_logging
from preflight_ai.platform.qa_docreader import DocReader
from preflight_ai.platform.qa_index_store import IndexStore
from preflight_ai.platform.qa_migration import check_runtime_schema
from preflight_ai.platform.qa_provider import QaProvider, http_origin, http_origins, http_url
from preflight_ai.platform.qa_rerank import Reranker
from preflight_ai.platform.qa_sync_ledger import PgListenHub, WORKER_WAKE_CHANNEL, postgres_dsn
from preflight_ai.platform.qa_turn_store import TurnStore
from preflight_ai.platform.retry import (
    RetryPolicy,
    is_retryable_http_status,
    is_retryable_model_error,
    run_with_retry,
)
from preflight_ai.platform.sop_v07_model import ExecutionError, create_structured_model, fit_input


log = logging.getLogger(__name__)
_SCHEMA_RECHECK_SECONDS = 10
_PG_FALLBACK_POLL_SECONDS = 30.0
_EMBED_BACKFILL_INTERVAL_SECONDS = 30.0
_DEFAULT_INDEX_THREADS = 2
_MAX_INDEX_THREADS = 4


def _stores(settings):
    url = settings.qa_database_url or settings.database_url
    return TurnStore(url), IndexStore(url)


def _recent_check(check, seconds):
    """Rerun a passed check only after `seconds`. A failure is never reused."""
    passed = [None]

    def recheck():
        if passed[0] is None or monotonic() - passed[0] >= seconds:
            check()
            passed[0] = monotonic()

    return recheck


def api_services(settings):
    turn_store, index_store = _stores(settings)
    knowledge = Knowledge(index_store, provider=None, parser=None,
                          retrieval_top_k=settings.qa_retrieval_top_k)
    # Suggestions run on every debounced keystroke, and the full catalog check costs a dozen queries.
    schema = partial(check_runtime_schema, turn_store.engine, require_initialized=True)
    turns = Turns(turn_store, knowledge=knowledge, model=None,
                  check_new_work=_recent_check(schema, _SCHEMA_RECHECK_SECONDS),
                  lease_seconds=settings.qa_lease_seconds, turn_timeout_seconds=settings.qa_turn_timeout_seconds)
    return turns, knowledge


def _supports_kwarg(fn, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _supports_capability(model) -> bool:
    return _supports_kwarg(model, 'capability')


def _model_adapter(model, settings):
    pass_capability = _supports_capability(model)
    max_retries = max(0, int(getattr(settings, 'qa_model_retries', 3)))

    def invoke(operation, payload, schema):
        prompt = PROMPTS[operation]
        if fit_input(prompt, payload, schema) > settings.v07_model_context_tokens:
            raise ExecutionError('INPUT_BUDGET_EXCEEDED')
        policy = RetryPolicy(
            max_retries=max_retries,
            base_delay=0.4,
            max_delay=4.0,
            min_remaining_seconds=1.5,
        )

        def _once():
            # A reply after the turn deadline is discarded, so stop waiting there and free the turn loop.
            left = remaining_seconds()
            if left is not None and left <= 0:
                raise ExecutionError('MODEL_TIMEOUT')
            timeout = settings.model_timeout_seconds if left is None else min(settings.model_timeout_seconds, left)
            kwargs = {'timeout': timeout, 'output_tokens': settings.v07_model_output_tokens}
            if pass_capability:
                kwargs['capability'] = 'qa'
            return model('qa:' + operation, prompt, payload, schema, **kwargs)

        def _on_retry(attempt: int, delay: float, exc: Exception) -> None:
            log.warning(
                'qa_model_transport_retry operation=%s attempt=%d delay=%.2f error=%s code=%s',
                operation, attempt, delay, type(exc).__name__, getattr(exc, 'code', '-'),
            )

        # MODEL_INVALID_OUTPUT is intentionally handled in Turns._call so retries never multiply across layers.
        return run_with_retry(
            _once,
            policy=policy,
            is_retryable=lambda exc: is_retryable_model_error(
                exc, include_invalid_output=False, include_output_limit=False,
            ),
            remaining_fn=remaining_seconds,
            on_retry=_on_retry,
        )

    return invoke


def _embedding_retry_after(exc: Exception) -> float | None:
    response = getattr(exc, 'response', None)
    headers = getattr(response, 'headers', None)
    if headers is None:
        return None
    raw = headers.get('retry-after')
    if not raw:
        return None
    try:
        seconds = float(str(raw).strip())
    except ValueError:
        return None
    return seconds if isfinite(seconds) and seconds >= 0 else None


def _is_retryable_embedding_error(exc: Exception) -> bool:
    if isinstance(exc, (APITimeoutError, APIConnectionError, httpx.TimeoutException, httpx.TransportError)):
        return True
    if isinstance(exc, APIStatusError):
        status = getattr(exc, 'status_code', None)
        return isinstance(status, int) and is_retryable_http_status(status)
    return False


def _service_key(label, url, name, key):
    """None when an optional model service is off, otherwise its API key. The three settings go together."""
    key = key.get_secret_value()
    if not name:
        if url or key:
            raise ValueError(f'QA_{label}_NAME is required when configuring QA_{label}_*.')
        return None
    if not key:
        raise ValueError(f'QA_{label}_API_KEY is required when configuring QA_{label}_*.')
    return key


def _embeddings(settings):
    key = _service_key('EMBEDDING', settings.qa_embedding_base_url, settings.qa_embedding_name,
                       settings.qa_embedding_api_key)
    if key is None:
        return None, 'lexical'
    url = http_url(settings.qa_embedding_base_url)
    dimensions = settings.qa_embedding_dimensions
    ca_file = (getattr(settings, 'qa_embedding_ca_file', '') or getattr(settings, 'qa_provider_ca_file', '') or '').strip()
    verify = ssl.create_default_context(cafile=ca_file) if ca_file else True
    # Connect directly: proxy variables in the environment are ignored and redirects are not followed.
    http_client = httpx.Client(trust_env=False, verify=verify)
    client = OpenAIEmbeddings(model=settings.qa_embedding_name, base_url=str(url), api_key=key,
                              dimensions=dimensions, http_client=http_client,
                              max_retries=0, request_timeout=settings.qa_embedding_timeout_seconds,
                              check_embedding_ctx_length=False)
    policy = RetryPolicy(
        max_retries=max(0, int(getattr(settings, 'qa_embedding_retries', 3))),
        base_delay=0.5,
        max_delay=4.0,
        min_remaining_seconds=0.5,
    )

    def _on_retry(attempt: int, delay: float, exc: Exception) -> None:
        status = getattr(exc, 'status_code', None)
        log.warning(
            'qa_embedding_retry attempt=%d delay=%.2f error=%s status=%s',
            attempt, delay, type(exc).__name__, status if status is not None else '-',
        )

    base_timeout = float(settings.qa_embedding_timeout_seconds)

    def embed(texts):
        def _once():
            left = remaining_seconds()
            if left is not None and left <= 0:
                raise TimeoutError('qa turn deadline exceeded')
            req_timeout = min(base_timeout, left) if left is not None else base_timeout
            with tracing_context(enabled=False):
                return client.embed_documents(texts, timeout=req_timeout)

        vectors = run_with_retry(
            _once,
            policy=policy,
            is_retryable=_is_retryable_embedding_error,
            get_retry_after=_embedding_retry_after,
            remaining_fn=remaining_seconds,
            on_retry=_on_retry,
        )
        if dimensions is not None and any(len(vector) != dimensions for vector in vectors):
            raise ValueError('embedding size differs from QA_EMBEDDING_DIMENSIONS')
        return vectors

    embed.close = http_client.close
    # Stored vectors are compatible only with the same endpoint, model and requested size.
    return embed, _embedding_id(settings)


def _embedding_id(settings):
    if not settings.qa_embedding_name:
        raise ValueError('QA_EMBEDDING_NAME is required to identify the configured embedding model.')
    url = http_url(settings.qa_embedding_base_url)
    dimensions = settings.qa_embedding_dimensions
    return '|'.join([str(url), settings.qa_embedding_name, *([str(dimensions)] if dimensions else [])])


def _reranker(settings):
    key = _service_key('RERANK', settings.qa_rerank_base_url, settings.qa_rerank_name, settings.qa_rerank_api_key)
    if key is None:
        return None
    ca_file = (getattr(settings, 'qa_rerank_ca_file', '') or getattr(settings, 'qa_provider_ca_file', '') or '').strip()
    max_retries = max(0, int(getattr(settings, 'qa_rerank_retries', 3)))
    return Reranker(
        settings.qa_rerank_base_url,
        settings.qa_rerank_name,
        key,
        timeout=settings.qa_rerank_timeout_seconds,
        ca_file=ca_file,
        max_retries=max_retries,
    )


def _resolved_index_threads(
    index_threads=None,
    *,
    is_server_db: bool = False,
    is_postgres: bool = False,
) -> int:
    if index_threads is not None:
        return max(1, min(_MAX_INDEX_THREADS, int(index_threads)))
    raw = os.environ.get('QA_INDEX_CONCURRENCY', '').strip()
    if raw:
        try:
            return max(1, min(_MAX_INDEX_THREADS, int(raw)))
        except ValueError:
            pass
    return _DEFAULT_INDEX_THREADS if (is_server_db or is_postgres) else 1


def _loop(stop, interval, step, name, *, wake=None, fallback_interval=_PG_FALLBACK_POLL_SECONDS):
    failures = 0
    while not stop.is_set():
        gen = wake.generation() if wake is not None else None
        try:
            busy = step()
        except Exception as exc:
            failures += 1
            delay = max(interval, min(60, 2 ** min(failures - 1, 6)))
            log.warning('qa_worker step=%s error=%s consecutive_failures=%s retry_in=%s',
                        name, type(exc).__name__, failures, delay)
            stop.wait(delay)
        else:
            failures = 0
            if not busy:
                if wake is not None:
                    wake.wait_since(gen, stop, fallback_interval)
                else:
                    stop.wait(interval)


def serve(stop, *, turns, knowledge, poll_seconds, turn_threads=1, index_threads=None):
    # A turn mostly waits on the model. The loops share the queue through SKIP LOCKED claims and leases.
    turns_engine = getattr(getattr(turns, 'store', None), 'engine', None)
    knowledge_engine = getattr(getattr(knowledge, 'store', None), 'engine', None)
    pg_dsn = postgres_dsn(turns_engine) or postgres_dsn(knowledge_engine)
    server_db = is_server_dialect(turns_engine) or is_server_dialect(knowledge_engine)
    idx_workers = _resolved_index_threads(index_threads, is_server_db=server_db)
    hub = PgListenHub(pg_dsn, (WORKER_WAKE_CHANNEL,)) if pg_dsn is not None else None
    wakes = {
        'turn': hub.signal(WORKER_WAKE_CHANNEL, 'turn') if hub is not None else None,
        'index': hub.signal(WORKER_WAKE_CHANNEL, 'index') if hub is not None else None,
        'callback': hub.signal(WORKER_WAKE_CHANNEL, 'callback') if hub is not None else None,
    }
    def _index_step():
        started = monotonic()
        busy = knowledge.once()
        if busy:
            log.info('qa_index_step_done duration_ms=%.1f', (monotonic() - started) * 1000)
        return busy

    backfill_fn = getattr(knowledge, 'backfill_one_embedding', None)
    pass_backfill_stop = callable(backfill_fn) and _supports_kwarg(backfill_fn, 'stop')

    def _backfill_step():
        started = monotonic()
        busy = (
            knowledge.backfill_one_embedding(stop=stop)
            if pass_backfill_stop
            else knowledge.backfill_one_embedding()
        )
        if busy:
            log.info('qa_embedding_backfill_step duration_ms=%.1f', (monotonic() - started) * 1000)
        return busy

    jobs = (
        [(turns.once, 'turn')] * turn_threads
        + [(_index_step, 'index')] * idx_workers
        + [(knowledge.notify_once, 'callback')]
    )
    if getattr(knowledge, 'embed', None) is not None and callable(getattr(knowledge, 'backfill_one_embedding', None)):
        jobs.append((_backfill_step, 'embed_backfill'))

    def _job_interval(name: str) -> float:
        if name == 'embed_backfill':
            return _EMBED_BACKFILL_INTERVAL_SECONDS
        if wakes.get(name) is None and name in ('index', 'callback'):
            return max(poll_seconds, 1.0)
        return poll_seconds

    try:
        with ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix='qa') as pool:
            futures = [
                pool.submit(
                    _loop,
                    stop,
                    _job_interval(name),
                    step,
                    name,
                    wake=wakes.get(name),
                )
                for step, name in jobs
            ]
            for future in futures:
                future.result()
    finally:
        if hub is not None:
            hub.close()


def main():
    parser = argparse.ArgumentParser(description='运行问答、文档入库和回调处理。')
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--init-db', action='store_true')
    actions.add_argument('--backfill-embeddings', action='store_true',
                         help='为可检索但缺少当前向量的已完成版本补算向量后退出，不改切片、解析状态和回调。')
    actions.add_argument('--embedding-status', action='store_true',
                         help='只读统计缺少当前模型向量的已完成内容版本数量，不调用模型。')
    parser.add_argument('--bootstrap-empty-faq', action='store_true',
                        help='仅在全新空库从未发布过任何 FAQ 快照时自动发布首版快照，避免 KNOWLEDGE_NOT_READY。')
    args = parser.parse_args()
    configure_logging('qa-worker')
    settings = Settings()
    log.info('qa_worker_boot backend=%s turn_concurrency=%d init_db=%s',
             settings.model_backend, settings.qa_turn_concurrency, args.init_db)
    turn_store, index_store = _stores(settings)
    try:
        check_runtime_schema(turn_store.engine, require_initialized=not args.init_db)
        if args.init_db:
            turn_store.initialize()
            index_store.initialize()
            if args.bootstrap_empty_faq and turn_store.ensure_fresh_faq_ready():
                log.info('qa_fresh_faq_bootstrapped')
            return
        if args.embedding_status:
            print(json.dumps({'versions': index_store.embedding_backlog_count(_embedding_id(settings))}))
            return
        embed, embedding_id = _embeddings(settings)
        try:
            if args.backfill_embeddings:
                if embed is None:
                    parser.error('QA_EMBEDDING_* must be configured to backfill embeddings.')
                index_store.ensure_schema()
                knowledge = Knowledge(index_store, provider=None, parser=None, embed=embed, embedding_id=embedding_id)
                result = knowledge.backfill_embeddings()
                print(json.dumps(result, ensure_ascii=False))
                if result['failed']:
                    raise SystemExit(1)
                return
            route = settings.capability_route('qa')
            if (not settings.qa_provider_token.get_secret_value()
                    or (settings.model_backend != 'hiagent_workflow' and not route.model_name)
                    or (settings.model_backend == 'openai' and not settings.model_base_url)):
                parser.error('The model and the QA provider credential must be configured.')
            if settings.model_backend == 'dify_workflow' and not all((
                    settings.dify_base_url, route.api_key, route.workflow_id, route.profile_id)):
                parser.error('DIFY_BASE_URL, DIFY_API_KEY, DIFY_WORKFLOW_ID and DIFY_PROFILE_ID must be configured.')
            if settings.model_backend == 'hiagent_workflow' and not all((
                    settings.hiagent_base_url, route.api_key)):
                parser.error('HIAGENT_BASE_URL and HIAGENT_API_KEY (or HIAGENT_QA_API_KEY) must be configured.')
            http_origin(settings.qa_provider_base_url)
            http_origins(settings.qa_file_origin)
            turn_store.ensure_schema()
            if args.bootstrap_empty_faq and turn_store.ensure_fresh_faq_ready():
                log.info('qa_fresh_faq_bootstrapped')
            index_store.ensure_schema()
            reranker = _reranker(settings)
            provider = QaProvider(settings)
            model = create_structured_model(settings)
            reader = DocReader(settings.qa_docreader_address, engine=settings.qa_docreader_engine,
                               timeout=settings.qa_docreader_timeout_seconds,
                               chunk_max_chars=settings.qa_chunk_max_chars,
                               chunk_overlap_chars=settings.qa_chunk_overlap_chars)
            try:
                knowledge = Knowledge(index_store, provider=provider, parser=reader, embed=embed, rerank=reranker,
                                      lease_seconds=settings.qa_lease_seconds, embedding_id=embedding_id,
                                      retrieval_top_k=settings.qa_retrieval_top_k)
                turns = Turns(turn_store, knowledge=knowledge, model=_model_adapter(model, settings),
                              lease_seconds=settings.qa_lease_seconds, turn_timeout_seconds=settings.qa_turn_timeout_seconds,
                              model_retries=settings.qa_model_retries)
                stop = Event()
                for signum in (signal.SIGINT, signal.SIGTERM):
                    signal.signal(signum, lambda *_: stop.set())
                log.info('qa_worker_ready embedding_mode=%s turn_threads=%d file_origin=%s',
                         'lexical' if embed is None else 'vector', settings.qa_turn_concurrency,
                         settings.qa_file_origin)
                serve(stop, turns=turns, knowledge=knowledge, poll_seconds=settings.qa_poll_seconds,
                      turn_threads=settings.qa_turn_concurrency)
            finally:
                reader.close()
                model.close()
                provider.close()
                if reranker is not None:
                    reranker.close()
        finally:
            if embed is not None and hasattr(embed, 'close'):
                embed.close()
    finally:
        index_store.close()
        turn_store.close()


if __name__ == '__main__':
    main()
