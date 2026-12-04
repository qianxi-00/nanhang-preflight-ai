import argparse
import inspect
import logging
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event, Thread
from time import monotonic, sleep

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from sqlalchemy.exc import SQLAlchemyError

from preflight_ai.modules.meeting_minutes.v07 import MinutesError, generate
from preflight_ai.modules.sop_review.v07_queue import Queue
from preflight_ai.modules.sop_review.v07_review import ReviewError, review
from preflight_ai.modules.sop_review.v07_service import MAIN_LIVE, MINUTES, SopService
from preflight_ai.modules.sop_review.v08_final_evidence import reconcile_final, validate_stage_prior
from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_model import ExecutionError, create_structured_model
from preflight_ai.platform.sop_v07_runtime import ModelSlots, TaskRuntime
from preflight_ai.platform.sop_v07_store import LeaseLost, Store


log = logging.getLogger('sop.v07.worker')
CLAIM_COOLDOWN_SECONDS = 60
STORAGE_BACKOFF_MAX_SECONDS = 5


def stack(exc):
    frames = traceback.extract_tb(exc.__traceback__)
    return type(exc).__name__ + ''.join(f'\n  {frame.filename}:{frame.lineno} in {frame.name}' for frame in frames)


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
                    main_baseline=None, supplement_baseline=None, phase_final=True, phase_seal=False,
                    group_max_points=None, overlap_segments=None, asr_glossary=None):
    """Resolve the sealed V0.8 evidence before either the audit or the minutes consume it."""
    adjudicate = phase == 'final' and phase_seal
    prior = supplement_baseline if supplement_baseline is not None else main_baseline
    if adjudicate:
        validate_stage_prior(rules, segments, prior, supplement=supplement_baseline is not None)
    evidence = {}
    coverage = review(runtime=runtime, rules=rules, segments=segments, phase=phase, through_seq=through_seq,
                      reviewed_seq=reviewed_seq, previous=previous, main_baseline=main_baseline,
                      phase_final=phase_final, phase_seal=phase_seal,
                      group_max_points=group_max_points, overlap_segments=overlap_segments,
                      asr_glossary=asr_glossary,
                      **({'final_candidates': evidence} if adjudicate else {}))
    if not adjudicate:
        return coverage
    reconciled, summary = reconcile_final(runtime=runtime, rules=rules, segments=segments, prior=prior, final=coverage,
                                          candidates=evidence['scans'], findings=evidence['findings'],
                                          asr_glossary=asr_glossary)
    runtime.memo('final_conflict_recheck_summary', lambda: summary)
    return reconciled


class Worker:
    def __init__(self, service, model):
        self.queue = Queue(service)
        self.store = service.store
        self.settings = service.settings
        self.model = model
        self.slots = ModelSlots(self.store, self.settings)
        self.cooldowns = {}
        self.storage_failures = 0
        self.storage_retry_at = 0

    @contextmanager
    def heartbeat(self, claim, *, cancel_event=None):
        done = Event()
        period = min(1.5, self.settings.v07_lease_seconds / 3) if claim['kind'] == MAIN_LIVE else self.settings.v07_lease_seconds / 3

        def renew():
            while not done.wait(period):
                try:
                    self.store.renew(claim, self.settings.v07_lease_seconds)
                except LeaseLost:
                    if cancel_event is not None:
                        cancel_event.set()
                    return
                except (SQLAlchemyError, psycopg.Error):
                    log.warning('lease_renew_failed task_id=%s', claim['id'])
                except Exception as exc:
                    log.error('lease_renew_error task_id=%s error=%s', claim['id'], stack(exc))
                    if cancel_event is not None:
                        cancel_event.set()
                    return

        thread = Thread(target=renew, daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()

    def build_result(self, claim, *, cancel_event=None):
        plan = claim['plan']
        if not self.queue.model_matches(plan):
            raise ExecutionError('MODEL_CONFIGURATION_CHANGED', retryable=True)
        runtime = TaskRuntime(self.store, claim, self.slots, self.model, cancel_event=cancel_event)
        rules, sources, main, previous, supplement = self.store.execution_inputs(claim)
        phase = claim['phase']
        overlap_segments = (
            self.settings.main_review_overlap_segments if phase == 'main'
            else self.settings.supplement_review_overlap_segments if phase == 'supplement'
            else None
        )
        group_max_points = (
            self.settings.sop_final_group_max_points if phase == 'final'
            else self.settings.sop_group_max_points
        )
        coverage = review_coverage(
            runtime=runtime, rules=rules, segments=sources, phase=phase, through_seq=claim['target'],
            reviewed_seq=plan['reviewed_seq'], previous=previous, main_baseline=main, supplement_baseline=supplement,
            phase_final=bool(claim['phase_final']), phase_seal=plan.get('protocol') == '0.8.0',
            group_max_points=group_max_points, overlap_segments=overlap_segments,
            asr_glossary=self.settings.asr_glossary,
        )
        if claim['kind'] != MINUTES:
            return coverage
        minutes_extra = (
            {'asr_glossary': self.settings.asr_glossary}
            if 'asr_glossary' in inspect.signature(generate).parameters
            else {}
        )
        minutes = generate(runtime=runtime, rules=rules, segments=sources, meeting_info=plan['meeting_info'],
                           main_baseline=main, final_coverage=coverage,
                           align_final_evidence=plan.get('protocol') == '0.8.0',
                           retry_generation=len(plan.get('reruns', [])),
                           **minutes_extra)
        runtime.memo('coverage_reconciliation', lambda: {
            'main_task_id': plan['main_baseline'], 'main_changes': reconciliation(main, coverage),
            'supplement_task_id': plan['supplement_baseline'], 'supplement_changes': reconciliation(supplement, coverage),
        })
        return {'final_sop_coverage': coverage, 'minutes': minutes, 'main_omitted_rule_ids': main['omitted_rule_ids']}

    def execute(self, claim):
        task_id, kind = claim['id'], claim['kind']
        log.info('task_start task_id=%s kind=%s through=%s recovery=%s',
                 task_id, kind, claim['target'], claim['recoveries'])
        cancel_event = Event()
        try:
            with self.heartbeat(claim, cancel_event=cancel_event):
                try:
                    params = inspect.signature(self.build_result).parameters
                    if 'cancel_event' in params or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                    ):
                        result = self.build_result(claim, cancel_event=cancel_event)
                    else:
                        result = self.build_result(claim)
                except (ReviewError, MinutesError, ExecutionError) as exc:
                    log.warning('task_failure task_id=%s kind=%s code=%s', task_id, kind, exc.code)
                    self.queue.fail(claim, exc.code, exc.retryable)
                except (SQLAlchemyError, psycopg.Error, LeaseLost):
                    raise
                except Exception as exc:
                    log.error('task_failure task_id=%s kind=%s code=INTERNAL_ERROR error=%s', task_id, kind, stack(exc))
                    self.queue.fail(claim, 'INTERNAL_ERROR', True)
                else:
                    self.queue.complete(claim, result)
                    log.info('task_done task_id=%s kind=%s', task_id, kind)
        except LeaseLost:
            log.info('task_lease_lost task_id=%s kind=%s', task_id, kind)
        except (SQLAlchemyError, psycopg.Error) as exc:
            log.warning('task_storage_error task_id=%s kind=%s error=%s', task_id, kind, type(exc).__name__)
        except Exception as exc:
            log.error('task_settle_error task_id=%s kind=%s error=%s', task_id, kind, stack(exc))

    def claims(self):
        now = monotonic()
        if now < self.storage_retry_at:
            return
        self.cooldowns = {meeting: until for meeting, until in self.cooldowns.items() if until > now}
        try:
            for meeting_id in self.queue.candidates(limit=32 + len(self.cooldowns)):
                if meeting_id in self.cooldowns:
                    continue
                try:
                    claim = self.queue.claim(meeting_id)
                except (SQLAlchemyError, psycopg.Error):
                    raise
                except Exception as exc:
                    self.cooldowns[meeting_id] = monotonic() + CLAIM_COOLDOWN_SECONDS
                    log.error('task_claim_error meeting_id=%r error=%s', meeting_id, stack(exc))
                    continue
                if claim:
                    self.storage_failures = 0
                    yield claim
        except (SQLAlchemyError, psycopg.Error) as exc:
            self.storage_failures = min(self.storage_failures + 1, 4)
            delay = min(STORAGE_BACKOFF_MAX_SECONDS, 2 ** (self.storage_failures - 1))
            self.storage_retry_at = monotonic() + delay
            log.warning('worker_storage_error error=%s delay=%s', type(exc).__name__, delay)
            return
        self.storage_failures = 0

    def run_one(self):
        for claim in self.claims():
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
                    try:
                        future.result()
                    except Exception as exc:
                        log.error('worker_future_error error=%s', stack(exc))
                active -= finished
                if len(active) < count:
                    for claim in self.claims():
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
