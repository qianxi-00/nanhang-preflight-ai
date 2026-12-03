"""Run paired local V0.8 algorithm evaluations with the real API and worker."""
import argparse
from functools import partial
from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import ssl
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from evals.sop_review.v08_eval_score import compare_pairs, score, summarize_by_stage
from preflight_ai.app import v07_worker
from preflight_ai.app.v07_api import PREFIX, create_app
from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_model import create_structured_model, model_binding
from preflight_ai.platform.sop_v07_store import outbox, tasks


STAGES = ('main.final', 'supplement.final', 'minutes.final')


def add_model_approval_arguments(parser, *, default_base=None):
    parser.add_argument('--approved-model-base', default=os.environ.get('SOP_EVAL_APPROVED_MODEL_BASE', default_base))
    parser.add_argument('--approved-workflow-id', default=os.environ.get('SOP_EVAL_APPROVED_DIFY_WORKFLOW_ID'))
    parser.add_argument('--approved-workflow-ids', default=os.environ.get('SOP_EVAL_APPROVED_DIFY_WORKFLOW_IDS'))
    parser.add_argument('--approved-profile-id', default=os.environ.get('SOP_EVAL_APPROVED_DIFY_PROFILE_ID'))
    parser.add_argument('--approved-profile-ids', default=os.environ.get('SOP_EVAL_APPROVED_DIFY_PROFILE_IDS'))
    parser.add_argument('--model-ca', default=os.environ.get('SOP_EVAL_MODEL_CA'))


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def approved_model_client(settings, approved, ca_file=None, *, approved_workflow_id=None,
                          approved_workflow_ids=None, approved_profile_id=None, approved_profile_ids=None,
                          http_transport=None, asynchronous=False):
    frozen = model_binding(settings)
    if settings.model_backend == 'dify_workflow':
        base_value = frozen['base']
        allowed_workflows = {item for item in (approved_workflow_ids or ()) if item}
        if approved_workflow_id:
            allowed_workflows.add(approved_workflow_id)
        allowed_profiles = {item for item in (approved_profile_ids or ()) if item}
        if approved_profile_id:
            allowed_profiles.add(approved_profile_id)
        configured = settings.configured_workflow_routes()
        if not configured and settings.dify_workflow_id:
            configured = {'default': settings.dify_workflow_id}
        valid_routes = bool(base_value and base_value == (approved or '').rstrip('/') and configured
                            and not settings.v07_model_unix_socket)
        if valid_routes:
            for cap, wf_id in configured.items():
                try:
                    is_uuid = str(UUID(wf_id)) == wf_id
                except ValueError:
                    is_uuid = False
                route = settings.capability_route('default' if cap == 'default' else cap)
                profile = route.profile_id if cap != 'default' else settings.dify_profile_id
                if (not is_uuid or wf_id not in allowed_workflows
                        or not profile or profile.startswith('__') or profile not in allowed_profiles):
                    valid_routes = False
                    break
        if not valid_routes:
            raise ValueError('Manifest replay requires the exact approved Dify base, workflow and profile')
        endpoints = {('GET', httpx.URL(base_value + suffix)) for suffix in ('/info', '/parameters')}
        for wf_id in allowed_workflows:
            endpoints.add(('POST', httpx.URL(base_value + f'/workflows/{wf_id}/run')))
        if ca_file is None:
            ca_file = settings.dify_ca_file or None
    else:
        base_value = settings.model_base_url.rstrip('/')
        base = urlsplit(base_value)
        if (base_value != (approved or '').rstrip('/') or base.scheme != 'https' or not base.hostname
                or base.username is not None or base.password is not None or '?' in base_value or '#' in base_value
                or settings.v07_model_unix_socket):
            raise ValueError('Manifest replay requires the exact approved HTTPS model base URL')
        endpoints = {('POST', httpx.URL(base_value + '/chat/completions'))}

    def check_destination(request):
        valid = (model_binding(settings) == frozen and (request.method, request.url) in endpoints)
        if valid and frozen['backend'] == 'dify_workflow' and request.method == 'POST':
            try:
                body = json.loads(request.content)
                valid = (isinstance(body, dict) and set(body) == {'inputs', 'response_mode', 'user'}
                         and isinstance(body['inputs'], dict)
                         and set(body['inputs']) == {'system_prompt', 'user_content', 'output_tokens'}
                         and isinstance(body['inputs']['system_prompt'], str)
                         and isinstance(body['inputs']['user_content'], str)
                         and type(body['inputs']['output_tokens']) is int and body['inputs']['output_tokens'] > 0
                         and body['response_mode'] == settings.dify_transport_mode
                         and body['user'] == settings.dify_user)
            except (ValueError, TypeError):
                valid = False
        if not valid:
            raise httpx.RequestError('Model request is outside the approved endpoint', request=request)

    if asynchronous:
        async def async_check_destination(request):
            check_destination(request)
        return httpx.AsyncClient(verify=ssl.create_default_context(cafile=ca_file), trust_env=False,
                                 follow_redirects=False, event_hooks={'request': [async_check_destination]},
                                 transport=http_transport)
    return httpx.Client(verify=ssl.create_default_context(cafile=ca_file), trust_env=False, follow_redirects=False,
                        event_hooks={'request': [check_destination]}, transport=http_transport)


def run_case(sample, settings, model, directory, *, mode='flow', repeat=1):
    ident = sample['id']
    route = sample['route']
    if route not in ('all', 'skip', 'supplement') or mode not in ('flow', 'fixed'):
        raise ValueError('Invalid evaluation route or mode')
    fixed = sample.get('fixed', {}) if mode == 'fixed' else {}
    if mode == 'fixed' and not {'main.final', 'minutes.final'} <= fixed.keys():
        raise ValueError('Fixed mode requires frozen main and independent final coverage')
    gold = sample['gold']
    expected = [stage for stage in STAGES if stage != 'supplement.final' or route == 'supplement']
    if set(gold) != set(expected):
        raise ValueError('Gold stages must match the declared route')
    session_token = uuid4().hex
    settings = settings.model_copy(update={
        'database_url': f'sqlite:///{(directory / "eval.sqlite").as_posix()}', 'service_token': session_token,
        'qa_enabled': False,
    })
    # Avoid depending on the environment for the test ingress credential.
    settings = Settings.model_validate(settings.model_dump())
    app = create_app(settings, protocol='0.8.0')
    worker = v07_worker.Worker(app.state.service, model)
    store = worker.store
    meeting = str(uuid4())
    segments = []
    # Old baselines expose only review. Freeze the complete pre-minutes decision in either version.
    review_name = 'review_coverage' if hasattr(v07_worker, 'review_coverage') else 'review'
    review = getattr(v07_worker, review_name)

    def freeze_review(**kwargs):
        phase = kwargs['phase']
        if phase == 'main' and kwargs['phase_final'] and 'main.final' in fixed:
            return fixed['main.final']
        if phase == 'final' and 'minutes.final' in fixed:
            return fixed['minutes.final']
        return review(**kwargs)

    def drain():
        while worker.run_one():
            pass

    def request(response):
        body = response.json()
        if not response.is_success:
            raise RuntimeError(f"Local evaluation API error {response.status_code}: {body.get('code', 'UNKNOWN')}")
        return body

    def feed(client, phase):
        batches = sample['batches'][phase]
        for idx, batch in enumerate(batches):
            parts = batch['segments']
            segments.extend(dict(part, phase=phase) for part in parts)
            request(client.post(PREFIX + '/transcripts', json={
                'meeting_id': meeting, 'phase': phase, 'batch_id': f'{phase}-{idx}',
                'is_final': batch['is_final'], 'segments': parts,
            }))
            if not batch['is_final'] and batch.get('run_live', True):
                drain()
        drain()

    def event_rows():
        with store.engine.connect() as conn:
            query = (select(outbox.c.event_seq, outbox.c.body, tasks.c.calls, tasks.c.tokens)
                     .join(tasks, tasks.c.id == outbox.c.task_id).where(outbox.c.meeting_id == meeting)
                     .order_by(outbox.c.event_seq))
            return conn.execute(query).mappings().all()

    try:
        with TestClient(app, headers={'Authorization': f'Bearer {session_token}'}) as client:
            request(client.post(PREFIX + '/meetings/start', json={
                'meeting_id': meeting, 'rules': sample['rules'], 'meeting_info': sample['meeting_info'],
            }))
            with patch.object(v07_worker, review_name, freeze_review) if fixed else nullcontext():
                feed(client, 'main')
                main_events = event_rows()
                if not main_events:
                    raise RuntimeError('Missing main final event')
                main = main_events[0]['body']['task']
                if main['status'] == 'succeeded' and 'next_minutes_task_id' not in main:
                    if route == 'supplement':
                        feed(client, 'supplement')
                    elif route == 'skip':
                        request(client.post(f'{PREFIX}/meetings/{meeting}/minutes/generate',
                                            json={'supplement_used': False}))
                        drain()
            events = event_rows()
            for seq, event in enumerate(events, 1):
                task = event['body']['task']
                if event['event_seq'] != seq or request(client.get(f"{PREFIX}/tasks/{task['task_id']}")) != task:
                    raise RuntimeError('Callback snapshot differs from GET or is out of order')
    finally:
        store.engine.dispose()

    by_stage = {row['body']['event_type']: row for row in events}
    input_fingerprint = digest(sample)
    config = {key: value for key, value in settings.model_dump().items()
              if key.startswith(('v07_', 'main_review_', 'supplement_review_', 'model_')) and key != 'model_api_key'}
    config['model_binding'] = model_binding(settings)
    config_fingerprint = digest(config)
    actual_route = ('supplement' if 'supplement.final' in by_stage else 'all'
                    if 'next_minutes_task_id' in main else 'skip' if 'minutes.final' in by_stage else 'failed')
    records = []
    for stage in expected:
        row = by_stage.get(stage)
        task = row['body']['task'] if row else {}
        record = dict(sample=ident, mode=mode, stage=stage, repeat=repeat,
                      input_sha256=input_fingerprint, config_sha256=config_fingerprint,
                      model_binding=model_binding(settings),
                      expected_route=route, actual_route=actual_route, status=task.get('status', 'missing'),
                      frozen_inputs=bool(fixed and stage != 'main.final'))
        scored = not (fixed and stage == 'main.final')
        if row is not None and scored:
            record.update(model_calls=row['calls'], reserved_tokens=row['tokens'],
                          duration_ms=task['processing_duration_ms'])
        if task.get('status') == 'failed':
            record['error_code'] = task['error_code']
        elif task.get('status') == 'succeeded' and scored:
            result = task['result']
            stage_sources = [item for item in segments if stage != 'main.final' or item['phase'] == 'main']
            record['score'] = score(gold[stage], result.get('final_sop_coverage', result), stage_sources,
                                    minutes=result.get('minutes'))
        records.append(record)
    return records


def run_manifest(manifest, settings, model, *, mode, repeats, directory):
    if manifest['version'] != 1 or repeats < 1:
        raise ValueError('Evaluation requires a version 1 manifest and at least one repetition')
    ids = [sample['id'] for sample in manifest['samples']]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError('Sample IDs must be unique and nonempty')
    records = []
    for repeat in range(1, repeats + 1):
        for sample in manifest['samples']:
            modes = ['flow', 'fixed'] if mode == 'both' else [mode]
            for kind in modes:
                with TemporaryDirectory(prefix='sop-eval-', dir=directory) as tmp:
                    records.extend(run_case(sample, settings, model, Path(tmp), mode=kind, repeat=repeat))
    return records


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def main():
    from evals.sop_review.v08_eval_synthetic import fixtures, oracle

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path)
    add_model_approval_arguments(parser)
    parser.add_argument('--mode', choices=['flow', 'fixed', 'both'], default='both')
    parser.add_argument('--repeats', type=int, default=1)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--scratch', type=Path, default=Path('.runtime'))
    parser.add_argument('--compare', type=Path, nargs=2, metavar=('BASELINE', 'CANDIDATE'))
    parser.add_argument('--revision', help='Algorithm revision label for the report')
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    if args.compare:
        before, after = map(read_json, args.compare)
        if before['provenance'] != after['provenance']:
            parser.error('Baseline and candidate need the same evaluation provenance')
        report = {'baseline': before['revision'], 'candidate': after['revision'], 'provenance': before['provenance'],
                  'pairs': compare_pairs(before['records'], after['records']),
                  'baseline_by_stage': summarize_by_stage(before['records']),
                  'candidate_by_stage': summarize_by_stage(after['records'])}
    else:
        args.scratch.mkdir(parents=True, exist_ok=True)
        if args.manifest:
            settings = Settings()
            try:
                transport = approved_model_client(settings, args.approved_model_base, args.model_ca,
                                                  approved_workflow_id=args.approved_workflow_id,
                                                  approved_profile_id=args.approved_profile_id)
            except (ValueError, OSError):
                parser.error('Manifest replay requires the exact approved model destination/binding and valid CA settings')
            provenance = 'approved_model'
        else:
            transport = nullcontext()
        with transport as client:
            if args.manifest:
                manifest = read_json(args.manifest)
                model = (create_structured_model(settings, http_client=client)
                         if settings.model_backend == 'dify_workflow' else create_structured_model(
                             settings, http_client_factory=partial(approved_model_client, settings,
                                 args.approved_model_base, args.model_ca, asynchronous=True)))
            else:
                manifest = fixtures()
                settings = Settings(_env_file=None, model_name='synthetic-oracle-v1', main_review_min_segments=2,
                                    supplement_review_min_segments=2)
                model = oracle
                provenance = 'synthetic'
            report = {'revision': args.revision, 'provenance': provenance,
                      'model_binding': model_binding(settings) if args.manifest else None,
                      'records': run_manifest(manifest, settings, model, mode=args.mode, repeats=args.repeats,
                                              directory=args.scratch)}
    with args.output.open('x', encoding='utf-8') as target:
        json.dump(report, target, ensure_ascii=False, indent=2)
        target.write('\n')


if __name__ == '__main__':
    main()
