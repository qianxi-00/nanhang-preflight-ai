from hashlib import sha256
from json import dumps
from uuid import uuid4

from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError

from preflight_ai.modules.sop_review.v07_review import _Findings, _scan_request
from preflight_ai.platform.sop_v07_model import fit_input
from preflight_ai.platform.sop_v07_store import attempts, batches, meetings, outbox, segments, tasks, utc_time


MAIN_LIVE = 'main_live_review'
MAIN_FINAL = 'main_final_review'
SUPPLEMENT = 'supplement_review'
MINUTES = 'minutes_generate'
ACTIVE = ('queued', 'running')
MESSAGES = {
    'MEETING_NOT_FOUND': '未找到会议。',
    'TASK_NOT_FOUND': '未找到任务。',
    'SNAPSHOT_CONFLICT': '同一会议已冻结不同的规则快照。',
    'BATCH_ID_CONFLICT': '该批次 ID 已用于其他内容，请检查原回执。',
    'SEGMENT_GAP': '分句序号存在缺口，请从 next_expected_seq 继续发送。',
    'SEGMENT_OVERLAP': '分句 ID 或序号已存在，请检查原回执。',
    'EMPTY_MAIN_TRANSCRIPT': '主会没有可用分句。',
    'EMPTY_SUPPLEMENT_TRANSCRIPT': '补录没有可用分句。',
    'PHASE_FINALIZED': '该阶段已封口。',
    'MAIN_RESULT_NOT_READY': '主会末检结果尚未就绪。',
    'SUPPLEMENT_NOT_ALLOWED': '该场会议没有可补录的主会遗漏。',
    'OPERATION_INPUT_CONFLICT': '此操作已用不同参数受理。',
    'INVALID_REQUEST': '请求字段缺失或不符合接口约定。',
    'INVALID_RULE': '规则字段缺失、不合法或重复。',
    'PAYLOAD_TOO_LARGE': '请求体或分句数量超过上限。',
    'UNAUTHORIZED': '服务凭证缺失或无效。',
    'SERVICE_UNAVAILABLE': '服务暂不可用，请稍后重试。',
}


class Problem(Exception):
    def __init__(self, status, code, meeting_id=None, next_seq=None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.meeting_id = meeting_id
        self.next_seq = next_seq


def digest(value):
    data = dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)
    return sha256(data.encode()).hexdigest()


def initial_state():
    phases = {phase: {'received': 0, 'reviewed': 0, 'sealed': None, 'latest': None}
              for phase in ('main', 'supplement')}
    return {**phases, 'position': 0, 'main_baseline': None, 'operations': {}, 'effective': None}


def active_tasks(conn, meeting_id):
    rows = conn.execute(select(tasks).where(
        tasks.c.meeting_id == meeting_id, tasks.c.status.in_(ACTIVE),
    ).order_by(tasks.c.position)).mappings().all()
    return [{**row, 'id': row['task_code']} for row in rows]


def new_task(conn, meeting_id, state, now, kind, phase, target, *, final=False, ready_at=None):
    state['position'] += 1
    task_code = 'task-' + uuid4().hex
    row_values = {
        'task_code': task_code, 'meeting_id': meeting_id, 'position': state['position'],
        'kind': kind, 'phase': phase, 'phase_final': int(final), 'target': target, 'status': 'queued',
        'created_at': now, 'ready_at': now if ready_at is None else ready_at,
    }
    conn.execute(insert(tasks).values(**row_values))
    return {**row_values, 'id': task_code}


def common_status(task):
    return {'meeting_id': task['meeting_id'], 'task_id': task['id'], 'kind': task['kind'], 'status': task['status']}


class SopService:
    """Unified V0.8 SOP meeting ingestion, scheduling, and task-status service."""

    def __init__(self, store, settings, *, protocol=None):
        self.store = store
        self.settings = settings
        self.phase_seal = True

    def _meeting(self, conn, meeting_id):
        row = self.store.meeting(conn, meeting_id)
        if row is None:
            raise Problem(404, 'MEETING_NOT_FOUND', meeting_id)
        return row

    def _validate_rule_context_bounds(self, meeting_id: str, rules: list[dict]) -> None:
        context_limit = int(self.settings.v07_model_context_tokens)
        asr_glossary = getattr(self.settings, 'asr_glossary', None)
        probe_segments = [{
            'phase': 'main', 'segment_id': 'probe-1', 'seq': 1, 'text': '核对确认。', 'speaker_id': None,
        }]
        for rule in rules:
            longest_point = max(
                rule['recognitionPoints'],
                key=lambda pt: len(pt['description'].encode('utf-8')) + len(pt['name'].encode('utf-8')),
            )
            single_rule = {**rule, 'recognitionPoints': [longest_point]}
            prompt, payload = _scan_request('main', [single_rule], probe_segments, asr_glossary=asr_glossary)
            if fit_input(prompt, payload, _Findings) > context_limit:
                raise Problem(422, 'INVALID_RULE', meeting_id)

    def start(self, request):
        meeting_id = request.meeting_id
        rules = [rule.model_dump(mode='json') for rule in request.rules]
        self._validate_rule_context_bounds(meeting_id, rules)
        state = initial_state()
        state.update(protocol='0.8.0', meeting_info=request.meeting_info.model_dump(exclude_unset=True))
        snapshot = 'snap-' + uuid4().hex
        try:
            with self.store.transaction() as conn:
                conn.execute(insert(meetings).values(meeting_code=meeting_id, snapshot_id=snapshot, rules=rules, state=state))
            status = 201
        except IntegrityError:
            with self.store.engine.connect() as conn:
                previous = conn.execute(select(meetings).where(meetings.c.meeting_code == meeting_id)).mappings().one_or_none()
            if previous is None:
                raise
            if previous['rules'] != rules or previous['state'].get('meeting_info') != state.get('meeting_info'):
                raise Problem(409, 'SNAPSHOT_CONFLICT', meeting_id) from None
            snapshot, status = previous['snapshot_id'], 200
        return status, {'meeting_id': meeting_id, 'snapshot_id': snapshot, 'state': 'main_ready', 'ready': True,
                        'accepted_rule_count': len(rules)}

    def schedule_live(self, conn, meeting_id, state, phase, now, *, received_new=False):
        cursor = state[phase]
        if cursor['sealed'] is not None:
            return None
        active = [task for task in active_tasks(conn, meeting_id) if task['phase'] == phase]
        running = next((task for task in active if task['status'] == 'running'), None)
        pending = next((task for task in active if task['status'] == 'queued' and not task['phase_final']), None)
        start = (running['target'] if running else cursor['reviewed']) + 1
        target = cursor['received']
        if target < start or (pending is None and not received_new):
            return None
        if phase == 'main':
            count, wait = self.settings.main_review_min_segments, self.settings.main_review_max_wait_seconds
            kind = MAIN_LIVE
        else:
            count, wait = self.settings.supplement_review_min_segments, self.settings.supplement_review_max_wait_seconds
            kind = SUPPLEMENT
        first = conn.scalar(select(segments.c.received_at).where(
            segments.c.meeting_id == meeting_id, segments.c.phase == phase, segments.c.seq == start,
        ))
        ready = now if target - start + 1 >= count else first + wait
        if pending:
            self.store.save_task(conn, pending['id'], target=target, ready_at=ready)
            return pending['id']
        return new_task(conn, meeting_id, state, now, kind, phase, target, ready_at=ready)['id']

    def _can_recover_main_final(self, conn, meeting_id: str, state: dict) -> bool:
        if state['main']['sealed'] is None or state['main_baseline'] is not None or MINUTES in state['operations']:
            return False
        if any(task['phase'] == 'main' for task in active_tasks(conn, meeting_id)):
            return False
        latest = conn.execute(
            select(tasks).where(
                tasks.c.meeting_id == meeting_id,
                tasks.c.kind == MAIN_FINAL,
            ).order_by(tasks.c.position.desc()).limit(1)
        ).mappings().one_or_none()
        return latest is not None and latest['status'] == 'failed' and bool(latest['retryable'])

    def ingest(self, request):
        meeting_id, phase = request.meeting_id, request.phase
        payload = request.model_dump(mode='json', exclude_unset=True)
        signature = digest(payload)
        scheduled_notify = False
        absorbed_notify = False
        with self.store.transaction() as conn:
            meeting = self._meeting(conn, meeting_id)
            state = meeting['state']
            old = conn.execute(select(batches).where(
                batches.c.meeting_id == meeting_id, batches.c.phase == phase, batches.c.batch_id == request.batch_id,
            )).mappings().one_or_none()
            if old:
                if old['digest'] != signature:
                    raise Problem(409, 'BATCH_ID_CONFLICT', meeting_id)
                if phase == 'main' and request.is_final and self._can_recover_main_final(conn, meeting_id, state):
                    now = self.store.now(conn)
                    through = state['main']['sealed']
                    fresh = new_task(conn, meeting_id, state, now, MAIN_FINAL, 'main', through, final=True)
                    receipt = {
                        **old['receipt'],
                        'ack': 'accepted',
                        'accepted_at': utc_time(now),
                        'review_task_id': fresh['id'],
                        'review_state': 'queued',
                    }
                    conn.execute(update(batches).where(
                        batches.c.meeting_id == meeting_id,
                        batches.c.phase == phase,
                        batches.c.batch_id == request.batch_id,
                    ).values(receipt=receipt))
                    self.store.save_state(conn, meeting_id, state)
                    scheduled_notify = True
                else:
                    return {**old['receipt'], 'ack': 'duplicate'}
            else:
                cursor = state[phase]
                if cursor['sealed'] is not None or MINUTES in state['operations']:
                    if (
                        phase == 'main'
                        and request.is_final
                        and not payload['segments']
                        and self._can_recover_main_final(conn, meeting_id, state)
                    ):
                        now = self.store.now(conn)
                        through = state['main']['sealed']
                        fresh = new_task(conn, meeting_id, state, now, MAIN_FINAL, 'main', through, final=True)
                        receipt = {
                            'meeting_id': meeting_id, 'phase': phase, 'batch_id': request.batch_id,
                            'ack': 'accepted', 'received_count': 0, 'through_seq': through,
                            'next_expected_seq': through + 1, 'accepted_at': utc_time(now),
                            'review_task_id': fresh['id'], 'review_state': 'queued', 'is_final': True,
                        }
                        conn.execute(insert(batches).values(
                            meeting_id=meeting_id, phase=phase, batch_id=request.batch_id,
                            digest=signature, receipt=receipt,
                        ))
                        self.store.save_state(conn, meeting_id, state)
                        scheduled_notify = True
                    else:
                        raise Problem(409, 'PHASE_FINALIZED', meeting_id)
                else:
                    if phase == 'supplement':
                        if not state['main_baseline']:
                            raise Problem(409, 'MAIN_RESULT_NOT_READY', meeting_id)
                        has_omissions = state.get('main_has_omissions')
                        if has_omissions is None:
                            baseline = self.store.task(conn, state['main_baseline'])['result']
                            has_omissions = bool(baseline['omitted_rule_ids'])
                        if not has_omissions:
                            raise Problem(409, 'SUPPLEMENT_NOT_ALLOWED', meeting_id)
                    bodies = payload['segments']
                    expected = cursor['received'] + 1
                    for seq, body in enumerate(bodies, expected):
                        if body['seq'] != seq:
                            reason = 'SEGMENT_OVERLAP' if body['seq'] < seq else 'SEGMENT_GAP'
                            raise Problem(409, reason, meeting_id, expected)
                    ids = {body['segment_id'] for body in bodies}
                    repeated = ids and conn.scalar(select(segments.c.segment_id).where(
                        segments.c.meeting_id == meeting_id, segments.c.segment_id.in_(ids),
                    ).limit(1))
                    if len(ids) != len(bodies) or repeated:
                        raise Problem(409, 'SEGMENT_OVERLAP', meeting_id, expected)
                    through = cursor['received'] + len(bodies)
                    if not through:
                        code = 'EMPTY_MAIN_TRANSCRIPT' if phase == 'main' else 'EMPTY_SUPPLEMENT_TRANSCRIPT'
                        raise Problem(422, code, meeting_id)
                    now = self.store.now(conn)
                    if bodies:
                        conn.execute(insert(segments), [{
                            'meeting_id': meeting_id, 'phase': phase, 'seq': body['seq'], 'segment_id': body['segment_id'],
                            'received_at': now, 'body': {**body, 'phase': phase},
                        } for body in bodies])
                    cursor['received'] = through
                    task_id = None
                    if request.is_final:
                        cursor['sealed'] = through
                        for task in active_tasks(conn, meeting_id):
                            if task['phase'] == phase:
                                conn.execute(update(attempts).where(
                                    attempts.c.task_id == task['id'], attempts.c.ended_at.is_(None),
                                ).values(ended_at=now, outcome='ABSORBED'))
                                if task['kind'] == MAIN_LIVE:
                                    self.store.save_task(conn, task['id'], status='absorbed', ended_at=now, lease=None, lease_until=None)
                                else:
                                    self.store.save_task(
                                        conn, task['id'], status='failed', ended_at=now, lease=None, lease_until=None,
                                        error_code='SUPERSEDED_BY_FINAL', retryable=0,
                                    )
                                    superseded_task = {
                                        **task, 'status': 'failed', 'ended_at': now,
                                        'error_code': 'SUPERSEDED_BY_FINAL', 'retryable': 0,
                                    }
                                    body = self.serialize_task(superseded_task)
                                    event_type = f"{phase}.{'final' if task['phase_final'] else 'live'}"
                                    seq = state.get('event_seq', 0) + 1
                                    state['event_seq'] = seq
                                    event_id = 'evt-' + uuid4().hex
                                    envelope = dict(
                                        schema_version='1', event_id=event_id, event_seq=seq,
                                        event_type=event_type, task=body,
                                    )
                                    conn.execute(insert(outbox).values(
                                        event_code=event_id, task_id=task['id'], meeting_id=meeting_id,
                                        event_seq=seq, body=envelope, status='pending', ready_at=now,
                                    ))
                                    absorbed_notify = True
                        kind = MAIN_FINAL if phase == 'main' else SUPPLEMENT
                        task_id = new_task(conn, meeting_id, state, now, kind, phase, through, final=True)['id']
                        scheduled_notify = True
                    else:
                        scheduled = self.schedule_live(conn, meeting_id, state, phase, now, received_new=True)
                        scheduled_notify = scheduled is not None
                        if phase == 'supplement':
                            task_id = scheduled
                    receipt = {
                        'meeting_id': meeting_id, 'phase': phase, 'batch_id': request.batch_id, 'ack': 'accepted',
                        'received_count': len(bodies), 'through_seq': through, 'next_expected_seq': through + 1,
                        'accepted_at': utc_time(now), 'review_task_id': task_id,
                        'review_state': 'queued' if task_id else 'not_scheduled',
                        'is_final': request.is_final,
                    }
                    conn.execute(insert(batches).values(meeting_id=meeting_id, phase=phase, batch_id=request.batch_id,
                                                        digest=signature, receipt=receipt))
                    self.store.save_state(conn, meeting_id, state)
        if absorbed_notify:
            self.store.notify('sop_v08_result')
        if scheduled_notify:
            self.store.notify('sop_v07_task')
        return receipt

    def create_minutes(self, conn, meeting_id, state, now, *, automatic):
        supplement = state['supplement']['sealed'] or 0
        task = new_task(conn, meeting_id, state, now, MINUTES, 'final', supplement or state['main']['sealed'], final=True)
        state['operations'][MINUTES] = {
            'task_id': task['id'], 'params': {**state['meeting_info'], 'supplement_used': bool(supplement)},
            'automatic': automatic,
        }
        return task

    def skip_supplement(self, meeting_id, *, retry: bool = False):
        created = False
        with self.store.transaction() as conn:
            state = self._meeting(conn, meeting_id)['state']
            prior = state['operations'].get(MINUTES)
            if prior and not prior['automatic']:
                task = self.store.task(conn, prior['task_id'])
                if retry and task['status'] == 'failed' and task['retryable']:
                    new = self.create_minutes(conn, meeting_id, state, self.store.now(conn), automatic=False)
                    self.store.save_state(conn, meeting_id, state)
                    created = True
                    reply = 202, common_status(new)
                else:
                    reply = (202 if task['status'] in ACTIVE else 200), self.public_task(conn, task)
            elif not state['main_baseline']:
                raise Problem(409, 'MAIN_RESULT_NOT_READY', meeting_id)
            elif prior:
                if retry:
                    task = self.store.task(conn, prior['task_id'])
                    if task['status'] == 'failed' and task['retryable']:
                        new = self.create_minutes(conn, meeting_id, state, self.store.now(conn), automatic=prior['automatic'])
                        self.store.save_state(conn, meeting_id, state)
                        created = True
                        reply = 202, common_status(new)
                    else:
                        raise Problem(409, 'OPERATION_INPUT_CONFLICT', meeting_id)
                else:
                    raise Problem(409, 'OPERATION_INPUT_CONFLICT', meeting_id)
            elif state['supplement']['received']:
                raise Problem(409, 'OPERATION_INPUT_CONFLICT', meeting_id)
            else:
                task = self.create_minutes(conn, meeting_id, state, self.store.now(conn), automatic=False)
                self.store.save_state(conn, meeting_id, state)
                created = True
                reply = 202, common_status(task)
        if created:
            self.store.notify('sop_v07_task')
        return reply

    def retry_minutes(self, meeting_id):
        """Retry a failed retryable V0.8 minutes task (whether automatically or manually created)."""
        created = False
        with self.store.transaction() as conn:
            state = self._meeting(conn, meeting_id)['state']
            prior = state['operations'].get(MINUTES)
            if not prior:
                if not state['main_baseline']:
                    raise Problem(409, 'MAIN_RESULT_NOT_READY', meeting_id)
                raise Problem(409, 'OPERATION_INPUT_CONFLICT', meeting_id)
            task = self.store.task(conn, prior['task_id'])
            if task['status'] in ACTIVE:
                return 202, self.public_task(conn, task)
            if task['status'] == 'succeeded':
                return 200, self.public_task(conn, task)
            if not task['retryable']:
                return 200, self.public_task(conn, task)
            new = self.create_minutes(conn, meeting_id, state, self.store.now(conn), automatic=prior['automatic'])
            self.store.save_state(conn, meeting_id, state)
            created = True
            reply = 202, common_status(new)
        if created:
            self.store.notify('sop_v07_task')
        return reply

    def status(self, task_id):
        with self.store.engine.connect() as conn:
            # Avoid reading 200KB tasks.result when V0.8 returns outbox.body.
            row = conn.execute(select(
                tasks.c.task_code.label('id'), tasks.c.meeting_id, tasks.c.kind, tasks.c.status,
                tasks.c.started_at, tasks.c.ended_at, tasks.c.error_code, tasks.c.retryable,
            ).where(tasks.c.task_code == task_id)).mappings().one_or_none()
            if not row or row['kind'] == MAIN_LIVE:
                raise Problem(404, 'TASK_NOT_FOUND')
            if row['status'] not in ACTIVE:
                event = conn.scalar(select(outbox.c.body).where(outbox.c.task_id == row['id']))
                if event is not None:
                    return event['task']
                if row['status'] == 'succeeded':
                    result = conn.scalar(select(tasks.c.result).where(tasks.c.task_code == row['id']))
                    return self.serialize_task({**row, 'result': result})
            return self.serialize_task(row)

    def public_task(self, conn, task):
        if task['status'] not in ACTIVE:
            event = conn.scalar(select(outbox.c.body).where(outbox.c.task_id == task['id']))
            if event is not None:
                return event['task']
        return self.serialize_task(task)

    @staticmethod
    def serialize_task(task):
        body = common_status(task)
        if task['status'] not in ACTIVE:
            started, ended = task.get('started_at'), task.get('ended_at')
            duration_ms = max(0, int((ended - started) * 1000)) if started is not None and ended is not None else 0
            body['processing_duration_ms'] = duration_ms
            if task['status'] == 'succeeded':
                body['result'] = task['result']
            else:
                body.update(error_code=task['error_code'], retryable=bool(task['retryable']))
        return body
