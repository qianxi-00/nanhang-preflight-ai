import argparse
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event, Thread
from time import sleep

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from sqlalchemy.exc import SQLAlchemyError

from preflight_ai.modules.meeting_minutes.v07 import MinutesError, generate
from preflight_ai.modules.sop_review.v07_queue import Queue
from preflight_ai.modules.sop_review.v07_review import ReviewError, review
from preflight_ai.modules.sop_review.v07_service import MINUTES, SopService
from preflight_ai.modules.sop_review.v08_final_evidence import reconcile_final, validate_stage_prior
from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_model import ExecutionError, create_structured_model
from preflight_ai.platform.sop_v07_runtime import ModelSlots, TaskRuntime
from preflight_ai.platform.sop_v07_store import LeaseLost, Store


log = logging.getLogger('sop.v07.worker')


def reconciliation(prior, final):
    def decision(rule):
        return {'status': rule['status'], 'covered_by': rule['covered_by'], 'points': {
            point['point_name']: [point['status'], point['evidence_segment_ids']] for point in rule['point_results']
        }}

    if prior is None:
        return []
    before = {rule['rule_id']: decision(rule) for rule in prior['rules']}
    changes = []
    for rule in final['rules']:
        rule_id = rule['rule_id']
        after = decision(rule)
        if before[rule_id] != after:
            changes.append({'rule_id': rule_id, 'before': before[rule_id], 'after': after})
    return changes


def review_coverage(*, runtime, rules, segments, phase, through_seq, reviewed_seq=0, previous=None,
                    main_baseline=None, supplement_baseline=None, phase_final=True, phase_seal=False):
    """Resolve the sealed V0.8 evidence before either the audit or the minutes consume it."""
    adjudicate = phase == 'final' and phase_seal
    prior = supplement_baseline if supplement_baseline is not None else main_baseline
    if adjudicate:
        validate_stage_prior(rules, segments, prior, supplement=supplement_baseline is not None)
    evidence = {}
    coverage = review(runtime=runtime, rules=rules, segments=segments, phase=phase, through_seq=through_seq,
                      reviewed_seq=reviewed_seq, previous=previous, main_baseline=main_baseline,
                      phase_final=phase_final, phase_seal=phase_seal,
                      **({'final_candidates': evidence} if adjudicate else {}))
    if not adjudicate:
        return coverage
    return reconcile_final(runtime=runtime, rules=rules, segments=segments, prior=prior, final=coverage,
                           candidates=evidence['scans'], findings=evidence['findings'])


class Worker:
    def __init__(self, service, model):
        self.queue = Queue(service)
        self.store = service.store
        self.settings = service.settings
        self.model = model
        self.slots = ModelSlots(self.store, self.settings)

    @contextmanager
    def heartbeat(self, claim):
        done = Event()
        period = self.settings.v07_lease_seconds / 3

        def renew():
            while not done.wait(period):
                try:
                    self.store.renew(claim, self.settings.v07_lease_seconds)
                except LeaseLost:
                    return
                except SQLAlchemyError:
                    log.warning('lease_renew_failed task_id=%s', claim['id'])

        thread = Thread(target=renew, daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()

    def build_result(self, claim):
        plan = claim['plan']
        if not self.queue.model_matches(plan):
            raise ExecutionError('MODEL_CONFIGURATION_CHANGED', retryable=True)
        runtime = TaskRuntime(self.store, claim, self.slots, self.model)
        rules, sources, main, previous, supplement = self.store.execution_inputs(claim)
        coverage = review_coverage(
            runtime=runtime, rules=rules, segments=sources, phase=claim['phase'], through_seq=claim['target'],
            reviewed_seq=plan['reviewed_seq'], previous=previous, main_baseline=main, supplement_baseline=supplement,
            phase_final=bool(claim['phase_final']), phase_seal=plan.get('protocol') == '0.8.0',
        )
        if claim['kind'] != MINUTES:
            return coverage
        minutes = generate(runtime=runtime, rules=rules, segments=sources, meeting_info=plan['meeting_info'],
                           main_baseline=main, final_coverage=coverage,
                           align_final_evidence=plan.get('protocol') == '0.8.0')
        runtime.memo('coverage_reconciliation', lambda: {
            'main_task_id': plan['main_baseline'], 'main_changes': reconciliation(main, coverage),
            'supplement_task_id': plan['supplement_baseline'], 'supplement_changes': reconciliation(supplement, coverage),
        })
        return {'final_sop_coverage': coverage, 'minutes': minutes, 'main_omitted_rule_ids': main['omitted_rule_ids']}

    def execute(self, claim):
        log.info('task_start task_id=%s kind=%s through=%s recovery=%s',
                 claim['id'], claim['kind'], claim['target'], claim['recoveries'])
        try:
            with self.heartbeat(claim):
                try:
                    result = self.build_result(claim)
                except (ReviewError, MinutesError, ExecutionError) as exc:
                    log.warning('task_failure task_id=%s code=%s', claim['id'], exc.code)
                    self.queue.fail(claim, exc.code, exc.retryable)
                except (SQLAlchemyError, psycopg.Error, LeaseLost):
                    raise
                except Exception:
                    log.error('task_failure task_id=%s code=INTERNAL_ERROR', claim['id'])
                    self.queue.fail(claim, 'INTERNAL_ERROR', True)
                else:
                    self.queue.complete(claim, result)
                    log.info('task_done task_id=%s kind=%s', claim['id'], claim['kind'])
        except LeaseLost:
            log.info('task_lease_lost task_id=%s', claim['id'])
        except (SQLAlchemyError, psycopg.Error):
            log.warning('task_storage_error task_id=%s', claim['id'])

    def run_one(self):
        for meeting_id in self.queue.candidates():
            if claim := self.queue.claim(meeting_id):
                self.execute(claim)
                return True
        return False

    def run(self):
        count = self.settings.worker_concurrency
        with ThreadPoolExecutor(max_workers=count, thread_name_prefix='sop') as executor:
            active = set()
            while True:
                finished = {future for future in active if future.done()}
                for future in finished:
                    future.result()
                active -= finished
                if len(active) < count:
                    for meeting_id in self.queue.candidates():
                        if claim := self.queue.claim(meeting_id):
                            active.add(executor.submit(self.execute, claim))
                        if len(active) == count:
                            break
                sleep(0.2)


def init_db(store):
    store.setup()
    if store.postgres:
        with PostgresSaver.from_conn_string(store.postgres_dsn) as saver:
            saver.setup()


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument('--init-db', action='store_true')
    commands.add_argument('--probe-model', action='store_true')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    settings = Settings()
    try:
        if args.init_db:
            init_db(Store(settings.database_url))
            return
        model = create_structured_model(settings)
        try:
            log.info('structured_model method=%s', model.probe(settings.model_timeout_seconds))
            if not args.probe_model:
                store = Store(settings.database_url)
                store.ready()
                Worker(SopService(store, settings), model).run()
        finally:
            model.close()
    except ExecutionError as exc:
        log.error('worker_start_failed code=%s', exc.code)
        raise SystemExit(1) from None
    except (SQLAlchemyError, psycopg.Error):
        log.error('worker_storage_unavailable')
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
