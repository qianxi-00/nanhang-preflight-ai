import argparse
import inspect
import json
import logging
import os
import signal
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock, Semaphore, Thread
from time import monotonic

from preflight_ai.modules.qa.knowledge import Knowledge, _JobTaken
from preflight_ai.modules.qa.turns import PROMPTS, Turns, remaining_seconds
from preflight_ai.platform.config import Settings
from preflight_ai.platform.db_compat import is_server_dialect
from preflight_ai.platform.logging_setup import configure_logging
from preflight_ai.platform.qa_docreader import DocReader
from preflight_ai.platform.qa_embedding import EmbeddingClient
from preflight_ai.platform.qa_index_store import IndexStore
from preflight_ai.platform.qa_migration import check_runtime_schema
from preflight_ai.platform.qa_provider import QaProvider, http_origin, http_origins, http_url
from preflight_ai.platform.qa_rerank import Reranker
from preflight_ai.platform.qa_sync_ledger import PgListenHub, WORKER_WAKE_CHANNEL, postgres_dsn
from preflight_ai.platform.qa_turn_store import TurnStore
from preflight_ai.platform.retry import (
    RetryPolicy,
    is_retryable_model_error,
    run_with_retry,
)
from preflight_ai.platform.sop_v07_model import ExecutionError, create_structured_model, fit_input
from preflight_ai.platform.wakeup import AdaptivePoll, TOPIC_QA_WORK, WakeupBus


log = logging.getLogger(__name__)
_SCHEMA_RECHECK_SECONDS = 300.0
_PG_FALLBACK_POLL_SECONDS = 30.0
_EMBED_BACKFILL_INTERVAL_SECONDS = 30.0
_FAQ_EMBED_PREWARM_INTERVAL_SECONDS = 10.0
_INDEX_GC_INTERVAL_SECONDS = 300.0
_TURN_POLL_MAX_SECONDS = 1.5
_INDEX_POLL_MAX_SECONDS = 3.0
_UDP_TURN_POLL_MAX_SECONDS = 5.0
_UDP_INDEX_POLL_MAX_SECONDS = 10.0
_UDP_CALLBACK_POLL_MAX_SECONDS = 10.0
_DEFAULT_INDEX_THREADS = 2
_MAX_INDEX_THREADS = 4


def _stores(settings, *, role='qa_worker', engine=None):
    url = settings.qa_database_url or settings.database_url
    turn_kwargs = {'role': role, 'engine': engine}
    if _supports_kwarg(TurnStore.__init__, 'legacy_cutover'):
        turn_kwargs['legacy_cutover'] = bool(getattr(settings, 'qa_legacy_cutover', False))
    turn_store = TurnStore(url, **turn_kwargs)
    index_kwargs = {}
    if _supports_kwarg(IndexStore.__init__, 'role'):
        index_kwargs['role'] = role
    if engine is not None and _supports_kwarg(IndexStore.__init__, 'engine'):
        index_kwargs['engine'] = engine
    return turn_store, IndexStore(url, **index_kwargs)


def _recent_check(check, seconds):
    """Rerun a passed check only after `seconds`. A failure is never reused."""
    from preflight_ai.app.qa_services import _recent_check as _cached_check

    return _cached_check(check, seconds, clock=lambda: monotonic())


def api_services(settings, *, engine=None):
    """Backward-compatible wrapper delegating to lightweight ``qa_services.api_services``."""
    from preflight_ai.app.qa_services import api_services as _api_services

    return _api_services(settings, engine=engine, schema_checker=check_runtime_schema)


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
    ca_file = (getattr(settings, 'qa_embedding_ca_file', '') or getattr(settings, 'qa_provider_ca_file', '') or '').strip()
    client = EmbeddingClient(
        settings.qa_embedding_base_url,
        settings.qa_embedding_name,
        key,
        dimensions=settings.qa_embedding_dimensions,
        timeout=settings.qa_embedding_timeout_seconds,
        max_retries=getattr(settings, 'qa_embedding_retries', 3),
        ca_file=ca_file,
        query_instruction=getattr(settings, 'qa_embedding_query_instruction', ''),
        remaining_fn=lambda: remaining_seconds(),
    )
    # Stored vectors are compatible only with the same endpoint, model and requested size.
    return client, _embedding_id(settings)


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
    kwargs = {
        'timeout': settings.qa_rerank_timeout_seconds,
        'ca_file': ca_file,
        'max_retries': max_retries,
    }
    instruction = (getattr(settings, 'qa_rerank_instruction', '') or '').strip()
    if _supports_kwarg(Reranker.__init__, 'instruction'):
        kwargs['instruction'] = instruction
    return Reranker(
        settings.qa_rerank_base_url,
        settings.qa_rerank_name,
        key,
        **kwargs,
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


def _loop(stop, interval, step, name, *, wake=None, poll=None, fallback_interval=_PG_FALLBACK_POLL_SECONDS):
    failures = 0
    while not stop.is_set():
        gen = wake.generation() if wake is not None else None
        try:
            busy = step()
        except Exception as exc:
            failures += 1
            delay = max(interval, min(60, 2 ** min(failures - 1, 6)))
            log.warning(
                'qa_worker step=%s error=%s consecutive_failures=%s retry_in=%s',
                name,
                type(exc).__name__,
                failures,
                delay,
                exc_info=not isinstance(exc, (TimeoutError, ConnectionError, OSError)),
            )
            stop.wait(delay)
        else:
            failures = 0
            if busy:
                if poll is not None:
                    poll.mark_busy()
            else:
                if wake is not None:
                    wake.wait_since(gen, stop, fallback_interval)
                elif poll is not None:
                    poll.wait(stop_event=stop)
                else:
                    stop.wait(interval)


def _dispatch_loop(
    stop: Event,
    *,
    name: str,
    max_workers: int,
    claim_fn,
    process_fn,
    poll: AdaptivePoll,
    wake=None,
    fallback_interval: float = _PG_FALLBACK_POLL_SECONDS,
    on_processed=None,
) -> None:
    """Single-dispatcher loop that claims work sequentially and fans execution out to a bounded worker pool.

    Eliminates N-thread idle lock polling against MySQL while preserving full ``max_workers`` concurrency.
    """
    workers = max(1, int(max_workers))
    slots = Semaphore(workers)
    slot_freed = Event()
    failures = 0

    def _run_claim(claim) -> None:
        try:
            process_fn(claim)
            if on_processed is not None:
                on_processed()
        except Exception as exc:
            log.warning('qa_worker step=%s worker_error=%s', name, type(exc).__name__, exc_info=True)
        finally:
            slots.release()
            slot_freed.set()
            poll.wake()
            if wake is not None:
                wake.notify()

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f'qa-{name}') as pool:
        while not stop.is_set():
            if not slots.acquire(blocking=False):
                slot_freed.clear()
                if slots.acquire(blocking=False):
                    pass
                else:
                    slot_freed.wait(timeout=0.2)
                    continue
            gen = wake.generation() if wake is not None else None
            try:
                claim = claim_fn()
            except Exception as exc:
                slots.release()
                failures += 1
                delay = max(poll.initial, min(60, 2 ** min(failures - 1, 6)))
                log.warning(
                    'qa_worker step=%s error=%s consecutive_failures=%s retry_in=%s',
                    name,
                    type(exc).__name__,
                    failures,
                    delay,
                    exc_info=not isinstance(exc, (TimeoutError, ConnectionError, OSError)),
                )
                stop.wait(delay)
                continue

            failures = 0
            if claim is None:
                slots.release()
                if wake is not None:
                    wake.wait_since(gen, stop, fallback_interval)
                else:
                    poll.wait(stop_event=stop)
                continue
            if not claim:
                # Expired turn finalized synchronously during claim(); keep draining immediately.
                slots.release()
                poll.mark_busy()
                continue

            poll.mark_busy()
            try:
                pool.submit(_run_claim, claim)
            except Exception:
                slots.release()
                raise


def _supports_direct_turn_dispatch(turns) -> bool:
    return (
        callable(getattr(turns, 'claim_next', None))
        and callable(getattr(turns, 'process_claim', None))
        and 'once' not in getattr(turns, '__dict__', {})
    )


def _supports_direct_index_dispatch(knowledge) -> bool:
    return (
        isinstance(knowledge, Knowledge)
        and 'once' not in getattr(knowledge, '__dict__', {})
        and callable(getattr(getattr(knowledge, 'store', None), 'claim', None))
    )


def _process_index_claim(knowledge: Knowledge, claim, *, stop: Event | None = None) -> None:
    if stop is not None and stop.is_set():
        return
    started = monotonic()
    try:
        with knowledge._heartbeat(claim):
            if _supports_kwarg(knowledge._index, 'stop'):
                knowledge._index(claim, stop=stop)
            else:
                knowledge._index(claim)
    except _JobTaken:
        log.warning('qa_index job was taken over or superseded; result discarded')
    else:
        log.info('qa_index_step_done duration_ms=%.1f', (monotonic() - started) * 1000)


def serve(stop, *, turns, knowledge, poll_seconds, turn_threads=1, index_threads=None, wakeup_bus=None):
    """Run QA worker with single-dispatcher turn/index schedulers, bounded pools, UDP wakeup, and AdaptivePoll."""
    turns_engine = getattr(getattr(turns, 'store', None), 'engine', None)
    knowledge_engine = getattr(getattr(knowledge, 'store', None), 'engine', None)
    pg_dsn = postgres_dsn(turns_engine) or postgres_dsn(knowledge_engine)
    server_db = is_server_dialect(turns_engine) or is_server_dialect(knowledge_engine)
    turn_workers = max(1, int(turn_threads))
    idx_workers = _resolved_index_threads(index_threads, is_server_db=server_db)

    hub = PgListenHub(pg_dsn, (WORKER_WAKE_CHANNEL,)) if pg_dsn is not None else None
    wakes = {
        'turn': hub.signal(WORKER_WAKE_CHANNEL, 'turn') if hub is not None else None,
        'index': hub.signal(WORKER_WAKE_CHANNEL, 'index') if hub is not None else None,
        'callback': hub.signal(WORKER_WAKE_CHANNEL, 'callback') if hub is not None else None,
    }

    base_poll = max(0.005, float(poll_seconds))
    turn_poll = AdaptivePoll(
        initial=base_poll,
        max_interval=max(base_poll, _TURN_POLL_MAX_SECONDS),
        factor=1.5,
        active_interval=min(base_poll, 0.05),
        stop_event=stop,
    )
    index_poll = AdaptivePoll(
        initial=base_poll,
        max_interval=max(base_poll, _INDEX_POLL_MAX_SECONDS),
        factor=1.5,
        active_interval=min(base_poll, 0.05),
        stop_event=stop,
    )
    callback_poll = AdaptivePoll(
        initial=base_poll,
        max_interval=max(base_poll, _INDEX_POLL_MAX_SECONDS),
        factor=1.5,
        active_interval=min(base_poll, 0.05),
        stop_event=stop,
    )

    def _wake_target(name: str) -> None:
        target_poll = {'turn': turn_poll, 'index': index_poll, 'callback': callback_poll}.get(name)
        if target_poll is not None:
            target_poll.wake()
        target_wake = wakes.get(name)
        if target_wake is not None:
            target_wake.notify()

    def _on_udp_wakeup(payload: str) -> None:
        tag = payload.partition(':')[2] if ':' in payload else ''
        if tag in ('turn', 'index', 'callback'):
            _wake_target(tag)
        else:
            for key in ('turn', 'index', 'callback'):
                _wake_target(key)

    owns_bus = wakeup_bus is None
    bus = WakeupBus() if owns_bus else wakeup_bus
    udp_listener = bus.listen(TOPIC_QA_WORK, on_wakeup=_on_udp_wakeup)
    if udp_listener.active:
        turn_poll.max_interval = max(base_poll, _UDP_TURN_POLL_MAX_SECONDS)
        index_poll.max_interval = max(base_poll, _UDP_INDEX_POLL_MAX_SECONDS)
        callback_poll.max_interval = max(base_poll, _UDP_CALLBACK_POLL_MAX_SECONDS)

    def _startup_warmup() -> None:
        if stop.is_set():
            return
        try:
            from preflight_ai.modules.qa.knowledge import _tokenizer

            _tokenizer()
        except Exception as exc:
            log.debug('qa_startup_tokenizer_warmup_error error=%s', type(exc).__name__)
        if stop.is_set():
            return
        store = getattr(knowledge, 'store', None)
        warm_fn = getattr(store, 'warm_active_lexical_cache', None)
        if callable(warm_fn):
            try:
                warmed = warm_fn(stop=stop)
                if warmed:
                    log.info('qa_startup_lex_warmup_done versions=%d', warmed)
            except Exception as exc:
                log.debug('qa_startup_lex_warmup_error error=%s', type(exc).__name__)
        if not stop.is_set() and getattr(knowledge, 'embed', None) is not None:
            precompute_fn = getattr(turns, 'precompute_faq_embeddings', None)
            if callable(precompute_fn):
                try:
                    precompute_fn(block=False)
                except Exception as exc:
                    log.debug('qa_startup_faq_embed_warmup_error error=%s', type(exc).__name__)

    def _index_step():
        started = monotonic()
        busy = knowledge.once()
        if busy:
            log.info('qa_index_step_done duration_ms=%.1f', (monotonic() - started) * 1000)
            _wake_target('callback')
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

    def _turn_dispatcher() -> None:
        if _supports_direct_turn_dispatch(turns):
            _dispatch_loop(
                stop,
                name='turn',
                max_workers=turn_workers,
                claim_fn=turns.claim_next,
                process_fn=turns.process_claim,
                poll=turn_poll,
                wake=wakes['turn'],
            )
        else:
            _loop(stop, base_poll, turns.once, 'turn', wake=wakes['turn'], poll=turn_poll)

    def _index_dispatcher() -> None:
        if _supports_direct_index_dispatch(knowledge):
            _dispatch_loop(
                stop,
                name='index',
                max_workers=idx_workers,
                claim_fn=lambda: knowledge.store.claim(knowledge.lease_seconds),
                process_fn=lambda claim: _process_index_claim(knowledge, claim, stop=stop),
                poll=index_poll,
                wake=wakes['index'],
                on_processed=lambda: _wake_target('callback'),
            )
        else:
            _loop(stop, base_poll, _index_step, 'index', wake=wakes['index'], poll=index_poll)

    def _callback_dispatcher() -> None:
        _loop(stop, base_poll, knowledge.notify_once, 'callback', wake=wakes['callback'], poll=callback_poll)

    dispatchers = [
        ('qa-turn-dispatch', _turn_dispatcher),
        ('qa-index-dispatch', _index_dispatcher),
        ('qa-callback-dispatch', _callback_dispatcher),
    ]
    if getattr(knowledge, 'embed', None) is not None and callable(backfill_fn):
        dispatchers.append((
            'qa-embed-backfill',
            lambda: _loop(stop, _EMBED_BACKFILL_INTERVAL_SECONDS, _backfill_step, 'embed_backfill'),
        ))
    index_store = getattr(knowledge, 'store', None)
    turn_store = getattr(turns, 'store', None)
    gc_fn = getattr(index_store, 'gc_old_versions', None)
    if callable(gc_fn):
        gc_min_age = max(float(getattr(turns, 'turn_timeout_seconds', 120)) * 2.0, 300.0)
        supports_exclude = _supports_kwarg(gc_fn, 'exclude_versions')
        pinned_fn = getattr(turn_store, 'active_pinned_versions', None)

        def _gc_step():
            kwargs = {'min_age_seconds': gc_min_age}
            if supports_exclude and callable(pinned_fn):
                kwargs['exclude_versions'] = pinned_fn()
            cleaned = gc_fn(**kwargs)
            return bool(cleaned)

        dispatchers.append((
            'qa-index-gc',
            lambda: _loop(stop, _INDEX_GC_INTERVAL_SECONDS, _gc_step, 'index_gc'),
        ))

    faq_precompute_fn = getattr(turns, 'precompute_faq_embeddings', None)
    faq_prewarm_thread: Thread | None = None
    if getattr(knowledge, 'embed', None) is not None and callable(faq_precompute_fn):
        pass_prewarm_raise = _supports_kwarg(faq_precompute_fn, 'raise_on_error')

        def _faq_prewarm_loop() -> None:
            failures = 0
            while not stop.is_set():
                try:
                    if pass_prewarm_raise:
                        faq_precompute_fn(block=True, raise_on_error=True)
                    else:
                        faq_precompute_fn(block=True)
                except Exception as exc:
                    failures += 1
                    delay = min(300.0, _FAQ_EMBED_PREWARM_INTERVAL_SECONDS * (2 ** min(failures - 1, 5)))
                    log.warning(
                        'qa_worker step=faq_embed_prewarm error=%s consecutive_failures=%s retry_in=%s',
                        type(exc).__name__, failures, delay,
                    )
                    stop.wait(delay)
                else:
                    failures = 0
                    stop.wait(_FAQ_EMBED_PREWARM_INTERVAL_SECONDS)

        faq_prewarm_thread = Thread(target=_faq_prewarm_loop, name='qa-faq-embed-prewarm', daemon=True)

    threads: list[Thread] = []
    errors: list[BaseException] = []
    errors_lock = Lock()

    def _run_dispatcher(fn) -> None:
        try:
            fn()
        except BaseException as exc:
            with errors_lock:
                errors.append(exc)
            stop.set()

    warmup_thread: Thread | None = None
    try:
        if not stop.is_set():
            warmup_thread = Thread(target=_startup_warmup, name='qa-startup-warmup', daemon=True)
            warmup_thread.start()
            if faq_prewarm_thread is not None:
                faq_prewarm_thread.start()
        for thread_name, fn in dispatchers:
            thread = Thread(target=_run_dispatcher, args=(fn,), name=thread_name, daemon=True)
            thread.start()
            threads.append(thread)
        for thread in threads:
            thread.join()
        if errors:
            raise errors[0]
    finally:
        if warmup_thread is not None and warmup_thread.is_alive():
            warmup_thread.join(timeout=2.0)
        if faq_prewarm_thread is not None and faq_prewarm_thread.is_alive():
            faq_prewarm_thread.join(timeout=2.0)
        udp_listener.close()
        if owns_bus:
            bus.close()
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
    actions.add_argument('--publish-faq', action='store_true',
                         help='按当前已启用的 FAQ 重新发布快照并自愈缺失快照行，不启动常驻服务。')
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
        if args.publish_faq:
            turn_store.ensure_schema()
            etag, items = turn_store.complete_faq_sync()
            log.info('qa_faq_published_manual etag=%s count=%d', etag, len(items))
            print(json.dumps({'etag': etag, 'enabled_faq_count': len(items)}, ensure_ascii=False))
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
                knowledge_kwargs = {
                    'provider': provider,
                    'parser': reader,
                    'embed': embed,
                    'rerank': reranker,
                    'lease_seconds': settings.qa_lease_seconds,
                    'embedding_id': embedding_id,
                    'retrieval_top_k': settings.qa_retrieval_top_k,
                }
                if _supports_kwarg(Knowledge.__init__, 'synonyms'):
                    knowledge_kwargs['synonyms'] = getattr(settings, 'qa_synonyms', None)
                knowledge = Knowledge(index_store, **knowledge_kwargs)
                turn_lease_seconds = min(
                    settings.qa_lease_seconds,
                    max(30, settings.qa_turn_timeout_seconds // 2),
                )
                turns = Turns(turn_store, knowledge=knowledge, model=_model_adapter(model, settings),
                              lease_seconds=turn_lease_seconds, turn_timeout_seconds=settings.qa_turn_timeout_seconds,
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
                if 'turns' in locals() and hasattr(turns, 'close'):
                    turns.close()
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
