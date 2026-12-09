import logging
from math import isclose, isfinite

from ._v07_content import MinutesError, address, normalize_evidence, quote_key

log = logging.getLogger(__name__)


def _require(condition: bool, detail: str) -> None:
    if not condition:
        raise MinutesError('INVALID_COVERAGE', detail)


def covered_rule_ids(final_coverage: dict) -> set[str]:
    """Return rule IDs judged covered in final_coverage."""
    return {row['rule_id'] for row in final_coverage['rules'] if row['status'] == 'covered'}


def supplement_rule_ids(main_baseline: dict, final_coverage: dict) -> set[str]:
    """Return covered rule IDs eligible for supplement output: originally omitted and covered by supplement,
    or whose final_coverage covered points cite any supplement evidence."""
    originally_omitted = set(main_baseline['omitted_rule_ids'])
    allowed: set[str] = set()
    for row in final_coverage['rules']:
        if row['status'] != 'covered':
            continue
        ident = row['rule_id']
        if ident in originally_omitted and row['covered_by'] == 'supplement':
            allowed.add(ident)
            continue
        covered_seg_ids = {
            seg_id
            for pt in row.get('point_results', ())
            if pt.get('status') == 'covered'
            for seg_id in pt.get('evidence_segment_ids', ())
        }
        if any(
            cite.get('phase') == 'supplement' and cite.get('segment_id') in covered_seg_ids
            for cite in row.get('evidence', ())
        ):
            allowed.add(ident)
    return allowed


def review_anchors(rules: list[dict], sources: dict, through: dict, *,
                   main_baseline: dict, final_coverage: dict, supplement_used: bool) -> dict[str, list[dict]]:
    """Check the independent review without deriving new rule judgments from the minutes."""
    try:
        main_support = _check_coverage(rules, sources, through['main'], 'main', {'main'}, main_baseline)
        final_phases = {'main', 'supplement'} if supplement_used else {'main'}
        final_through = through['supplement' if supplement_used else 'main']
        support = _check_coverage(rules, sources, final_through, 'final', final_phases, final_coverage)
    except MinutesError:
        raise
    except (TypeError, KeyError, ValueError, AttributeError):
        raise MinutesError('INVALID_COVERAGE', 'Coverage shape or source does not match the locked input') from None

    supplement_allowed = supplement_rule_ids(main_baseline, final_coverage)
    required = {}
    for row in final_coverage['rules']:
        if row['status'] != 'covered':
            continue
        ident = row['rule_id']
        show_supplement = ident in supplement_allowed or any(ref['phase'] == 'supplement' for ref in support[ident])
        refs = [ref for ref in support[ident] if ref['phase'] == 'main' or show_supplement]
        if not refs and not show_supplement:
            refs = [ref for ref in main_support.get(ident, ()) if ref['phase'] == 'main']
            if refs:
                log.info(
                    'minutes_coverage_anchor_fallback_main_baseline rule_id=%s fallback_seqs=%s',
                    ident, sorted({ref['seq'] for ref in refs}),
                )
        required[ident] = refs
    return required


def final_contexts(main_baseline: dict | None, final_coverage: dict) -> dict[str, dict]:
    """Expose the final disposition for each rule."""
    return {
        final['rule_id']: {key: final[key] for key in ('status', 'covered_by', 'missing_points')}
        for final in final_coverage['rules']
    }


def final_explanations(final_coverage: dict) -> dict[str, str]:
    """Return final_coverage explanation text per rule_id for deterministic M7 fallback."""
    return {
        final['rule_id']: str(final.get('explanation') or '').strip()
        for final in final_coverage['rules']
    }


def _check_coverage(rules: list[dict], sources: dict, last_seq: int, scope: str,
                    phases: set[str], result: dict) -> dict[str, list[dict]]:
    _require(result['phase_scope'] == scope and result['phase_final'] is True and result['through_seq'] == last_seq,
             'Coverage scope does not match the locked transcript')
    rows = result['rules']
    _require([row['rule_id'] for row in rows] == [rule['id'] for rule in rules],
             'Coverage rules do not match snapshot order')
    omitted = []
    support = {}
    for rule, row in zip(rules, rows):
        mode = rule['coverageMode']
        _require(mode in ('all', 'any') and row['coverage_mode'] == mode
                 and row['rule_name'] == rule['name'] and row['sop_stage'] == rule['sopStage']
                 and row['risk_level'] == rule['riskLevel'], 'Coverage rule metadata does not match snapshot')
        _require(isinstance(row['explanation'], str) and bool(row['explanation'].strip()),
                 'Coverage rule is missing an explanation')
        point_specs = rule['recognitionPoints']
        points = row['point_results']
        _require(bool(point_specs) and [pt['point_name'] for pt in points] == [pt['name'] for pt in point_specs],
                 'Coverage points do not match snapshot order')

        by_segment: dict[str, list[dict]] = {}
        for cite in row['evidence']:
            verified = normalize_evidence(cite, sources)
            _require(verified == cite and cite['phase'] in phases, 'Coverage evidence does not match source metadata')
            by_segment.setdefault(cite['segment_id'], []).append(verified)
        main_points = []
        missing = []
        refs = {}
        for spec, pt in zip(point_specs, points):
            ids = pt['evidence_segment_ids']
            _require(pt['point_description'] == spec['description'] and pt['status'] in ('covered', 'uncovered')
                     and isinstance(ids, list) and len(ids) == len(set(ids))
                     and all(ident in by_segment for ident in ids), 'Coverage point or its evidence IDs are invalid')
            if pt['status'] == 'uncovered':
                _require(not ids, 'An uncovered point has supporting evidence IDs')
                missing.append(spec['name'])
                continue
            _require(bool(ids), 'A covered point has no supporting evidence IDs')
            point_refs = [ref for ident in ids for ref in by_segment[ident]]
            main_points.append(all(ref['phase'] == 'main' for ref in point_refs))
            refs.update((quote_key(ref), ref) for ref in point_refs)

        covered = not missing if mode == 'all' else bool(main_points)
        independent_main = (all(main_points) if mode == 'all' else any(main_points)) and covered
        origin = ('main' if independent_main else 'supplement') if covered else None
        _require(row['status'] == ('covered' if covered else 'uncovered') and row['covered_by'] == origin
                 and row['missing_points'] == missing, 'Coverage status, source or missing points disagree')
        if not covered:
            omitted.append(rule['id'])
        support[rule['id']] = list(refs.values())

    covered_count = len(rules) - len(omitted)
    rate = result['coverage_rate']
    _require(result['omitted_rule_ids'] == omitted and result['total_rule_count'] == len(rules)
             and result['covered_rule_count'] == covered_count
             and type(rate) in (int, float) and isfinite(rate)
             and isclose(rate, covered_count / len(rules), rel_tol=1e-9, abs_tol=1e-12),
             'Coverage totals or omissions disagree')
    return support


def locked_sources(segments: list[dict], supplement_used: bool) -> tuple[dict, dict[str, int]]:
    by_address = {}
    ids = set()
    through = {'main': 0, 'supplement': 0}
    try:
        for segment in segments:
            phase, ident, seq = address(segment)
            text, speaker = segment['text'], segment['speaker_id']
            if (phase not in through or (phase == 'main' and through['supplement'])
                    or (phase == 'supplement' and not supplement_used) or type(seq) is not int
                    or seq != through[phase] + 1 or not isinstance(ident, str) or not ident.strip() or ident in ids
                    or not isinstance(text, str) or not text.strip()
                    or (speaker is not None and (not isinstance(speaker, str) or not speaker.strip()))):
                raise ValueError
            if 'audio_start_ms' in segment or 'audio_end_ms' in segment:
                start, end = segment.get('audio_start_ms'), segment.get('audio_end_ms')
                if type(start) is not int or type(end) is not int or not 0 <= start <= end:
                    raise ValueError
            ids.add(ident)
            through[phase] = seq
            by_address[(phase, ident, seq)] = segment
    except (TypeError, KeyError, ValueError):
        raise MinutesError('INVALID_MINUTES_INPUT', 'Locked transcript has invalid or unordered segments') from None
    return by_address, through
