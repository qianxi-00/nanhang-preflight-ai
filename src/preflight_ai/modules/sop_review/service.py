import hashlib
import json
from time import time
from uuid import uuid4

from preflight_ai.platform.store import Conflict, Missing


def snapshot_id(rules):
    return hashlib.sha256(json.dumps(rules, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def queue(body, kind, phase, end):
    task_id = f"{body['id']}.{uuid4().hex}"
    body['tasks'][task_id] = dict(id=task_id, kind=kind, phase=phase, end=end, status='queued', attempts=[], retries=0, ready=0)
    return task_id


def schedule(body, settings, now):
    state = body['state']
    main = body['through']['main']
    if state == 'main' and main and not body['prechecked'] and now >= body['opened'] + settings.precheck_seconds:
        body['prechecked'] = True
        queue(body, 'precheck', 'main', main)
        return True
    if state == 'supplement' and body['through']['supplement'] > body['consumed']:
        if any(task['status'] != 'done' for task in body['tasks'].values()):
            return False
        if now - body['last_input'] >= settings.supplement_pause_seconds or now - body['pending_since'] >= settings.supplement_window_seconds:
            queue(body, 'supplement_update', 'supplement', body['through']['supplement'])
            return True
    return False


class ReviewService:
    def __init__(self, store, settings):
        self.store = store
        self.settings = settings

    def create(self, snapshot):
        ident = uuid4().hex
        rules = [rule.model_dump() for rule in snapshot.rules]
        body = dict(id=ident, meeting=snapshot.meeting_id, rules=rules, snapshot=snapshot_id(rules), state='main',
                    opened=time(), prechecked=False, segments={'main': {}, 'supplement': {}}, through={'main': 0, 'supplement': 0},
                    bounds={'main': None, 'supplement': None}, consumed=0, last_input=0, pending_since=0,
                    events={}, tasks={}, pre=None, versions=[])
        ident = self.store.create(ident, snapshot.meeting_id, body)
        return dict(session_id=ident, snapshot_id=body['snapshot'], rule_count=len(rules))

    def segments(self, ident, batch):
        with self.store.edit(ident) as (body, changed):
            now = time()
            if schedule(body, self.settings, now):
                changed.append(True)
            ids = {seg['segment_id']: (phase, key) for phase, items in body['segments'].items() for key, seg in items.items()}
            for item in batch.segments:
                phase, key = item.phase, str(item.seq)
                data = item.model_dump()
                records = body['segments'][phase]
                if records.get(key) == data:
                    continue
                if key in records or item.segment_id in ids:
                    raise Conflict('segment id or sequence has conflicting content')
                if body['state'] not in (phase, phase + '_ending') or (body['bounds'][phase] is not None and item.seq > body['bounds'][phase]):
                    raise Conflict('phase or sequence is closed')
                if phase == 'supplement':
                    if body['through'][phase] == body['consumed']:
                        body['pending_since'] = now
                    body['last_input'] = now
                records[key] = data
                ids[item.segment_id] = (phase, key)
                while str(body['through'][phase] + 1) in records:
                    body['through'][phase] += 1
                changed.append(True)
            return dict(through=body['through'], next_expected={phase: seq + 1 for phase, seq in body['through'].items()})

    def event(self, ident, event):
        with self.store.edit(ident) as (body, changed):
            data = event.model_dump()
            if old := body['events'].get(event.event_id):
                if old['input'] != data:
                    raise Conflict('event id conflict')
                return old['reply']
            kind, state = event.kind, body['state']
            task_id = None
            if kind.endswith(('_end', '_tail')):
                phase, operation = kind.split('_')
                if state != (phase if operation == 'end' else phase + '_ending'):
                    raise Conflict('unexpected end or tail')
                boundary = event.final_seq
                if boundary is not None and boundary < max((int(key) for key in body['segments'][phase]), default=0):
                    raise Conflict('boundary precedes received segments')
                if operation == 'end':
                    task_id = queue(body, 'main_result' if phase == 'main' else 'supplement_end', phase, boundary)
                else:
                    if body['bounds'][phase] is not None:
                        raise Conflict('tail already fixed')
                    task_id = next(task['id'] for task in body['tasks'].values() if task['kind'] == ('main_result' if phase == 'main' else 'supplement_end'))
                    body['tasks'][task_id]['end'] = boundary
                body['bounds'][phase] = boundary
                body['state'] = phase + '_ending'
            elif kind == 'supplement_start':
                if state != 'main_ready' or not any(not row['covered'] for row in body['versions'][-1]['rules']):
                    raise Conflict('supplement requires published main omissions')
                body['state'] = 'supplement'
            elif kind == 'close':
                if state not in ('main_ready', 'supplement_ready'):
                    raise Conflict('close requires completed stage')
                body['state'] = 'closing'
                task_id = queue(body, 'final_audit', 'supplement', body['through']['supplement'])
            reply = dict(state=body['state'], task_id=task_id)
            body['events'][event.event_id] = dict(input=data, reply=reply)
            changed.append(True)
            return reply

    def results(self, ident, after):
        body = self.store.read(ident)
        return dict(state=body['state'], snapshot_id=body['snapshot'], meeting_id=body['meeting'], through=body['through'],
                    tasks=[dict(task_id=task['id'], kind=task['kind'], status=task['status']) for task in body['tasks'].values() if task['status'] != 'done'],
                    versions=[version for version in body['versions'] if version['version'] > after])

    def task(self, task_id, retry=False):
        ident = task_id.split('.')[0]
        with self.store.edit(ident) as (body, changed):
            task = body['tasks'].get(task_id)
            if not task:
                raise Missing(task_id)
            if retry:
                if task['status'] != 'failed':
                    raise Conflict('only failed tasks can retry')
                task.update(status='queued', ready=0, retries=0)
                changed.append(True)
            return {key: task[key] for key in ('id', 'kind', 'phase', 'end', 'status', 'attempts')}
