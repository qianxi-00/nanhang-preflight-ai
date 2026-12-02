"""Replay only independent V0.8 coverage on sealed inputs. Never run the minutes writer.

A local JSON manifest contains ``samples`` with id, rules, ordered phase-tagged segments,
main_baseline and optional supplement_baseline (the sealed wire results).
The CLI sends these inputs only when --approved-model is explicitly selected.
"""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
from contextlib import nullcontext
from functools import partial
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from sqlalchemy import insert, select

from evals.sop_review.v08_eval import add_model_approval_arguments, approved_model_client, digest, read_json
from preflight_ai.app import v07_worker
from preflight_ai.modules.sop_review.v07_review import ReviewError
from preflight_ai.modules.sop_review.v07_windows import WindowBudgetError
from preflight_ai.modules.sop_review.v07_service import MINUTES, SopService, initial_state, new_task
from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_model import ExecutionError, create_structured_model, model_binding
from preflight_ai.platform.sop_v07_runtime import ModelSlots, TaskRuntime
from preflight_ai.platform.sop_v07_store import Store, artifacts, meetings


def address(ref):
    return {key: ref[key] for key in ('phase', 'segment_id', 'seq')}


def quote_fingerprint(ref):
    return dict(address(ref), quote_sha256=sha256(ref['quote'].encode('utf-8')).hexdigest())


def point_states(coverage, originals, *, owned=None):
    """Wire-only results have a rule quote pool. Only private findings bind a quote to a point."""
    states = {}
    for rule in coverage['rules']:
        refs = defaultdict(list)
        for ref in rule['evidence']:
            key = ref['phase'], ref['segment_id'], ref['seq']
            if not ref['quote'] or ref['quote'] not in originals[key]:
                raise ValueError('Coverage quote missing from locked original')
            refs[ref['segment_id']].append(quote_fingerprint(ref))
        for point in rule['point_results']:
            key = rule['rule_id'], point['point_name']
            ids = point['evidence_segment_ids']
            pool = [ref for sid in ids for ref in refs[sid]]
            quotes = None
            if owned is not None and key in owned:
                quotes = [quote_fingerprint(ref) for ref in owned[key]]
                if {q['segment_id'] for q in quotes} != set(ids) or any(q not in pool for q in quotes):
                    raise ValueError('Point-owned quote disagrees with published rule evidence')
            states[key] = {'status': point['status'], 'evidence': [address(refs[sid][0]) for sid in ids],
                           'rule_quote_candidates': pool, 'owned_quotes': quotes}
    return states


def run_final(sample, settings, model, *, directory):
    started = monotonic()
    rules = sample['rules']
    parts = sample['segments']
    main = sample['main_baseline']
    supplement = sample.get('supplement_baseline')
    originals = {(p['phase'], p['segment_id'], p['seq']): p['text'] for p in parts}
    upstream = point_states(supplement if supplement is not None else main, originals)
    counts = Counter(p['phase'] for p in parts)
    through = counts['supplement'] or counts['main']
    # A disposable DB exercises the same lease, memo, slots and token reservations as a worker task.
    with TemporaryDirectory(dir=directory) as tmp:
        store = Store(f'sqlite:///{(Path(tmp) / "final.sqlite").as_posix()}')
        store.setup()
        try:
            state = initial_state()
            state.update(protocol='0.8.0', operations={MINUTES: {'params': {}}})
            for phase in ('main', 'supplement'):
                state[phase]['sealed'] = counts[phase]
            with store.transaction() as conn:
                conn.execute(insert(meetings).values(id='replay', snapshot_id=digest(rules), rules=rules, state=state))
                new_task(conn, 'replay', state, store.now(conn), MINUTES, 'final', through, final=True)
            worker = v07_worker.Worker(SopService(store, settings, protocol='0.8.0'), model)
            claim = worker.queue.claim('replay')
            operations = []

            def counted_model(key, prompt, payload, schema, **limits):
                operations.append(payload.get('operation', 'unknown'))
                return model(key, prompt, payload, schema, **limits)

            runtime = TaskRuntime(store, claim, ModelSlots(store, settings), counted_model)
            kwargs = dict(runtime=runtime, rules=rules, segments=parts, phase='final', through_seq=through,
                          main_baseline=main, phase_final=True, phase_seal=True)
            # Keep failed tasks in the run: another sample may still fit the same limits.
            try:
                with worker.heartbeat(claim):
                    if hasattr(v07_worker, 'review_coverage'):
                        result = v07_worker.review_coverage(**kwargs, supplement_baseline=supplement)
                    else:
                        result = v07_worker.review(**kwargs)
            except (ReviewError, ExecutionError, WindowBudgetError) as exc:
                result, error_code = None, exc.code
            with store.engine.connect() as conn:
                task = store.task(conn, claim['id'])
                decisions, conflict_sources, findings, adjudicated = {}, {}, {}, {}
                for artifact in conn.scalars(select(artifacts.c.body).where(artifacts.c.task_id == claim['id'])):
                    if not isinstance(artifact, dict):
                        continue
                    # The reducer validates the window_count + points group artifact before publishing.
                    if 'window_count' in artifact and 'points' in artifact:
                        findings.update({(row['rule_id'], row['point_name']): row['evidence'] for row in artifact['points']})
                    if 'old_checks' in artifact:
                        key = artifact['rule_id'], artifact['point_name']
                        adjudicated[key] = artifact['evidence']
                        conflict_sources[key] = artifact['conflict_source']
                        decisions[key] = [dict(examined=quote_fingerprint(item['examined']), disposition=item['disposition'],
                                               reason_sha256=digest(item['reason']),
                                               counterevidence=[quote_fingerprint(ref) for ref in item['counterevidence']])
                                          for item in artifact['old_checks']]
            record = dict(sample=sample['id'], input_sha256=digest([rules, parts, main, supplement]),
                          limits_sha256=digest(claim['plan']['limits']), model_calls=task['calls'],
                          reserved_tokens=task['tokens'], estimated_input=task['tokens'] - task['calls'] * runtime.limits['output'],
                          duration_ms=round((monotonic() - started) * 1000), operations=dict(Counter(operations)))
            if result is None:
                return dict(record, status='failed', error_code=error_code, covered_rules=None, points=[])
            final = point_states(result, originals, owned=findings | adjudicated)
            if final.keys() != upstream.keys():
                raise ValueError('Final/upstream point identities differ')
            return dict(record, status='succeeded', covered_rules=result['covered_rule_count'],
                        points=[dict(rule_id=k[0], point_name=k[1], upstream=upstream[k], final=final[k],
                                     old_checks=decisions.get(k, []), conflict_source=conflict_sources.get(k)) for k in final])
        finally:
            store.engine.dispose()


def main():
    from evals.sop_review.v08_eval_synthetic import fixtures, oracle

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path)
    parser.add_argument('--approved-model', action='store_true')
    add_model_approval_arguments(parser, default_base='https://api.deepseek.com/v1')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--scratch', type=Path, default=Path('.runtime'))
    parser.add_argument('--repeats', type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 1 or bool(args.manifest) != args.approved_model:
        parser.error('Use authored controls or explicitly select --manifest with --approved-model')
    if args.output.exists():
        parser.error('Output already exists')
    args.scratch.mkdir(exist_ok=True, parents=True)
    settings = Settings() if args.approved_model else Settings(_env_file=None, model_name='synthetic-oracle-v1')
    transport = nullcontext()
    if args.approved_model:
        if settings.model_backend == 'openai' and (settings.model_name != 'deepseek-flash'
                or not settings.model_api_key.get_secret_value()
                or (args.approved_model_base or '').rstrip('/') != 'https://api.deepseek.com/v1'):
            parser.error('Approved model configuration unavailable')
        samples = read_json(args.manifest)['samples']
        try:
            transport = approved_model_client(settings, args.approved_model_base, args.model_ca,
                                              approved_workflow_id=args.approved_workflow_id,
                                              approved_profile_id=args.approved_profile_id)
        except (ValueError, OSError):
            parser.error('Approved model destination/binding or CA settings unavailable')
    else:
        samples = []
        for case in fixtures()['samples']:
            parts = [dict(p, phase=phase) for phase, batches in case['batches'].items() for b in batches for p in b['segments']]
            sample = dict(id=case['id'], rules=case['rules'], segments=parts, main_baseline=case['fixed']['main.final'])
            if 'supplement' in case['batches']:
                sample['supplement_baseline'] = case['fixed']['supplement.final']
            samples.append(sample)
    with transport as client:
        model = oracle
        if args.approved_model:
            model = (create_structured_model(settings, http_client=client)
                     if settings.model_backend == 'dify_workflow' else create_structured_model(
                         settings, http_client_factory=partial(approved_model_client, settings,
                             args.approved_model_base, args.model_ca, asynchronous=True)))
        rows = [dict(run_final(sample, settings, model, directory=args.scratch), repeat=i + 1)
                for i in range(args.repeats) for sample in samples]
    with args.output.open('x', encoding='utf-8') as out:
        json.dump(dict(provenance='approved_model' if args.approved_model else 'authored_oracle',
                       model_binding=model_binding(settings) if args.approved_model else None, records=rows),
                  out, ensure_ascii=False, indent=2)


if __name__ == '__main__':
    main()
