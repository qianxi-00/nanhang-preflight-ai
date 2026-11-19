from time import time
from uuid import uuid4

from preflight_ai.modules.sop_review.judge import evaluate
from preflight_ai.modules.sop_review.service import schedule
from preflight_ai.platform.model import ModelFailure


def _history_refs(rows):
    return {(ref['phase'], ref['seq']) for row in rows for point in row['points'] for ref in point['evidence']}


def run_round(model, body, task):
    kind = task['kind']
    rules = body['rules']
    bounds = dict(main=task['end'] if task['phase'] == 'main' else body['through']['main'],
                  supplement=task['end'] if task['phase'] == 'supplement' else 0)
    full = [body['segments'][phase][str(seq)] for phase, end in bounds.items() for seq in range(1, end + 1)]
    previous = body['versions'][-1]['rules'] if body['versions'] else []
    if kind == 'final_audit':
        rows = evaluate(model, rules, full, [], kind)
        independent = list(rows)
        prior = {row['rule_id']: row for row in previous}
        disputed = {row['rule_id'] for row in rows if (row['covered'], row['origin'], row['missing']) != (prior[row['rule_id']]['covered'], prior[row['rule_id']]['origin'], prior[row['rule_id']]['missing'])}
        if disputed:
            history = [dict(kind=version['kind'], rules=[row for row in version['rules'] if row['rule_id'] in disputed]) for version in body['versions']]
            history.append(dict(kind='independent', rules=[row for row in independent if row['rule_id'] in disputed]))
            reconciled = evaluate(model, [rule for rule in rules if rule['id'] in disputed], full, history, 'reconcile')
            by_id = {row['rule_id']: row for row in reconciled}
            rows = [by_id.get(row['rule_id'], row) for row in rows]
        for row in rows:
            old = prior[row['rule_id']]
            row['stage_history'] = [dict(version=version['version'], kind=version['kind'], covered=item['covered'], missing=item['missing'])
                                    for version in body['versions'] for item in version['rules'] if item['rule_id'] == row['rule_id']]
            if row['rule_id'] in disputed:
                row['reconciliation'] = dict(previous_covered=old['covered'], previous_missing=old['missing'],
                                             independent_covered=next(item['covered'] for item in independent if item['rule_id'] == row['rule_id']),
                                             reason='；'.join(point['reason'] for point in row['points']))
    elif kind == 'precheck' or kind == 'main_result' and not body['pre']:
        rows = evaluate(model, rules, full, [], kind)
    elif kind == 'main_result':
        pre = body['pre']
        refs = _history_refs(pre['rules'])
        segments = [seg for seg in full if seg['seq'] >= pre['end'] or ('main', seg['seq']) in refs]
        rows = evaluate(model, rules, segments, pre['rules'], kind, full_context=full)
    else:
        pending = {row['rule_id'] for row in previous if not row['covered']}
        related = [row for row in previous if row['rule_id'] in pending]
        refs = _history_refs(related)
        segments = [seg for seg in full if (seg['phase'], seg['seq']) in refs or seg['phase'] == 'supplement']
        updates = evaluate(model, [rule for rule in rules if rule['id'] in pending], segments, related, kind) if bounds['supplement'] > body['consumed'] else []
        by_id = {row['rule_id']: row for row in updates}
        rows = [by_id.get(row['rule_id'], row) for row in previous]
    previous_by_id = {row['rule_id']: row for row in previous}
    return dict(kind=kind, formal=kind == 'final_audit', through=bounds, rules=rows,
                changed_rule_ids=[row['rule_id'] for row in rows if row != previous_by_id.get(row['rule_id'])],
                omissions=[row['rule_id'] for row in rows if not row['covered']])


class Runner:
    def __init__(self, service, model):
        self.service, self.model = service, model

    def claim(self, ident):
        store, settings = self.service.store, self.service.settings
        now = time()
        with store.edit(ident) as (body, changed):
            if schedule(body, settings, now):
                changed.append(True)
            task = next((task for task in body['tasks'].values() if task['status'] != 'done'), None)
            if not task or task['status'] == 'failed' or task['ready'] > now or task['end'] is None or body['through'][task['phase']] < task['end']:
                return None
            lease = uuid4().hex
            task.update(status='running', lease=lease, ready=now + settings.model_timeout_seconds * 8 + 60)
            task['attempts'].append(dict(start=now))
            changed.append(True)
        return body, task, lease, now

    def step(self, ident):
        claim = self.claim(ident)
        return self.perform(claim) if claim else False

    def perform(self, claim):
        body, task, lease, now = claim
        error = None
        try:
            result = run_round(self.model, body, task)
        except ModelFailure as exc:
            error = str(exc)
        with self.service.store.edit(body['id']) as (latest, changed):
            current = latest['tasks'][task['id']]
            if current.get('lease') != lease:
                return False
            ended = time()
            current['attempts'][-1].update(end=ended, error=error)
            if error:
                current['retries'] += 1
                current.update(status='failed' if current['retries'] >= 3 or error in ('model_not_configured', 'model_http_400', 'model_http_413') else 'queued', ready=ended + 2 ** current['retries'])
            else:
                kind = task['kind']
                current.update(status='done')
                if kind == 'precheck':
                    latest['pre'] = dict(end=task['end'], rules=result['rules'])
                else:
                    result.update(version=len(latest['versions']) + 1, task_id=task['id'], elapsed_ms=round((ended - now) * 1000))
                    latest['versions'].append(result)
                    if kind in ('supplement_update', 'supplement_end'):
                        latest['consumed'] = task['end']
                        latest['pending_since'] = now
                    if kind in ('main_result', 'supplement_end', 'final_audit'):
                        latest['state'] = {'main_result': 'main_ready', 'supplement_end': 'supplement_ready', 'final_audit': 'closed'}[kind]
            changed.append(True)
        return True
