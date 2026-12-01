import argparse
import logging
import signal
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from langchain_openai import OpenAIEmbeddings
from langsmith import tracing_context

from preflight_ai.modules.qa.knowledge import Knowledge
from preflight_ai.modules.qa.turns import PROMPTS, Turns
from preflight_ai.platform.config import Settings
from preflight_ai.platform.qa_docreader import DocReader
from preflight_ai.platform.qa_index_store import IndexStore
from preflight_ai.platform.qa_migration import check_runtime_schema
from preflight_ai.platform.qa_provider import QaProvider, http_origin, https_url
from preflight_ai.platform.qa_turn_store import TurnStore
from preflight_ai.platform.sop_v07_model import ExecutionError, create_structured_model, fit_input


log = logging.getLogger(__name__)


def _stores(settings):
    url = settings.qa_database_url or settings.database_url
    return TurnStore(url), IndexStore(url)


def api_services(settings):
    turn_store, index_store = _stores(settings)
    knowledge = Knowledge(index_store, provider=None, parser=None)
    turns = Turns(turn_store, knowledge=knowledge, model=None,
                  check_new_work=lambda: check_runtime_schema(turn_store.engine, require_initialized=True),
                  lease_seconds=settings.qa_lease_seconds, turn_timeout_seconds=settings.qa_turn_timeout_seconds)
    return turns, knowledge


def _model_adapter(model, settings):
    def invoke(operation, payload, schema):
        prompt = PROMPTS[operation]
        if fit_input(prompt, payload, schema) > settings.v07_model_context_tokens:
            raise ExecutionError('INPUT_BUDGET_EXCEEDED')
        return model('qa:' + operation, prompt, payload, schema,
                     timeout=settings.model_timeout_seconds, output_tokens=settings.v07_model_output_tokens)

    return invoke


def _embeddings(settings):
    if settings.model_backend == 'dify_workflow' and settings.qa_embedding_name:
        raise ValueError('QA_EMBEDDING_NAME is unsupported with MODEL_BACKEND=dify_workflow; '
                         'a validated embedding workflow is required.')
    if not settings.qa_embedding_name:
        if settings.qa_embedding_base_url or settings.qa_embedding_api_key.get_secret_value():
            raise ValueError('QA_EMBEDDING_NAME is required when configuring embeddings.')
        return None, 'lexical'
    url = https_url(settings.qa_embedding_base_url)
    key = settings.qa_embedding_api_key.get_secret_value()
    if not key:
        raise ValueError('QA_EMBEDDING_API_KEY is required when configuring embeddings.')
    client = OpenAIEmbeddings(model=settings.qa_embedding_name, base_url=str(url), api_key=key,
                              max_retries=0, request_timeout=settings.model_timeout_seconds,
                              check_embedding_ctx_length=False)

    def embed(texts):
        with tracing_context(enabled=False):
            return client.embed_documents(texts)

    return embed, str(url) + '|' + settings.qa_embedding_name


def _loop(stop, interval, step, name):
    while not stop.is_set():
        try:
            if step():
                continue
        except Exception:
            # The per-task state is recorded separately. Avoid printing inputs, URLs or credentials.
            log.warning('qa_worker step=%s unavailable', name)
        stop.wait(interval)


def serve(stop, *, turns, knowledge, poll_seconds):
    jobs = [(turns.once, 'turn'), (knowledge.once, 'index'), (knowledge.notify_once, 'callback')]
    with ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix='qa') as pool:
        futures = [pool.submit(_loop, stop, poll_seconds, step, name) for step, name in jobs]
        for future in futures:
            future.result()


def main():
    parser = argparse.ArgumentParser(description='运行问答、文档入库和回调处理。')
    parser.add_argument('--init-db', action='store_true')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    for name in ('httpx', 'openai'):
        logging.getLogger(name).setLevel(logging.ERROR)
    settings = Settings()
    turn_store, index_store = _stores(settings)
    try:
        check_runtime_schema(turn_store.engine, require_initialized=not args.init_db)
        if args.init_db:
            turn_store.initialize()
            index_store.initialize()
            return
        if not settings.qa_docreader_address or not settings.qa_docreader_engine:
            parser.error('QA_DOCREADER_ADDRESS and QA_DOCREADER_ENGINE are required.')
        if (not settings.model_name or not settings.qa_provider_token.get_secret_value()
                or (settings.model_backend == 'openai' and not settings.model_base_url)):
            parser.error('The model and the QA provider credential must be configured.')
        if settings.model_backend == 'dify_workflow' and not all((
                settings.dify_base_url, settings.dify_api_key.get_secret_value(),
                settings.dify_workflow_id, settings.dify_profile_id)):
            parser.error('DIFY_BASE_URL, DIFY_API_KEY, DIFY_WORKFLOW_ID and DIFY_PROFILE_ID must be configured.')
        http_origin(settings.qa_provider_base_url)
        http_origin(settings.qa_file_origin)
        embed, embedding_id = _embeddings(settings)
        provider = QaProvider(settings)
        model = create_structured_model(settings)
        reader = DocReader(settings.qa_docreader_address, engine=settings.qa_docreader_engine,
                           timeout=settings.qa_docreader_timeout_seconds)
        try:
            knowledge = Knowledge(index_store, provider=provider, parser=reader, embed=embed,
                                  lease_seconds=settings.qa_lease_seconds, embedding_id=embedding_id)
            turns = Turns(turn_store, knowledge=knowledge, model=_model_adapter(model, settings),
                          lease_seconds=settings.qa_lease_seconds, turn_timeout_seconds=settings.qa_turn_timeout_seconds)
            stop = Event()
            for signum in (signal.SIGINT, signal.SIGTERM):
                signal.signal(signum, lambda *_: stop.set())
            serve(stop, turns=turns, knowledge=knowledge, poll_seconds=settings.qa_poll_seconds)
        finally:
            reader.close()
            model.close()
            provider.close()
    finally:
        index_store.close()
        turn_store.close()


if __name__ == '__main__':
    main()
