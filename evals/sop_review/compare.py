import argparse
import json
import sys
from contextlib import nullcontext
from pathlib import Path
from time import perf_counter

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from evals.sop_review.v08_eval import add_model_approval_arguments, approved_model_client
from preflight_ai.modules.sop_review.judge import evaluate
from preflight_ai.platform.config import Settings
from preflight_ai.platform.model import ChatModel
from preflight_ai.platform.sop_v07_model import model_binding


def synthetic_oracle(prompt, payload):
    rows = []
    for rule in payload['rules']:
        points = []
        for point in rule['recognitionPoints']:
            segments = [seg for seg in payload['segments'] if point['name'] in seg['text']]
            evidence = [dict(phase=seg['phase'], seq=seg['seq'], quote=seg['text']) for seg in segments]
            points.append(dict(name=point['name'], hit=bool(evidence), reason='synthetic fixture only', confidence=1, evidence=evidence))
        rows.append(dict(rule_id=rule['id'], points=points))
    return dict(rules=rows)


def compare(sample, model, interval):
    segments = sample['segments']
    stop = sample['meeting_end_ms']
    times = list(range(interval, stop, interval)) if interval else []
    if interval == 600000:
        times = times[:1]
    previous, last, calls = [], 0, 0

    def counted(prompt, payload):
        nonlocal calls
        calls += 1
        return model(prompt, payload)

    for boundary in [*times, stop]:
        current = [seg for seg in segments if seg['end_ms'] <= boundary]
        if boundary != stop and len(current) == last:
            continue
        refs = {quote['seq'] for row in previous for point in row['points'] for quote in point['evidence']}
        inputs = [seg for seg in current if seg['seq'] >= last or seg['seq'] in refs]
        started = perf_counter()
        previous = evaluate(counted, sample['rules'], inputs, previous, 'main_result' if boundary == stop else 'precheck', full_context=current)
        elapsed = (perf_counter() - started) * 1000
        last = len(current)
    truth = set(sample['expected_omissions'])
    omissions = {row['rule_id'] for row in previous if not row['covered']}
    covered_count = len(previous) - len(omissions)
    return dict(interval_minutes=interval // 60000, model_calls=calls, omissions=sorted(omissions),
                omission_recall=len(truth & omissions) / len(truth) if truth else None,
                false_tick_rate=len(truth - omissions) / covered_count if covered_count else None,
                final_compute_ms=round(elapsed, 3))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--sample', type=Path, default=Path(__file__).with_name('main_replay.json'))
    parser.add_argument('--approved-model', action='store_true', help='send the specified sample to the configured model')
    add_model_approval_arguments(parser, default_base='https://api.deepseek.com/v1')
    args = parser.parse_args()
    sample = json.loads(args.sample.read_text(encoding='utf-8-sig'))
    transport = nullcontext()
    settings = None
    if args.approved_model:
        settings = Settings()
        try:
            transport = approved_model_client(settings, args.approved_model_base, args.model_ca,
                                              approved_workflow_id=args.approved_workflow_id,
                                              approved_profile_id=args.approved_profile_id)
        except (ValueError, OSError):
            parser.error('Approved model destination/binding or CA settings unavailable')
    with transport as client:
        model = ChatModel(settings, http_client=client) if args.approved_model else synthetic_oracle
        result = dict(mode='configured_model' if args.approved_model else 'synthetic_oracle',
                      model_binding=model_binding(settings) if settings is not None else None,
                      scenarios=[compare(sample, model, interval) for interval in (0, 600000, 300000)])
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
