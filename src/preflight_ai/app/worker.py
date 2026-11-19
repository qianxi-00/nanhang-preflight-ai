import logging
from concurrent.futures import ThreadPoolExecutor
from time import sleep

from preflight_ai.modules.sop_review.runner import Runner
from preflight_ai.modules.sop_review.service import ReviewService
from preflight_ai.platform.config import Settings
from preflight_ai.platform.model import ChatModel
from preflight_ai.platform.store import Store


def main():
    settings = Settings()
    store = Store(settings.database_url)
    runner = Runner(ReviewService(store, settings), ChatModel(settings))
    active = {}
    with ThreadPoolExecutor(max_workers=settings.worker_concurrency) as pool:
        while True:
            for ident, future in list(active.items()):
                if future.done():
                    try:
                        future.result()
                    except Exception as exc:
                        logging.error('worker failure: %s', type(exc).__name__)
                    del active[ident]
            for ident in store.candidates():
                if ident in active:
                    continue
                if len(active) >= settings.worker_concurrency:
                    break
                claim = runner.claim(ident)
                if claim:
                    active[ident] = pool.submit(runner.perform, claim)
            sleep(0.25)


if __name__ == '__main__':
    main()
