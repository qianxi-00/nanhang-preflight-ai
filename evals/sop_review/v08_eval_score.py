"""Score adjudicated V0.8 point labels and explicitly annotated minutes facts."""
from collections import Counter, defaultdict
from math import ceil
from statistics import median


COST_FIELDS = ('model_calls', 'reserved_tokens', 'duration_ms')


def address(ref):
    return ref['phase'], ref['segment_id'], ref['seq']


def supports(refs, chains):
    return any(all(any(address(ref) == address(anchor) and anchor['quote'] in ref['quote']
                       for ref in refs) for anchor in chain) for chain in chains)


def score(gold, coverage, segments, *, minutes=None):
    source = {address(s): s['text'] for s in segments}
    invalid = set()
    wrong_phase = set()
    counts = Counter(dict.fromkeys((
        'points', 'ambiguous_points', 'false_coverage', 'missed_coverage', 'missing_points', 'wrong_evidence',
        'invalid_evidence', 'rules', 'wrong_rule', 'facts', 'missed_fact', 'missed_critical_fact',
        'unsupported_fact', 'forbidden_fact', 'wrong_phase_evidence',
    ), 0))

    def valid_refs(refs, phase=None):
        valid = []
        for ref in refs:
            original = source.get(address(ref), '')
            key = (*address(ref), ref.get('quote'))
            if not ref.get('quote') or ref['quote'] not in original:
                invalid.add(key)
            elif phase and ref['phase'] != phase:
                wrong_phase.add(key)
            else:
                valid.append(ref)
        return valid

    def chains(label):
        alternatives = label.get('evidence', [])
        if not alternatives or any(not chain or any(
            not item.get('quote') or item['quote'] not in source.get(address(item), '') for item in chain
        ) for chain in alternatives):
            raise ValueError('Positive gold label needs a valid original-text evidence chain')
        return alternatives

    rules = {row['rule_id']: row for row in coverage['rules']}
    points = {}
    for ident, row in rules.items():
        refs = valid_refs(row['evidence'])
        for point in row['point_results']:
            points[ident, point['point_name']] = (point, refs)

    point_results = []
    for label in gold.get('points', []):
        key = label['rule_id'], label['point_name']
        expected = label['status']
        actual, refs = points.get(key, ({}, []))
        status = actual.get('status')
        if expected == 'ambiguous':
            counts['ambiguous_points'] += 1
            point_results.append(dict(rule_id=key[0], point_name=key[1], actual=status, outcome='ambiguous'))
            continue
        if expected not in ('covered', 'uncovered'):
            raise ValueError('Invalid gold point status')
        expected_chains = chains(label) if expected == 'covered' else []
        counts['points'] += 1
        outcome = 'matched'
        if status is None:
            outcome = 'missing_points'
        elif status != expected:
            outcome = 'false_coverage' if status == 'covered' else 'missed_coverage'
        elif status == 'covered' and not supports(
            [ref for ref in refs if ref['segment_id'] in actual['evidence_segment_ids']], expected_chains
        ):
            outcome = 'wrong_evidence'
        if outcome != 'matched':
            counts[outcome] += 1
        point_results.append(dict(rule_id=key[0], point_name=key[1], actual=status, outcome=outcome))

    for label in gold.get('rules', []):
        counts['rules'] += 1
        actual = rules.get(label['rule_id'], {})
        counts['wrong_rule'] += any(actual.get(key) != label[key] for key in ('status', 'covered_by') if key in label)

    statements = []
    if minutes is not None:
        for phase, section in [('main', 'sections'), ('supplement', 'supplement_sections')]:
            for group in minutes[section]:
                for topic in group['topics']:
                    for block in topic['blocks']:
                        refs = valid_refs(block['evidence'], phase)
                        if block.get('text'):
                            statements.append((phase, block['kind'], block['text'], refs))
                        for turn in block.get('turns') or []:
                            statements.append((phase, turn['role'], turn['text'], valid_refs(turn['evidence'], phase)))

    fact_results = []
    for label in gold.get('facts', []):
        if minutes is None:
            raise ValueError('Minutes fact gold requires minutes output')
        outcome = 'matched'
        matching = [refs for phase, role, text, refs in statements
                    if phase == label['phase'] and role == label['role']
                    and all(fragment in text for fragment in label['contains'])]
        forbidden = label.get('forbidden', False)
        if forbidden:
            if matching:
                outcome = 'forbidden_fact'
        else:
            counts['facts'] += 1
            expected_chains = chains(label)
            if not matching:
                outcome = 'missed_fact'
                counts['missed_critical_fact'] += bool(label.get('critical'))
            elif not any(supports(refs, expected_chains) for refs in matching):
                outcome = 'unsupported_fact'
        if outcome != 'matched':
            counts[outcome] += 1
        fact_results.append(dict(id=label['id'], outcome=outcome))

    counts['invalid_evidence'] = len(invalid)
    counts['wrong_phase_evidence'] = len(wrong_phase)
    return {'counts': dict(counts), 'points': point_results, 'facts': fact_results}


def summarize_by_stage(records):
    grouped = defaultdict(list)
    for row in records:
        grouped[row['mode'], row['stage']].append(row)
    summary = []
    for (mode, stage), rows in sorted(grouped.items()):
        scores = [row['score']['counts'] for row in rows if row.get('score') is not None]
        totals = Counter()
        for counts in scores:
            totals.update(counts)
        cost = {}
        for key in COST_FIELDS:
            values = sorted(row[key] for row in rows if key in row)
            if values:
                cost[key] = dict(n=len(values), median=median(values), max=values[-1])
                if len(values) >= 20:
                    cost[key]['p95'] = values[ceil(0.95 * len(values)) - 1]
        summary.append(dict(mode=mode, stage=stage, status_counts=dict(Counter(row['status'] for row in rows)),
                            route_mismatches=sum(row['actual_route'] != row['expected_route'] for row in rows),
                            scored=len(scores), score_totals=dict(totals), cost=cost))
    return summary


def compare_pairs(baseline, candidate):
    def by_key(rows):
        indexed = {(r['sample'], r['mode'], r['stage'], r['repeat']): r for r in rows}
        if len(indexed) != len(rows):
            raise ValueError('Duplicate paired evaluation row')
        return indexed

    def metrics(row):
        return {
            **(row.get('score') or {}).get('counts', {}),
            **{key: row[key] for key in COST_FIELDS if key in row},
        }

    left, right = by_key(baseline), by_key(candidate)
    if left.keys() != right.keys():
        raise ValueError('Baseline and candidate need the same sample, mode, stage and repeat')
    pairs = []
    for key, before in sorted(left.items()):
        after = right[key]
        if any(before[k] != after[k] for k in ('input_sha256', 'config_sha256')):
            raise ValueError('Paired input or model/budget fingerprint differs')
        previous, current = metrics(before), metrics(after)
        delta = {k: round(current[k] - previous[k], 3) for k in sorted(previous.keys() & current.keys())}
        pairs.append(dict(zip(('sample', 'mode', 'stage', 'repeat'), key),
                          before=before['status'], after=after['status'], delta=delta))
    return pairs
