import logging
from time import monotonic
from uuid import uuid4

from sqlalchemy import and_, func, insert, or_, select, text, update
from sqlalchemy.exc import SQLAlchemyError

from preflight_ai.modules.sop_review.v07_service import ACTIVE, MAIN_FINAL, MINUTES, MAIN_LIVE, active_tasks
from preflight_ai.platform.sop_v07_model import model_binding
from preflight_ai.platform.sop_v07_store import attempts, outbox, tasks


log = logging.getLogger('sop.v08.queue')


class Queue:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.settings = service.settings

    def candidates(self, limit=32):
        head = select(tasks.c.meeting_id, func.min(tasks.c.position).label('position')).where(
            tasks.c.status.in_(ACTIVE),
        ).group_by(tasks.c.meeting_id).subquery()
        with self.store.engine.connect() as conn:
            now = self.store.now(conn)
            return conn.scalars(select(tasks.c.meeting_id).join(head, and_(
                tasks.c.meeting_id == head.c.meeting_id, tasks.c.position == head.c.position,
            )).where(or_(
                and_(tasks.c.status == 'queued', tasks.c.ready_at <= now),
                and_(tasks.c.status == 'running', tasks.c.lease_until <= now),
            )).order_by(tasks.c.ready_at, tasks.c.created_at, tasks.c.id).limit(limit)).all()

    def model_matches(self, plan):
        return (plan['model'] == self.settings.model_name
                and plan.get('model_binding', {'backend': 'openai'}) == model_binding(self.settings))

    def _plan(self, meeting, task):
        state = meeting['state']
        phase = task['phase']
        settings = self.settings
        if task['kind'] == MINUTES:
            deadline = settings.v07_minutes_deadline_seconds
            meeting_info = state['operations'][MINUTES]['params']
        else:
            if phase == 'main' and task['phase_final']:
                deadline = settings.v08_main_final_deadline_seconds
            elif task['phase_final']:
                deadline = settings.v07_final_deadline_seconds
            else:
                deadline = settings.v07_review_deadline_seconds
            meeting_info = None
        phase_seal = state.get('protocol') == '0.8.0'
        main_scope = task['target'] if phase == 'main' else state['main']['sealed']
        return {
            'protocol': state.get('protocol', '0.7.0'),
            'snapshot_id': meeting['snapshot_id'], 'previous': state[phase]['latest'] if phase != 'final' else None,
            'reviewed_seq': state[phase]['reviewed'] if phase != 'final' else 0,
            'main_baseline': state['main_baseline'] if phase != 'main' else None,
            'supplement_baseline': state['supplement']['latest'] if phase == 'final' else None,
            'main': 0 if phase_seal and phase == 'supplement' else main_scope,
            'supplement': (task['target'] if phase == 'supplement' else state['supplement']['sealed'] or 0)
            if phase != 'main' else 0,
            'deadline_seconds': deadline, 'meeting_info': meeting_info,
            'model': settings.model_name, 'model_binding': model_binding(settings), 'output_version': 'v07-demo-1',
            'limits': {
                'context': settings.v07_model_context_tokens, 'output': settings.v07_model_output_tokens,
                'calls': settings.v07_model_max_calls, 'tokens': None,
                'retries': settings.v07_model_retries, 'timeout': settings.model_timeout_seconds,
            },
        }

    def claim(self, meeting_id):
        notify_task = False
        with self.store.transaction() as conn:
            meeting = self.store.meeting(
                conn, meeting_id, for_update=self.store.server_db, skip_locked=self.store.server_db,
            )
            if not meeting:
                return None
            ordered = active_tasks(conn, meeting_id)
            if not ordered:
                return None
            task = ordered[0]
            clock_monotonic = monotonic()
            now = self.store.now(conn)
            recoveries = task['recoveries']
            error_code = None
            if task['status'] == 'running':
                if task['lease_until'] > now:
                    return None
                self._end_attempt(conn, task, now, 'LEASE_EXPIRED')
                expired = now >= task['started_at'] + task['plan']['deadline_seconds']
                if expired or recoveries >= self.settings.v07_max_recoveries:
                    error_code = 'TASK_DEADLINE' if expired else 'TASK_LEASE_EXHAUSTED'
                else:
                    recoveries += 1
            elif task['ready_at'] > now:
                return None
            if error_code is None:
                lease = uuid4().hex
                plan = task['plan'] or self._plan(meeting, task)
                started = task['started_at'] if task['started_at'] is not None else now
                values = {
                    'lease': lease, 'lease_until': min(now + self.settings.v07_lease_seconds,
                                                      started + plan['deadline_seconds']), 'status': 'running',
                    'started_at': started, 'recoveries': recoveries, 'plan': plan,
                }
                conn.execute(insert(attempts).values(lease=lease, task_id=task['id'], started_at=now))
                self.store.save_task(conn, task['id'], **values)
                return {**task, **values, 'claimed_at': now, 'clock_monotonic': clock_monotonic}
            if self._rerun(conn, task, now, error_code, True):
                return None
            published, notify_task = self._finish(conn, meeting, task, now, error_code=error_code, retryable=True)
        self._notify_published(published)
        if notify_task:
            self.store.notify('sop_v07_task')
        return None

    def _rerun(self, conn, task, now, code, retryable):
        """Give a sealed V0.8 main, supplement, or minutes task fresh rerun(s) before its failure becomes a published event."""
        plan = task['plan'] or {}
        done = plan.get('reruns', [])
        is_main = task['phase'] == 'main'
        max_reruns = (
            self.settings.v08_main_final_reruns if is_main else self.settings.v08_final_reruns
        )
        delay = (
            self.settings.v08_main_final_rerun_delay_seconds
            if is_main
            else self.settings.v08_final_rerun_delay_seconds
        )
        if (not retryable or not task['phase_final'] or plan.get('protocol') != '0.8.0'
                or code == 'TASK_LEASE_EXHAUSTED' or len(done) >= max_reruns):
            return False
        self._end_attempt(conn, task, now, code)
        record = {'error_code': code, 'started_at': task['started_at'], 'ended_at': now,
                  'calls': task['calls'], 'tokens': task['tokens']}
        # Refresh model & binding so MODEL_CONFIGURATION_CHANGED reruns converge instead of looping.
        refreshed_plan = {
            **plan,
            'model': self.settings.model_name,
            'model_binding': model_binding(self.settings),
            'reruns': [*done, record],
        }
        # Keeping the task ID reuses verified artifacts and checkpoints; a new start resets deadline and budget.
        self.store.save_task(conn, task['id'], status='queued',
                             ready_at=now + delay,
                             lease=None, lease_until=None, started_at=None, recoveries=0, calls=0, tokens=0,
                             plan=refreshed_plan)
        log.warning('task_rerun_scheduled task_id=%s kind=%s code=%s', task['id'], task['kind'], code)
        return True

    @staticmethod
    def _end_attempt(conn, task, now, outcome):
        conn.execute(update(attempts).where(attempts.c.lease == task['lease'], attempts.c.ended_at.is_(None)).values(
            ended_at=now, outcome=outcome,
        ))

    def _finish(self, conn, meeting, task, now, *, result=None, error_code=None, retryable=False):
        state = meeting['state']
        phase = task['phase']
        task_id = task['id']
        if error_code is None:
            plan = task['plan']
            consistent = plan['snapshot_id'] == meeting['snapshot_id']
            if task['kind'] == MINUTES:
                consistent = (consistent and state['operations'][MINUTES]['task_id'] == task_id
                              and state['main_baseline'] == plan['main_baseline'])
            else:
                cursor = state[phase]
                consistent = (consistent and cursor['latest'] == plan['previous'] and cursor['reviewed'] <= task['target']
                              and (not task['phase_final'] or cursor['sealed'] == task['target']))
            if not consistent:
                log.error('task_state_inconsistent task_id=%s kind=%s', task_id, task['kind'])
                error_code, retryable, result = 'INTERNAL_ERROR', False, None
            elif task['kind'] == MINUTES:
                state['effective'] = task_id
            else:
                cursor['reviewed'] = task['target']
                cursor['latest'] = task_id
                if task['kind'] == MAIN_FINAL:
                    state['main_baseline'] = task_id
                    state['main_has_omissions'] = bool(result.get('omitted_rule_ids')) if isinstance(result, dict) else False
                    state['effective'] = task_id
                elif phase == 'supplement' and task['phase_final']:
                    state['effective'] = task_id
        status = 'failed' if error_code else 'succeeded'
        self.store.save_task(conn, task_id, status=status, ended_at=now, lease=None, lease_until=None,
                             result=result, error_code=error_code, retryable=int(retryable))
        published = state.get('protocol') == '0.8.0' and task['kind'] != MAIN_LIVE
        queued_successor = False
        if published:
            queued_successor = self._publish(conn, state, task, now)
        self._end_attempt(conn, task, now, error_code or status)
        if phase != 'final':
            if self.service.schedule_live(conn, meeting['id'], state, phase, now):
                queued_successor = True
        self.store.save_state(conn, meeting['id'], state)
        return published, queued_successor

    def _publish(self, conn, state, task, now):
        task = self.store.task(conn, task['id'])
        body = self.service.serialize_task(task)
        phase = task['phase']
        event_type = 'minutes.final' if phase == 'final' else f"{phase}.{'final' if task['phase_final'] else 'live'}"
        created_successor = False
        if task['status'] == 'succeeded':
            if task['phase_final'] and (phase == 'supplement' or
                                        (phase == 'main' and not body['result']['omitted_rule_ids'])):
                successor = self.service.create_minutes(conn, task['meeting_id'], state, now, automatic=True)
                body['next_minutes_task_id'] = successor['id']
                created_successor = True
        seq = state.get('event_seq', 0) + 1
        state['event_seq'] = seq
        event_id = 'evt-' + uuid4().hex
        envelope = dict(schema_version='1', event_id=event_id, event_seq=seq, event_type=event_type, task=body)
        conn.execute(insert(outbox).values(id=event_id, task_id=task['id'], meeting_id=task['meeting_id'],
                                           event_seq=seq, body=envelope, status='pending', ready_at=now))
        return created_successor

    def _notify_published(self, published):
        # Called only after settlement commits; the sender scans the outbox if this wakeup fails.
        if not published or not self.store.postgres:
            return
        try:
            with self.store.engine.begin() as conn:
                conn.execute(text("SELECT pg_notify('sop_v08_result', '')"))
        except SQLAlchemyError as exc:
            log.warning('outbox_notify_failed error=%s', type(exc).__name__)

    def next_wakeup_delay(self, max_wait: float = 30.0) -> float:
        """Return seconds until the earliest queued/expired task becomes eligible (bounded by max_wait)."""
        with self.store.engine.connect() as conn:
            now = self.store.now(conn)
            next_ready = conn.scalar(select(func.min(tasks.c.ready_at)).where(tasks.c.status == 'queued'))
            next_lease = conn.scalar(select(func.min(tasks.c.lease_until)).where(tasks.c.status == 'running'))
        targets = [float(t) for t in (next_ready, next_lease) if t is not None]
        if not targets:
            return max_wait
        return max(0.05, min(max_wait, min(targets) - now))

    def complete(self, claim, result):
        with self.store.fenced_meeting(claim, allow_deadline=True) as (conn, meeting, task, now):
            if now >= task['started_at'] + task['plan']['deadline_seconds']:
                if self._rerun(conn, task, now, 'TASK_DEADLINE', True):
                    return
                published, notify_task = self._finish(conn, meeting, task, now, error_code='TASK_DEADLINE', retryable=True)
            elif not self.model_matches(task['plan']):
                published, notify_task = self._finish(conn, meeting, task, now, error_code='MODEL_CONFIGURATION_CHANGED', retryable=True)
            else:
                published, notify_task = self._finish(conn, meeting, task, now, result=result)
        self._notify_published(published)
        if notify_task:
            self.store.notify('sop_v07_task')

    def fail(self, claim, code, retryable):
        with self.store.fenced_meeting(claim) as (conn, meeting, task, now):
            if self._rerun(conn, task, now, code, retryable):
                return
            published, notify_task = self._finish(conn, meeting, task, now, error_code=code, retryable=retryable)
        self._notify_published(published)
        if notify_task:
            self.store.notify('sop_v07_task')
