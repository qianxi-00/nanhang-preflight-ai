import argparse
import inspect
import logging
import signal
import traceback
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from threading import Event, Lock, Thread
from time import monotonic, sleep

from preflight_ai.modules.meeting_minutes._v07_content import (
    DRAFT_PROMPT,
    DRAFT_RETRY_PROMPT,
    build_draft_prompt,
    build_draft_retry_prompt,
)
from preflight_ai.modules.meeting_minutes.v07 import (
    MinutesError,
    _COMPLEX_QA_STAGE,
    _PREFIX as _MINUTES_PREFIX,
    _compact_rule,
    _draft_topic,
    _is_macro_overview_rule,
    generate,
    pre_route_meeting,
    verified_topic_key_for,
)
from preflight_ai.modules.sop_review.v07_queue import Queue
from preflight_ai.modules.sop_review.v07_review import (
    ReviewError,
    _Findings,
    _combine_scans,
    _digest,
    _findings,
    _locked_segments,
    _ordered_parallel,
    _parallel_limit,
    _read_baseline,
    _scan_request,
    _snapshot,
    review,
)
from preflight_ai.modules.sop_review.v07_service import MAIN_LIVE, MINUTES, SopService
from preflight_ai.modules.sop_review.v07_windows import WindowBudgetError, transcript_windows
from preflight_ai.modules.sop_review.v08_final_evidence import (
    _POLICY as _RECHECK_POLICY,
    _conflict_kind,
    _recheck_point,
    _recheck_rule_batch,
    reconcile_final,
    validate_stage_prior,
)
from preflight_ai.platform.asr_glossary import merged_asr_glossary
from preflight_ai.platform.config import Settings
from preflight_ai.platform.db_compat import db_error_types
from preflight_ai.platform.logging_setup import configure_logging
from preflight_ai.platform.sop_v07_model import ExecutionError, create_structured_model
from preflight_ai.platform.sop_v07_runtime import ModelSlots, TaskRuntime
from preflight_ai.platform.sop_v07_store import LeaseLost, Store
from preflight_ai.platform.wakeup import AdaptivePoll, TOPIC_SOP_TASK, WakeupBus


_DB_ERRORS = db_error_types()
log = logging.getLogger('sop.v07.worker')
CLAIM_COOLDOWN_SECONDS = 60
STORAGE_BACKOFF_MAX_SECONDS = 5
SETTLE_RETRY_DELAYS = (0.25, 0.5, 1.0)
PG_LISTEN_FALLBACK_SECONDS = 30.0
NON_PG_IDLE_POLL_SECONDS = 1.5
UDP_IDLE_POLL_SECONDS = 5.0
_REAL_SLEEP = sleep


def stack(exc):
    frames = traceback.extract_tb(exc.__traceback__)
    return type(exc).__name__ + ''.join(f'\n  {frame.filename}:{frame.lineno} in {frame.name}' for frame in frames)


def _safe_failure_detail(exc: Exception) -> str:
    """Return a short, transcript-free failure summary suitable for structured logs."""
    if isinstance(exc, ExecutionError):
        status = getattr(exc, 'status', None)
        base = f'{type(exc).__name__}:{exc.code}'
        return f'{base}(status={status})' if status is not None else base
    if isinstance(exc, MinutesError):
        return f'MinutesError:{exc.code}'
    raw = ' '.join(str(exc).split())
    if len(raw) > 120:
        raw = raw[:117] + '...'
    return f'{type(exc).__name__}:{raw}' if raw else type(exc).__name__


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


class _ScopedCancelEvent:
    """Child cancel event that fires when either its local flag or parent cancel_event is set."""

    def __init__(self, parent: Event | None = None):
        self._parent = parent
        self._local = Event()

    def set(self) -> None:
        self._local.set()

    def is_set(self) -> bool:
        return self._local.is_set() or (self._parent is not None and self._parent.is_set())

    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        if self._parent is None:
            return self._local.wait(timeout)
        if timeout is None:
            while not self.is_set():
                self._local.wait(0.1)
            return True
        deadline = monotonic() + max(0.0, float(timeout))
        while True:
            if self.is_set():
                return True
            rem = deadline - monotonic()
            if rem <= 0:
                return False
            if self._local.wait(min(0.1, rem)):
                return True


def _derive_runtime(runtime, cancel_event):
    if not isinstance(runtime, TaskRuntime):
        return runtime
    derived = TaskRuntime.__new__(TaskRuntime)
    derived.store = runtime.store
    derived.claim = runtime.claim
    derived.slots = runtime.slots
    derived.model = runtime.model
    derived.cancel_event = cancel_event
    derived._model_kwargs = runtime._model_kwargs
    derived.limits = runtime.limits
    derived.deadline = runtime.deadline
    return derived


def _route_endpoint(settings, route) -> str:
    explicit = getattr(route, 'base_url', None)
    if explicit:
        return str(explicit).strip().rstrip('/')
    if route.backend == 'hiagent_workflow':
        return str(getattr(settings, 'hiagent_base_url', '') or '').strip().rstrip('/')
    return str(getattr(settings, 'model_base_url', '') or '').strip().rstrip('/')


def _same_non_thinking_final_route(settings) -> bool:
    """Return True when sop_final_review and sop_review resolve to the exact same non-thinking model route."""
    if settings is None or not hasattr(settings, 'capability_route'):
        return False
    scan_route = settings.capability_route('sop_review')
    final_route = settings.capability_route('sop_final_review')
    return (
        scan_route.thinking == 'disabled'
        and final_route.thinking == 'disabled'
        and scan_route.backend == final_route.backend
        and scan_route.model_name == final_route.model_name
        and scan_route.api_key == final_route.api_key
        and scan_route.transport_mode == final_route.transport_mode
        and _route_endpoint(settings, scan_route) == _route_endpoint(settings, final_route)
    )


def _deep_verify_uncovered(runtime, key: str, group: list[dict], segments: list[dict],
                           index: dict, asr_glossary: dict[str, str] | None) -> dict[tuple[str, str], dict]:
    """Deep verification for points judged uncovered by both prior and fast-scan."""
    marked = [dict(segment, source_start=0, source_end=len(segment['text'])) for segment in segments]

    def fits_group(sub_group: list[dict], window: list[dict]) -> bool:
        prompt, payload = _scan_request('final', sub_group, window, asr_glossary=asr_glossary)
        return runtime.fits(prompt, payload, _Findings)

    def verify_sub(sub_key: str, sub_group: list[dict]) -> list[dict]:
        if fits_group(sub_group, marked):
            windows = [marked]
        else:
            try:
                windows = transcript_windows(segments, lambda w: fits_group(sub_group, w))
            except WindowBudgetError:
                if len(sub_group) > 1:
                    mid = len(sub_group) // 2
                    return verify_sub(f'{sub_key}:l', sub_group[:mid]) + verify_sub(f'{sub_key}:r', sub_group[mid:])
                pts = sub_group[0]['recognitionPoints']
                if len(pts) > 1:
                    mid = len(pts) // 2
                    return (
                        verify_sub(f'{sub_key}:l', [{**sub_group[0], 'recognitionPoints': pts[:mid]}])
                        + verify_sub(f'{sub_key}:r', [{**sub_group[0], 'recognitionPoints': pts[mid:]}])
                    )
                return []
        if len(windows) == 1:
            prompt, payload = _scan_request('final', sub_group, windows[0], asr_glossary=asr_glossary)
            scan = _findings(
                runtime, sub_key, prompt, payload, index, full_segments=windows[0],
                capability='sop_final_review', asr_glossary=asr_glossary,
            )
            eligible = {r['id'] for r in sub_group}
            return _combine_scans(
                runtime, sub_key, 'final', sub_group, [scan], marked, index, eligible, {},
                capability='sop_final_review', asr_glossary=asr_glossary,
            )

        def scan_win(item):
            wi, win = item
            prompt, payload = _scan_request('final', sub_group, win, asr_glossary=asr_glossary)
            return _findings(
                runtime, f'{sub_key}:w{wi}', prompt, payload, index, full_segments=win,
                capability='sop_final_review', asr_glossary=asr_glossary,
            )

        scans = _ordered_parallel(list(enumerate(windows)), scan_win, limit=_parallel_limit(runtime))
        eligible = {r['id'] for r in sub_group}
        return _combine_scans(
            runtime, sub_key, 'final', sub_group, scans, marked, index, eligible, {},
            capability='sop_final_review', asr_glossary=asr_glossary,
        )

    resolved = {}
    for row in verify_sub(key, group):
        if row['status'] == 'covered' and row['evidence']:
            resolved[row['rule_id'], row['point_name']] = {
                'rule_id': row['rule_id'],
                'point_name': row['point_name'],
                'status': 'covered',
                'explanation': row['explanation'],
                'evidence': row['evidence'],
                'counterevidence': row.get('counterevidence', []),
            }
    return resolved


@contextmanager
def _use_pool(pool: ThreadPoolExecutor | None, *, max_workers: int, prefix: str):
    if pool is not None:
        yield pool
        return
    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=prefix) as owned:
        yield owned


def review_coverage(*, runtime, rules, segments, phase, through_seq, reviewed_seq=0, previous=None,
                    main_baseline=None, supplement_baseline=None, phase_final=True, phase_seal=True,
                    group_max_points=None, overlap_segments=None, asr_glossary=None,
                    on_rule_confirmed=None, settings=None, recheck_pool=None):
    """Resolve the sealed V0.8 evidence before either the audit or the minutes consume it."""
    adjudicate = phase == 'final'
    prior = supplement_baseline if supplement_baseline is not None else main_baseline
    if adjudicate:
        validate_stage_prior(rules, segments, prior, supplement=supplement_baseline is not None)
    if not adjudicate:
        return review(
            runtime=runtime, rules=rules, segments=segments, phase=phase, through_seq=through_seq,
            reviewed_seq=reviewed_seq, previous=previous, main_baseline=main_baseline,
            phase_final=phase_final, phase_seal=True,
            group_max_points=group_max_points, overlap_segments=overlap_segments,
            asr_glossary=asr_glossary,
        )

    # Independent full scan + streaming group-level escalation:
    # - Always recheck prior/final conflicts (batched per rule to avoid 1-point-1-call fragmentation).
    # - When sop_final_review == sop_review (same non-thinking route), skip zero-gain deep rescan of
    #   both_uncovered points inside ALREADY-covered rules; keep deep verify for entire uncovered rules.
    effective_settings = (
        settings
        or getattr(runtime, 'settings', None)
        or getattr(getattr(runtime, 'model', None), 'settings', None)
    )
    skip_covered_rule_deep_verify = _same_non_thinking_final_route(effective_settings)
    snap_rules = _snapshot(rules)
    full_point_counts = {r['id']: len(r['recognitionPoints']) for r in snap_rules}
    index, last = _locked_segments(segments)
    scope = prior.get('phase_scope')
    old = _read_baseline(prior, snap_rules, index, scope=scope,
                         through_seq=last['main' if scope == 'main' else 'supplement'])
    stream_seed = _digest([_RECHECK_POLICY, snap_rules, segments, prior, merged_asr_glossary(asr_glossary)])
    prelaunched_rechecks: dict = {}
    prelaunched_uncovered: dict = {}
    stream_lock = Lock()
    limit = max(2, _parallel_limit(runtime))
    recheck_cancel = _ScopedCancelEvent(getattr(runtime, 'cancel_event', None))
    recheck_runtime = _derive_runtime(runtime, recheck_cancel)

    with _use_pool(recheck_pool, max_workers=limit, prefix='sop-recheck') as pool:
        def on_group_complete(group, group_scans, group_points):
            scans_by_point = defaultdict(list)
            for row in group_scans:
                scans_by_point[row['rule_id'], row['point_name']].append(row)
            points_by_name = {(row['rule_id'], row['point_name']): row for row in group_points}

            uncovered_rules = []
            confirmed_in_group: list[tuple[dict, dict]] = []
            for rule in group:
                rule_id = rule['id']
                rule_has_escalation = False
                rule_point_findings = {}
                rule_conflicts: list[tuple[tuple[str, str], dict]] = []
                both_uncovered_pts = []

                for point in rule['recognitionPoints']:
                    name = (rule_id, point['name'])
                    final_pt = points_by_name.get(name)
                    if final_pt is None or name not in old:
                        continue
                    rule_point_findings[point['name']] = final_pt
                    rows = list(scans_by_point[name])
                    if final_pt.get('counterevidence'):
                        rows.append(final_pt)
                    kind = _conflict_kind(old[name], final_pt, rows)
                    if kind is not None:
                        rule_has_escalation = True
                        scan_ev = [q for row in rows for q in row['evidence']]
                        counters = [q for row in rows for q in row.get('counterevidence', [])]
                        rule_conflicts.append((name, {
                            'rule': {**rule, 'recognitionPoints': [point]},
                            'conflict_kind': kind,
                            'old_point': old[name],
                            'final_point': final_pt,
                            'scan_evidence': scan_ev,
                            'counters': counters,
                        }))
                    elif old[name]['status'] == 'uncovered' and final_pt['status'] == 'uncovered':
                        both_uncovered_pts.append(point)

                if rule_conflicts:
                    with stream_lock:
                        pending_conflicts = [
                            (name, conflict) for name, conflict in rule_conflicts if name not in prelaunched_rechecks
                        ]
                        if len(pending_conflicts) == 1:
                            name, conflict = pending_conflicts[0]
                            point_key = f'final-conflict-stream:{stream_seed}:point:{_digest(name)}'

                            def _run_recheck(pk=point_key, cf=conflict):
                                return recheck_runtime.memo(pk, lambda: _recheck_point(
                                    recheck_runtime, pk, **cf, segments=segments, index=index,
                                    asr_glossary=asr_glossary,
                                ))

                            prelaunched_rechecks[name] = pool.submit(_run_recheck)
                        elif len(pending_conflicts) > 1:
                            pt_names = [name[1] for name, _ in pending_conflicts]
                            batch_key = f'final-conflict-stream:{stream_seed}:rule:{_digest([rule_id, pt_names])}'
                            cf_list = [cf for _, cf in pending_conflicts]

                            def _run_rule_batch(bk=batch_key, rl=rule, cfs=cf_list):
                                return recheck_runtime.memo(bk, lambda: _recheck_rule_batch(
                                    recheck_runtime, bk, rule=rl, point_conflicts=cfs,
                                    segments=segments, index=index, asr_glossary=asr_glossary,
                                ))

                            batch_fut = pool.submit(_run_rule_batch)
                            for name, _ in pending_conflicts:
                                prelaunched_rechecks[name] = _PointFutureAdapter(batch_fut, name[1])

                full_rule_present = len(rule['recognitionPoints']) == full_point_counts.get(rule_id)
                rule_already_covered = (
                    any(pt_f.get('status') == 'covered' for pt_f in rule_point_findings.values())
                    if rule['coverageMode'] == 'any'
                    else (full_rule_present and all(
                        rule_point_findings.get(pt['name'], {}).get('status') == 'covered'
                        for pt in rule['recognitionPoints']
                    ))
                )

                if both_uncovered_pts:
                    if skip_covered_rule_deep_verify and rule_already_covered:
                        log.debug(
                            'skip_non_thinking_deep_verify_covered_rule rule_id=%s skipped_points=%d',
                            rule_id, len(both_uncovered_pts),
                        )
                    else:
                        rule_has_escalation = True
                        uncovered_rules.append({**rule, 'recognitionPoints': both_uncovered_pts})

                if not rule_has_escalation and on_rule_confirmed is not None and full_rule_present and rule_already_covered:
                    confirmed_in_group.append((rule, rule_point_findings))

            if confirmed_in_group and on_rule_confirmed is not None:
                for rule, rule_point_findings in confirmed_in_group:
                    on_rule_confirmed(rule, rule_point_findings)

            if uncovered_rules:
                names = [(r['id'], pt['name']) for r in uncovered_rules for pt in r['recognitionPoints']]
                with stream_lock:
                    pending_names = [name for name in names if name not in prelaunched_uncovered]
                    if pending_names:
                        pending_set = set(pending_names)
                        pending_rules = [
                            {**r, 'recognitionPoints': [
                                pt for pt in r['recognitionPoints'] if (r['id'], pt['name']) in pending_set
                            ]}
                            for r in uncovered_rules
                        ]
                        pending_rules = [r for r in pending_rules if r['recognitionPoints']]
                        uncovered_key = f'final-uncovered:{stream_seed}:group:{_digest(pending_names)}'

                        def _run_uncovered(uk=uncovered_key, ur=pending_rules):
                            try:
                                return _deep_verify_uncovered(recheck_runtime, uk, ur, segments, index, asr_glossary)
                            except (ReviewError, WindowBudgetError, ExecutionError) as exc:
                                code = getattr(exc, 'code', None)
                                if code in ('MODEL_INVALID_OUTPUT', 'MODEL_OUTPUT_LIMIT', 'INVALID_EVIDENCE',
                                            'INPUT_BUDGET_EXCEEDED', 'MODEL_CONTEXT_LIMIT'):
                                    log.warning('final_deep_verify_degraded key=%s code=%s', uk[:24], code)
                                    return {}
                                raise

                        group_fut = pool.submit(_run_uncovered)
                        for name in pending_names:
                            prelaunched_uncovered[name] = _PointFutureAdapter(group_fut, name)

        evidence = {}
        try:
            coverage = review(
                runtime=runtime, rules=rules, segments=segments, phase=phase, through_seq=through_seq,
                reviewed_seq=reviewed_seq, previous=previous, main_baseline=main_baseline,
                phase_final=phase_final, phase_seal=True,
                group_max_points=group_max_points, overlap_segments=overlap_segments,
                asr_glossary=asr_glossary,
                scan_capability='sop_review',
                reread_capability='sop_final_review',
                on_group_complete=on_group_complete,
                final_candidates=evidence,
            )
            reconciled, summary = reconcile_final(
                runtime=runtime, rules=rules, segments=segments, prior=prior, final=coverage,
                candidates=evidence['scans'], findings=evidence['findings'],
                asr_glossary=asr_glossary,
                prelaunched_rechecks=prelaunched_rechecks,
                prelaunched_uncovered=prelaunched_uncovered,
            )
        finally:
            recheck_cancel.set()
            with stream_lock:
                for fut in prelaunched_rechecks.values():
                    fut.cancel()
                for fut in prelaunched_uncovered.values():
                    fut.cancel()
    runtime.memo('final_conflict_recheck_summary', lambda: summary)
    return reconciled


class _PointFutureAdapter:
    """Extracts a single key result from a shared group/rule Future."""

    def __init__(self, future, key):
        self._future = future
        self._key = key

    def result(self):
        mapping = self._future.result()
        return mapping.get(self._key) if isinstance(mapping, dict) else None

    def cancel(self):
        return self._future.cancel()


class Worker:
    def __init__(self, service, model, *, stop_event: Event | None = None, wakeup_bus: WakeupBus | None = None):
        self.queue = Queue(service)
        self.store = service.store
        self.settings = service.settings
        self.model = model
        self.slots = ModelSlots(self.store, self.settings)
        self.cooldowns = {}
        self.storage_failures = 0
        self.storage_retry_at = 0
        self.stop_event = stop_event or Event()
        self._cancels_lock = Lock()
        self._active_cancels: set[Event] = set()
        self._wakeup_bus = wakeup_bus or WakeupBus()
        self._owns_wakeup_bus = wakeup_bus is None
        self._poll = AdaptivePoll(
            initial=0.25,
            max_interval=NON_PG_IDLE_POLL_SECONDS,
            factor=1.5,
            active_interval=0.05,
            stop_event=self.stop_event,
        )
        # Persistent pools lazily created on first use and reused across tasks.
        self._pool_lock = Lock()
        self._recheck_pool: ThreadPoolExecutor | None = None
        self._pipe_pool: ThreadPoolExecutor | None = None
        self._closed = False

    def _get_pools(self) -> tuple[ThreadPoolExecutor, ThreadPoolExecutor]:
        if self._recheck_pool is not None and self._pipe_pool is not None:
            return self._recheck_pool, self._pipe_pool
        with self._pool_lock:
            pool_size = max(2, self.slots.per_meeting)
            if self._recheck_pool is None:
                self._recheck_pool = ThreadPoolExecutor(max_workers=pool_size, thread_name_prefix='sop-recheck')
            if self._pipe_pool is None:
                self._pipe_pool = ThreadPoolExecutor(max_workers=pool_size, thread_name_prefix='minutes-pipe')
            return self._recheck_pool, self._pipe_pool

    def request_stop(self) -> None:
        self.stop_event.set()
        self._poll.wake()
        with self._cancels_lock:
            for ev in list(self._active_cancels):
                ev.set()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.request_stop()
        with self._pool_lock:
            recheck_pool, self._recheck_pool = self._recheck_pool, None
            pipe_pool, self._pipe_pool = self._pipe_pool, None
        if recheck_pool is not None:
            recheck_pool.shutdown(wait=True, cancel_futures=False)
        if pipe_pool is not None:
            pipe_pool.shutdown(wait=True, cancel_futures=False)
        if self._owns_wakeup_bus:
            self._wakeup_bus.close()

    @contextmanager
    def heartbeat(self, claim, *, cancel_event=None):
        done = Event()
        base_period = min(1.5, self.settings.v07_lease_seconds / 3) if claim['kind'] == MAIN_LIVE else self.settings.v07_lease_seconds / 3

        def renew():
            wait_seconds = base_period
            consecutive_failures = 0
            while not done.wait(wait_seconds):
                try:
                    self.store.renew(claim, self.settings.v07_lease_seconds)
                except LeaseLost:
                    if cancel_event is not None:
                        cancel_event.set()
                    return
                except _DB_ERRORS:
                    consecutive_failures += 1
                    wait_seconds = min(base_period, max(0.2, 0.5 * (2 ** min(consecutive_failures - 1, 3))))
                    log.warning('lease_renew_failed task_id=%s retry_in=%.2f', claim['id'], wait_seconds)
                except Exception as exc:
                    log.error('lease_renew_error task_id=%s error=%s', claim['id'], stack(exc))
                    if cancel_event is not None:
                        cancel_event.set()
                    return
                else:
                    consecutive_failures = 0
                    wait_seconds = base_period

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
        recheck_pool, pipe_pool = self._get_pools()
        if claim['kind'] != MINUTES:
            return review_coverage(
                runtime=runtime, rules=rules, segments=sources, phase=phase, through_seq=claim['target'],
                reviewed_seq=plan['reviewed_seq'], previous=previous, main_baseline=main, supplement_baseline=supplement,
                phase_final=bool(claim['phase_final']), phase_seal=True,
                group_max_points=group_max_points, overlap_segments=overlap_segments,
                asr_glossary=self.settings.asr_glossary,
                settings=self.settings, recheck_pool=recheck_pool,
            )

        # Validate prior first (0 calls), then launch minutes_route at t=0 in parallel
        # with independent sop_final_review, and stream-launch speculative drafts as rules confirm.
        prior = supplement if supplement is not None else main
        if phase == 'final':
            validate_stage_prior(rules, sources, prior, supplement=supplement is not None)

        meeting_info = plan['meeting_info']
        supplement_used = bool(meeting_info.get('supplement_used'))
        retry_generation = len(plan.get('reruns', []))
        base_prefix = f'{_MINUTES_PREFIX}/aligned'
        prefix = f'{base_prefix}/rerun/{retry_generation}' if retry_generation else base_prefix
        effective_glossary = self.settings.asr_glossary
        draft_prompt = build_draft_prompt(effective_glossary) if effective_glossary else DRAFT_PROMPT
        draft_retry_prompt = build_draft_retry_prompt(effective_glossary) if effective_glossary else DRAFT_RETRY_PROMPT

        compact_by_id = {r['id']: _compact_rule(r) for r in rules}
        all_rule_names = {r['id']: r['name'] for r in rules}
        main_omitted = set(main.get('omitted_rule_ids', ())) if isinstance(main, dict) else set()
        prior_covered_ids = (
            {r['rule_id'] for r in prior.get('rules', ()) if r.get('status') == 'covered'}
            if isinstance(prior, dict) else set()
        )
        confirmed_order: list[str] = []
        confirmed_set: set[str] = set()
        prelaunched_drafts: dict = {}
        draft_lock = Lock()
        route_cancel = _ScopedCancelEvent(cancel_event)
        route_runtime = _derive_runtime(runtime, route_cancel)

        document_cached = (
            self.store.artifact(claim, sha256(f'{base_prefix}/document'.encode('utf-8')).hexdigest()) is not None
        )
        route_future = (
            pipe_pool.submit(
                pre_route_meeting,
                runtime=route_runtime, rules=rules, segments=sources, supplement_used=supplement_used,
                align_final_evidence=True, retry_generation=retry_generation,
                asr_glossary=effective_glossary,
            )
            if sources and not document_cached else None
        )

        def on_rule_confirmed(rule, point_findings):
            ident = rule['id']
            with draft_lock:
                if ident not in confirmed_set:
                    confirmed_set.add(ident)
                    confirmed_order.append(ident)
                confirmed_snapshot = list(confirmed_order)
            if route_future is None or not route_future.done():
                return
            try:
                routed_data = route_future.result()
            except Exception:
                return
            compact_rule = compact_by_id.get(ident)
            if (
                compact_rule is None
                or _is_macro_overview_rule(compact_rule)
                or compact_rule.get('sopStage') == _COMPLEX_QA_STAGE
            ):
                # Macro overview and complex Q&A stages need complete cross-rule context; skip speculative draft.
                return

            # Build exact required anchors & route entry for this confirmed rule.
            missing = []
            main_only = []
            raw_refs = []
            for pt in rule['recognitionPoints']:
                finding = point_findings.get(pt['name'])
                if not finding or finding['status'] != 'covered':
                    missing.append(pt['name'])
                    main_only.append(False)
                    continue
                pt_refs = finding['evidence']
                main_only.append(all(ref['phase'] == 'main' for ref in pt_refs))
                raw_refs.extend(pt_refs)
            aggregate = all if rule['coverageMode'] == 'all' else any
            covered_by = 'main' if aggregate(main_only) else 'supplement'
            supp_req = ident in main_omitted and covered_by == 'supplement'

            refs = []
            seen_refs = set()
            for ref in raw_refs:
                if ref['phase'] == 'main' or supp_req:
                    rk = (ref['phase'], ref['segment_id'], ref['seq'], ref['quote'])
                    if rk not in seen_refs:
                        seen_refs.add(rk)
                        refs.append(ref)

            final_review = {'status': 'covered', 'covered_by': covered_by, 'missing_points': missing}
            pure_supp = supp_req and not any(ref['phase'] == 'main' for ref in refs)
            main_seqs, supp_seqs, notes = set(), set(), []
            for res in routed_data['raw_results']:
                for entry in res['routes']:
                    if entry['rule_id'] != ident:
                        continue
                    if not pure_supp:
                        main_seqs.update(entry['main_seqs'])
                    if supp_req:
                        supp_seqs.update(entry['supplement_seqs'])
                    if entry['notes'] and entry['notes'] not in notes:
                        notes.append(entry['notes'])
            for ref in refs:
                if ref['phase'] == 'main':
                    main_seqs.add(ref['seq'])
                elif supp_req:
                    supp_seqs.add(ref['seq'])
            route_entry = {
                'main_seqs': sorted(main_seqs),
                'supplement_seqs': sorted(supp_seqs) if supp_req else [],
                'notes': '；'.join(notes)[:200],
            }
            if not route_entry['main_seqs'] and not route_entry['supplement_seqs'] and not refs:
                return
            vkey = verified_topic_key_for(base_prefix, compact_rule, route_entry, refs, final_review, supp_req)
            safe_id = sha256(ident.encode('utf-8')).hexdigest()[:12]
            draft_key = f'{prefix}/draft/{safe_id}'
            retry_key = f'{prefix}/draft-retry/{safe_id}'
            # Include prior-covered and newly confirmed rules while excluding double-uncovered rules.
            sibling_ids = (prior_covered_ids | set(confirmed_snapshot)) - {ident}
            siblings = [all_rule_names[r['id']] for r in rules if r['id'] in sibling_ids]
            spec_cancel = _ScopedCancelEvent(cancel_event)
            spec_runtime = _derive_runtime(runtime, spec_cancel)

            def _spec_draft():
                def execute_topic():
                    try:
                        return _draft_topic(
                            spec_runtime, draft_key, retry_key, compact_rule, route_entry, refs,
                            supplement_required=supp_req, final_review=final_review,
                            sources=routed_data['sources'], by_position=routed_data['by_position'],
                            sibling_covered_topics=siblings,
                            draft_prompt=draft_prompt, draft_retry_prompt=draft_retry_prompt,
                        )
                    except MinutesError as exc:
                        return {'error': {'code': exc.code, 'message': str(exc), 'retryable': exc.retryable}}

                return spec_runtime.memo(vkey, execute_topic, cache_if=lambda res: 'error' not in res)

            with draft_lock:
                if ident not in prelaunched_drafts:
                    prelaunched_drafts[ident] = (vkey, pipe_pool.submit(_spec_draft), spec_cancel)

        try:
            coverage = review_coverage(
                runtime=runtime, rules=rules, segments=sources, phase=phase, through_seq=claim['target'],
                reviewed_seq=plan['reviewed_seq'], previous=previous, main_baseline=main, supplement_baseline=supplement,
                phase_final=bool(claim['phase_final']), phase_seal=True,
                group_max_points=group_max_points, overlap_segments=overlap_segments,
                asr_glossary=effective_glossary,
                on_rule_confirmed=on_rule_confirmed if route_future is not None else None,
                settings=self.settings, recheck_pool=recheck_pool,
            )

            precomputed_routes = None
            if route_future is not None:
                try:
                    precomputed_routes = route_future.result()
                except MinutesError:
                    precomputed_routes = None

            with draft_lock:
                draft_snapshot = dict(prelaunched_drafts)

            minutes_sig = inspect.signature(generate).parameters
            minutes_extra = {}
            if 'asr_glossary' in minutes_sig:
                minutes_extra['asr_glossary'] = effective_glossary
            if 'precomputed_routes' in minutes_sig and precomputed_routes is not None:
                minutes_extra['precomputed_routes'] = precomputed_routes
            if 'prelaunched_drafts' in minutes_sig and draft_snapshot:
                minutes_extra['prelaunched_drafts'] = draft_snapshot

            minutes = generate(
                runtime=runtime, rules=rules, segments=sources, meeting_info=meeting_info,
                main_baseline=main, final_coverage=coverage,
                align_final_evidence=True,
                retry_generation=retry_generation,
                **minutes_extra,
            )
        finally:
            route_cancel.set()
            if route_future is not None:
                route_future.cancel()
            with draft_lock:
                for _, spec_fut, spec_cancel in prelaunched_drafts.values():
                    spec_cancel.set()
                    spec_fut.cancel()
        runtime.memo('coverage_reconciliation', lambda: {
            'main_task_id': plan['main_baseline'], 'main_changes': reconciliation(main, coverage),
            'supplement_task_id': plan['supplement_baseline'], 'supplement_changes': reconciliation(supplement, coverage),
        })
        return {'final_sop_coverage': coverage, 'minutes': minutes, 'main_omitted_rule_ids': main['omitted_rule_ids']}

    def _settle_with_retry(self, fn, *args, cancel_event: Event | None = None):
        for idx, delay in enumerate((*SETTLE_RETRY_DELAYS, None)):
            try:
                return fn(*args)
            except LeaseLost:
                raise
            except _DB_ERRORS as exc:
                if delay is None or (cancel_event is not None and cancel_event.is_set()):
                    raise
                log.warning('task_settle_retry attempt=%d delay=%.2f error=%s', idx + 1, delay, type(exc).__name__)
                sleep(delay)

    def execute(self, claim):
        task_id, kind = claim['id'], claim['kind']
        meeting_id = claim.get('meeting_id', '-')
        started = monotonic()
        log.info('task_start task_id=%s meeting_id=%r kind=%s through=%s recovery=%s',
                 task_id, meeting_id, kind, claim['target'], claim['recoveries'])
        cancel_event = Event()
        if self.stop_event.is_set():
            cancel_event.set()
        with self._cancels_lock:
            self._active_cancels.add(cancel_event)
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
                    log.warning('task_failure task_id=%s meeting_id=%r kind=%s code=%s retryable=%s duration_ms=%.1f detail=%r',
                                task_id, meeting_id, kind, exc.code, exc.retryable, (monotonic() - started) * 1000,
                                _safe_failure_detail(exc))
                    self._settle_with_retry(self.queue.fail, claim, exc.code, exc.retryable, cancel_event=cancel_event)
                except (*_DB_ERRORS, LeaseLost):
                    raise
                except Exception as exc:
                    log.error('task_failure task_id=%s meeting_id=%r kind=%s code=INTERNAL_ERROR duration_ms=%.1f error=%s',
                              task_id, meeting_id, kind, (monotonic() - started) * 1000, stack(exc))
                    self._settle_with_retry(self.queue.fail, claim, 'INTERNAL_ERROR', True, cancel_event=cancel_event)
                else:
                    self._settle_with_retry(self.queue.complete, claim, result, cancel_event=cancel_event)
                    log.info('task_done task_id=%s meeting_id=%r kind=%s duration_ms=%.1f',
                             task_id, meeting_id, kind, (monotonic() - started) * 1000)
        except LeaseLost:
            log.info('task_lease_lost task_id=%s meeting_id=%r kind=%s duration_ms=%.1f',
                     task_id, meeting_id, kind, (monotonic() - started) * 1000)
        except _DB_ERRORS as exc:
            log.warning('task_storage_error task_id=%s meeting_id=%r kind=%s error=%s duration_ms=%.1f',
                        task_id, meeting_id, kind, type(exc).__name__, (monotonic() - started) * 1000)
        except Exception as exc:
            log.error('task_settle_error task_id=%s meeting_id=%r kind=%s duration_ms=%.1f error=%s',
                      task_id, meeting_id, kind, (monotonic() - started) * 1000, stack(exc))
        finally:
            with self._cancels_lock:
                self._active_cancels.discard(cancel_event)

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
                except _DB_ERRORS:
                    raise
                except Exception as exc:
                    self.cooldowns[meeting_id] = monotonic() + CLAIM_COOLDOWN_SECONDS
                    log.error('task_claim_error meeting_id=%r error=%s', meeting_id, stack(exc))
                    continue
                if claim:
                    self.storage_failures = 0
                    yield claim
        except _DB_ERRORS as exc:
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

    def _reap(self, active: set) -> None:
        finished = {future for future in active if future.done()}
        for future in finished:
            try:
                future.result()
            except Exception as exc:
                log.error('worker_future_error error=%s', stack(exc))
        active -= finished

    def _dispatch(self, executor: ThreadPoolExecutor, active: set, count: int) -> bool:
        dispatched = False
        if len(active) < count and not self.stop_event.is_set():
            for claim in self.claims():
                fut = executor.submit(self.execute, claim)
                fut.add_done_callback(lambda _f: self._poll.wake())
                active.add(fut)
                dispatched = True
                if len(active) == count or self.stop_event.is_set():
                    break
        return dispatched

    def _wait(self, seconds: float, *, exact: bool = False, backoff: bool = False) -> None:
        if self.stop_event.is_set():
            return
        if sleep is not _REAL_SLEEP:
            sleep(seconds)
            return
        if backoff:
            self.stop_event.wait(max(0.0, float(seconds)))
            return
        self._poll.wait(seconds, stop_event=self.stop_event, exact=exact)

    def _invoke_wait(self, seconds: float, *, exact: bool = False, backoff: bool = False) -> None:
        if '_wait' in self.__dict__:
            self._wait(seconds)
            return
        self._wait(seconds, exact=exact, backoff=backoff)

    def run(self):
        count = self.settings.worker_concurrency
        with ThreadPoolExecutor(max_workers=count, thread_name_prefix='sop') as executor:
            active = set()
            if not self.store.postgres:
                with self._wakeup_bus.listen(TOPIC_SOP_TASK, on_wakeup=lambda _p: self._poll.wake()) as listener:
                    idle_cap = UDP_IDLE_POLL_SECONDS if listener.active else NON_PG_IDLE_POLL_SECONDS
                    self._poll.max_interval = idle_cap
                    while not self.stop_event.is_set():
                        self._reap(active)
                        dispatched = self._dispatch(executor, active, count)
                        if dispatched:
                            self._poll.mark_busy()
                            continue
                        if any(f.done() for f in active):
                            continue
                        remaining_backoff = self.storage_retry_at - monotonic()
                        if remaining_backoff > 0:
                            if active:
                                self._invoke_wait(max(0.05, remaining_backoff), exact=True)
                            else:
                                self._invoke_wait(max(0.05, remaining_backoff), backoff=True)
                            continue
                        if active and len(active) >= count:
                            # All slots busy: rely on future done_callback instead of 5 QPS DB polling.
                            self._invoke_wait(idle_cap, exact=True)
                            continue
                        if listener.active:
                            try:
                                wait_for = self.queue.next_wakeup_delay(idle_cap)
                            except _DB_ERRORS:
                                wait_for = NON_PG_IDLE_POLL_SECONDS
                            self._invoke_wait(wait_for, exact=True)
                        else:
                            # Without UDP wakeup, AdaptivePoll already caps idle sleep at 1.5s; skip extra DB query.
                            self._invoke_wait(self._poll.interval, exact=False)
                return

            import psycopg
            while not self.stop_event.is_set():
                try:
                    with psycopg.connect(self.store.postgres_dsn, autocommit=True, connect_timeout=5) as db:
                        db.execute('LISTEN sop_v07_task')
                        while not self.stop_event.is_set():
                            self._reap(active)
                            dispatched = self._dispatch(executor, active, count)
                            if dispatched:
                                continue
                            if any(f.done() for f in active):
                                continue
                            if active and len(active) >= count:
                                wait_for = PG_LISTEN_FALLBACK_SECONDS
                            else:
                                try:
                                    wait_for = self.queue.next_wakeup_delay(PG_LISTEN_FALLBACK_SECONDS)
                                except _DB_ERRORS:
                                    wait_for = 1.0
                            deadline = monotonic() + wait_for
                            slice_cap = 0.2 if active else 1.0
                            while not self.stop_event.is_set():
                                remaining = deadline - monotonic()
                                if remaining <= 0:
                                    break
                                notified = False
                                for _ in db.notifies(timeout=min(slice_cap, remaining), stop_after=1):
                                    notified = True
                                    break
                                if notified or any(f.done() for f in active):
                                    break
                except _DB_ERRORS as exc:
                    log.warning('worker_listen_error error=%s', type(exc).__name__)
                    if not self.stop_event.is_set():
                        self._invoke_wait(1.0, backoff=True)


def init_db(store):
    store.setup()


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument('--init-db', action='store_true')
    commands.add_argument('--probe-model', action='store_true')
    args = parser.parse_args()
    configure_logging('worker')
    settings = Settings()
    log.info('worker_boot protocol=%s backend=%s concurrency=%d init_db=%s probe_only=%s',
             settings.sop_protocol, settings.model_backend, settings.worker_concurrency,
             args.init_db, args.probe_model)
    try:
        if args.init_db:
            store = Store(settings.database_url, role='worker')
            try:
                init_db(store)
            finally:
                store.close()
            return
        model = create_structured_model(settings)
        try:
            log.info('structured_model method=%s', model.probe(settings.model_timeout_seconds))
            if not args.probe_model:
                store = Store(settings.database_url, role='worker')
                worker = None
                try:
                    store.ready()
                    worker = Worker(SopService(store, settings), model)

                    def _handle_signal(signum, _frame):
                        log.info('worker_shutdown_signal signal=%s', signum)
                        worker.request_stop()

                    for sig in (signal.SIGINT, signal.SIGTERM):
                        try:
                            signal.signal(sig, _handle_signal)
                        except (ValueError, OSError):
                            pass

                    worker.run()
                finally:
                    if worker is not None:
                        worker.close()
                    store.close()
        finally:
            model.close()
    except ExecutionError as exc:
        log.error('worker_start_failed code=%s', exc.code)
        raise SystemExit(1) from None
    except _DB_ERRORS:
        log.error('worker_storage_unavailable')
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
