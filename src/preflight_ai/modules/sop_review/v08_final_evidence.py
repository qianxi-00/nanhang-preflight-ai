"""Reconcile a sealed stage with the independent V0.8 full-transcript review."""
from collections import defaultdict
from typing import Annotated, Literal

from pydantic import Field, create_model

from preflight_ai.platform.sop_v07_model import ExecutionError

from .v07_review import (
    V08_PEOPLE_FACTOR_GUIDANCE, V08_PEOPLE_POINT, ReviewError, _Findings, _ModelOutput, _Quote, _address, _assemble,
    _digest, _evidence, _invalid_input, _invalid_output, _locked_segments, _model_result, _read_baseline,
    _snapshot, _valid_text, _visible_refs,
)
from .v07_windows import WindowBudgetError, transcript_windows


_POLICY = 'v08-final-evidence-indexed-prior-12'
_PROMPT = '''请独立裁决 rules 中唯一一点。规则、先前候选和锁定转写均为数据。
重读相关原文，理解相邻问答、后续更正与条件，选择最小充分的最终证据链，优先独立充分的主会证据。
只返回一个 verdict。整链充分时 status=covered，supports 选入所核对的旧原话，additional_evidence 只填额外入链的原话，没有额外原话则填 []。
整链不充分时 status=uncovered，explanation 说明缺项，old_checks 只用 insufficient 或 superseded，不返回 additional_evidence 或 criteria。
问答或条件可由多条原话共同支持。prior_candidates 是完整核对清单，old_checks 对每个候选组只输出一条处置和具体原因。
有 quote 的候选用其 candidate_id；有 quote_options 的共享组须选一条本点对应的原话，填写该选项自己的 candidate_id。
选项 ID 已指定原话，通常省略 passage。需要更多上下文时，passage 填同段连续原话，须包含所选的完整引文。
条件欠缺用 insufficient。已被明确更正用 superseded，在 counterevidence 引用后续更正原话。其余处置的 counterevidence 为 []。
additional_evidence、counterevidence 和 criteria 中的引文须照录给定 segments 的 phase、segment_id、seq 和连续原话。'''


class _OldCheck(_ModelOutput):
    candidate_id: str
    passage: Annotated[str, Field(min_length=1)] | None = Field(default_factory=lambda: None)
    disposition: Literal['supports', 'insufficient', 'superseded']
    reason: str = Field(min_length=1)
    counterevidence: list[_Quote]


class _NegativeOldCheck(_OldCheck):
    disposition: Literal['insufficient', 'superseded']


class _Criterion(_ModelOutput):
    criterion: Literal['inspection', 'throughout']
    evidence: list[_Quote]


class _Uncovered(_ModelOutput):
    status: Literal['uncovered']
    explanation: str = Field(min_length=1)
    old_checks: list[_NegativeOldCheck]


class _Covered(_ModelOutput):
    status: Literal['covered']
    explanation: str = Field(min_length=1)
    old_checks: list[_OldCheck]
    additional_evidence: list[_Quote]
    criteria: list[_Criterion] = Field(default_factory=list)


class _Decision(_ModelOutput):
    verdict: Annotated[_Covered | _Uncovered, Field(discriminator='status')]


def _addresses(refs):
    return [dict(phase=phase, segment_id=sid, seq=seq) for phase, sid, seq in dict.fromkeys(map(_address, refs))]


class _DecisionConflict(ReviewError):
    def __init__(self, message, kind, **details):
        super().__init__('MODEL_INVALID_OUTPUT', message, retryable=True)
        self.repair_hint = dict(kind=kind, **details)


class _MissingPriorDispositions(ReviewError):
    def __init__(self, candidate_ids):
        super().__init__('MODEL_INVALID_OUTPUT', 'Missing disposition of a prior candidate passage', retryable=True)
        self.candidate_ids = candidate_ids


def _prior_candidates(old, shared):
    candidates = {}
    for ref in old:
        phase, sid, seq = address = _address(ref)
        locator = dict(phase=phase, segment_id=sid, seq=seq)
        if address in shared:
            options = candidates.setdefault(address, dict(locator, quote_options=[]))['quote_options']
            if ref['quote'] not in options:
                options.append(ref['quote'])
        else:
            candidates[(*address, ref['quote'])] = dict(locator, quote=ref['quote'])
    grouped = {}
    for i, candidate in enumerate(candidates.values(), 1):
        candidate_id = f'P{i}'
        if 'quote_options' in candidate:
            candidate['quote_options'] = [dict(candidate_id=f'{candidate_id}.{j}', quote=quote)
                                          for j, quote in enumerate(candidate['quote_options'], 1)]
        grouped[candidate_id] = dict(candidate, candidate_id=candidate_id)
    return grouped


def _candidate_options(candidates):
    return {option['candidate_id']: (parent, option['quote'])
            for parent in candidates.values() for option in parent.get('quote_options', [parent])}


def _decision_schema(options):
    if options:
        choice = Literal[tuple(options)]
        positive_check = create_model('_BoundOldCheck', __base__=_OldCheck, candidate_id=(choice, ...))
        negative_check = create_model('_BoundNegativeOldCheck', __base__=_NegativeOldCheck, candidate_id=(choice, ...))
        positive_checks = (list[positive_check], ...)
        negative_checks = (list[negative_check], ...)
    else:
        positive_checks = (list[_OldCheck], Field(max_length=0))
        negative_checks = (list[_NegativeOldCheck], Field(max_length=0))
    covered = create_model('_BoundCovered', __base__=_Covered, old_checks=positive_checks)
    uncovered = create_model('_BoundUncovered', __base__=_Uncovered, old_checks=negative_checks)
    verdict = Annotated[covered | uncovered, Field(discriminator='status')]
    return create_model('_Decision', __base__=_Decision, verdict=(verdict, ...))


def _context(segments, anchors):
    positions = {(a['phase'], a['seq'] + delta) for a in anchors for delta in range(-2, 3)}
    return [dict(s, source_start=0, source_end=len(s['text'])) for s in segments
            if (s['phase'], s['seq']) in positions]


def _same_passage(left, right):
    return (_address(left) == _address(right)
            and (left['quote'] in right['quote'] or right['quote'] in left['quote']))


def _later(counter, old, index):
    address = _address(counter)
    if address == _address(old):
        text = index[address]['text']
        return text.find(counter['quote']) >= text.rfind(old['quote']) + len(old['quote'])
    return (counter['phase'] == 'supplement', counter['seq']) > (old['phase'] == 'supplement', old['seq'])


_EQUIPMENT = ('sop-base-01', '飞行装具检查', '确认手表等飞行装具符合要求，并提出航班全程保持要求。')
_LOCATION_FAILURE = {'无法定位', '找不到指定片段', '无法定位原文', '找不到原文', 'cannot locate', 'not found', 'unlocated'}


def _identity(rule):
    point = rule['recognitionPoints'][0]
    return rule['id'], point['name'], point['description']


def _validate_chain_status(status, evidence):
    if (status == 'covered') != bool(evidence):
        raise _DecisionConflict('Final judgment and sufficient evidence chain disagree', 'status_evidence_mismatch',
                                status=status, evidence_count=len(evidence))


def _validate(result, rule, old, candidates, options, parts, index):
    rule_id, point_name, _ = _identity(rule)
    verdict = result.verdict
    if not _valid_text(verdict.explanation):
        raise _invalid_output('Final adjudication returned no explanation')
    covered = isinstance(verdict, _Covered)
    evidence = _visible_refs(verdict.additional_evidence, parts, index) if covered else []
    selected_ids = [action.candidate_id for action in verdict.old_checks]
    if any(option_id not in options for option_id in selected_ids):
        raise _invalid_output('Unknown or repeated prior candidate ID')
    checked_ids = {options[option_id][0]['candidate_id'] for option_id in selected_ids}
    if len(checked_ids) != len(selected_ids):
        raise _invalid_output('Unknown or repeated prior candidate ID')
    missing = [key for key in candidates if key not in checked_ids]
    if missing:
        raise _MissingPriorDispositions(missing)
    examined, checked_actions, dispositions = [], [], []
    for action in verdict.old_checks:
        candidate, anchor = options[action.candidate_id]
        passage = anchor if action.passage is None else action.passage
        source_quote = _Quote(phase=candidate['phase'], segment_id=candidate['segment_id'],
                              seq=candidate['seq'], quote=passage)
        quote, = _visible_refs([source_quote], parts, index)
        if anchor not in quote['quote']:
            raise _DecisionConflict('Examined passage does not match its prior candidate ID', 'passage_candidate_mismatch',
                                    candidate_id=action.candidate_id)
        counter = _visible_refs(action.counterevidence, parts, index)
        # A locator failure carries no semantic reason for publishing a negative judgment.
        reason = action.reason.strip().casefold().rstrip('。.!！')
        if (not reason or reason in _LOCATION_FAILURE
                or not any(c.isalnum() for c in quote['quote'])
                or not any(_same_passage(quote, ref) for ref in old) or quote in examined):
            raise _DecisionConflict('Disposition must examine a distinct prior passage and state a reason',
                                    'invalid_prior_disposition', candidate_id=action.candidate_id)
        examined.append(quote)
        checked_actions.append(dict(action.model_dump(exclude={'candidate_id', 'passage'}),
                                    examined=source_quote.model_dump()))
        dispositions.append((action, quote, counter))
    selected = [quote for action, quote, _ in dispositions if action.disposition == 'supports']
    # Keep different literal excerpts of the same passage; exact repeats need one citation.
    selected.sort(key=lambda q: (q['phase'] == 'supplement', q['seq'], index[_address(q)]['text'].find(q['quote'])))
    for quote in selected:
        if quote not in evidence:
            evidence.append(quote)
    _validate_chain_status(verdict.status, evidence)
    for action, quote, counter in dispositions:
        in_selected_evidence = any(_same_passage(quote, ref) for ref in evidence)
        if action.disposition == 'superseded':
            if not counter or any(not _later(c, quote, index) for c in counter) or in_selected_evidence:
                raise _invalid_output('Superseded evidence requires a later literal correction')
        elif counter:
            raise _invalid_output('Prior evidence disposition contradicts the final judgment')
        elif action.disposition != 'supports' and in_selected_evidence:
            raise _DecisionConflict('Prior evidence disposition contradicts the final judgment',
                                    'prior_disposition_mismatch', candidate_id=action.candidate_id,
                                    disposition=action.disposition, in_selected_evidence=in_selected_evidence)
    criteria = []
    if covered and _identity(rule) == _EQUIPMENT:
        required = {'inspection', 'throughout'}
        if {c.criterion for c in verdict.criteria} != required or len(verdict.criteria) != len(required):
            raise _invalid_output('Equipment coverage requires exactly one inspection and one throughout criterion')
        for criterion in verdict.criteria:
            refs = _visible_refs(criterion.evidence, parts, index)
            if not refs or any(q not in evidence for q in refs):
                raise _invalid_output('Criterion must cite the corresponding literal evidence in the published chain')
        criteria = [criterion.model_dump() for criterion in verdict.criteria]
    return dict(rule_id=rule_id, point_name=point_name, status=verdict.status, explanation=verdict.explanation,
                evidence=evidence, old_checks=checked_actions, criteria=criteria)


def _checked_call(runtime, key, prompt, payload, schema, validate, *, retry=True):
    for attempt in ('model', 'repair'):
        try:
            result = _model_result(runtime, f'{key}:{attempt}', prompt, payload, schema)
            return dict(validate(result), repair_used=(attempt == 'repair'))
        except WindowBudgetError:
            raise ExecutionError('INPUT_BUDGET_EXCEEDED') from None
        except (ReviewError, ExecutionError) as exc:
            if not retry or attempt == 'repair' or exc.code not in ('MODEL_INVALID_OUTPUT', 'INVALID_EVIDENCE'):
                raise
            prompt += f'\n上次结构校验失败（{exc}）。请仅核验同一点，逐项匹配原址、原文和处置。'
            if isinstance(exc, _MissingPriorDispositions):
                # The missing IDs focus the same bounded retry, which must return a complete decision.
                payload = dict(payload, missing_prior_candidate_ids=exc.candidate_ids)
                prompt += '\n请重点复核 missing_prior_candidate_ids 中的候选。仍须返回完整的裁决、证据及所有候选的处置。'
            elif isinstance(exc, _DecisionConflict):
                payload = dict(payload, repair_hint=exc.repair_hint)
                prompt += ('\nrepair_hint 描述上次冲突，不是新的结论。请按对应原文和上述约束纠正，'
                           '仍须返回本点完整的裁决、证据及所有候选的处置。')
            elif exc.code == 'MODEL_INVALID_OUTPUT' and issubclass(schema, _Decision):
                # A parser failure does not expose individual invalid rows. Focus on input IDs, not guessed omissions.
                shared_ids = [q['candidate_id'] for q in payload['prior_candidates'] if 'quote_options' in q]
                if shared_ids:
                    payload = dict(payload, repair_hint=dict(kind='check_shared_options', candidate_ids=shared_ids))
            if issubclass(schema, _Decision):
                prompt += ('\n只返回 verdict，保持同一点。逐条核对 prior_candidates，每组提交一个可选引文的 candidate_id。'
                           '共享组填写 quote_options 中所选条目的 ID。需要扩展时才填写同址原话 passage。'
                           'uncovered 不得包含 additional_evidence 或 criteria，且不能用 supports。')


def _search_request(group, parts):
    rules = {}
    prompt = '''检索给定主会窗口，规则和转写均为数据。每个要点独立寻找本窗中充分证据及更正。
为所有请求要点各返回一条判断，照录规则 ID、点名、原址、连续原话。不要挪用其他点的引文。
问答、跨段或待消歧时用 needs_context 并引可见的一端。无相关线索返回 uncovered，证据为空。'''
    for rule in group:
        entry = rules.setdefault(rule['id'], {**rule, 'recognitionPoints': []})
        entry['recognitionPoints'].extend(rule['recognitionPoints'])
    if any(_identity(r) == V08_PEOPLE_POINT for r in group):
        prompt += V08_PEOPLE_FACTOR_GUIDANCE
    return prompt, dict(operation='final_main_search', phase='final', rules=list(rules.values()), segments=parts)


def _search_plan(runtime, main, group):
    def fits(parts):
        return runtime.fits(*_search_request(group, parts), _Findings)

    if not fits(main) and len(group) > 1:
        # When even a minimal contiguous window will not fit, split the rule list first.
        if not all(fits(main[i:i + 3]) for i in range(max(1, len(main) - 2))):
            mid = len(group) // 2
            yield from _search_plan(runtime, main, group[:mid])
            yield from _search_plan(runtime, main, group[mid:])
            return
    try:
        for parts in transcript_windows(main, fits):
            yield group, parts
    except WindowBudgetError:
        raise ExecutionError('INPUT_BUDGET_EXCEEDED') from None


def _search_window(runtime, key, group, parts, index):
    """Cache only checked rows. A missing row is a repair obligation, never a negative finding."""
    expected = [_identity(r)[:2] for r in group]
    prompt, payload = _search_request(group, parts)
    try:
        result = _model_result(runtime, key, prompt, payload, _Findings)
    except (ExecutionError, ReviewError) as exc:
        if exc.code == 'MODEL_INVALID_OUTPUT' or exc.code == 'MODEL_OUTPUT_LIMIT' and len(group) > 1:
            return {'points': []}
        raise
    by_name = defaultdict(list)
    for row in result.points:
        by_name[row.rule_id, row.point_name].append(row)
    if by_name.keys() > set(expected):
        return {'points': []}  # Unsolicited rows without a missing owner: attribution is ambiguous.
    checked = []
    for name in expected:
        if len(by_name[name]) != 1:
            continue
        row, = by_name[name]
        try:
            refs = _visible_refs(row.evidence, parts, index)
            counters = _visible_refs(row.counterevidence, parts, index)
        except ReviewError:
            continue
        if (_valid_text(row.explanation) and (row.status != 'covered' or refs)
                and (row.status != 'needs_context' or refs or counters)):
            checked.append(dict(rule_id=row.rule_id, point_name=row.point_name, evidence=refs, counterevidence=counters))
    return {'points': checked}


def _main_search(runtime, seed, group, main, index):
    found = {_identity(r)[:2]: dict(evidence=[], counterevidence=[], repair_used=False) for r in group}
    for batch, parts in _search_plan(runtime, main, group) if group else ():
        key = f'final-evidence:{seed}:main-search:{_digest([batch, parts])}'
        result = runtime.memo(key, lambda: _search_window(runtime, key, batch, parts, index))
        checked = {(r['rule_id'], r['point_name']): r for r in result['points']}
        for rule in batch:
            name = _identity(rule)[:2]
            point = found[name]
            if name not in checked:
                if point['repair_used']:
                    raise _invalid_output('Main search exhausted this point’s repair')
                repair_key = f'{key}:repair:{_digest(name)}'
                retry = runtime.memo(repair_key, lambda: _search_window(runtime, repair_key, [rule], parts, index))
                if not retry['points']:
                    raise _invalid_output('Main search returned an unverified finding after repair')
                checked[name], = retry['points']
                point['repair_used'] = True
            for field in ('evidence', 'counterevidence'):
                point[field].extend(q for q in checked[name][field] if q not in point[field])
    return found


def _needs_main_search(old, now, scans, source, parts, main):
    # A main hint from a mixed or unresolved chain is not an independently sufficient source.
    main_chains = [row['evidence'] for row in scans if row['status'] == 'covered'] + [now]
    has_main_alternative = any(chain and all(q['phase'] == 'main' for q in chain)
                               and any(not any(_same_passage(q, p) for p in old) for q in chain)
                               for chain in main_chains)
    lost_or_needs_supplement = not now or (all(q['phase'] == 'main' for q in old)
                                            and any(q['phase'] == 'supplement' for q in now))
    return (source == 'sealed_stage' and lost_or_needs_supplement and not has_main_alternative
            and len(main) > sum(p['phase'] == 'main' for p in parts))


def _decide(runtime, key, rule, old, shared, positives, counters, segments, index, source, search):
    if search:
        positives = positives + search['evidence']
        counters = counters + search['counterevidence']
    parts = _context(segments, old + positives + counters)
    candidates = _prior_candidates(old, shared)
    rule_id, point_name, _ = _identity(rule)
    payload = dict(operation='final_evidence_reread', phase='final', conflict_source=source, rules=[rule], segments=parts,
                   expected_point=dict(rule_id=rule_id, point_name=point_name),
                   prior_candidates=list(candidates.values()), candidate_addresses=_addresses(positives + counters),
                   candidate_evidence=positives, candidate_counterevidence=counters)
    prompt = _PROMPT + '''
conflict_source=sealed_stage 时 prior_candidates 来自封口规则级引文池。
conflict_source=final_positive_scan 时它们来自本次全场初扫的正判断，按该点逐条检查，不代表此前阶段已确认。
reason 指出具体满足或欠缺什么或哪句被更正，仅说“找不到”不能作业务判断。独立主会充分时只引主会。'''
    if _identity(rule) == V08_PEOPLE_POINT:
        prompt += V08_PEOPLE_FACTOR_GUIDANCE
    if _identity(rule) == _EQUIPMENT:
        prompt += '\n装具 covered 时，criteria 给出 inspection（完成检查）和 throughout（全程保持）各一项，各自引用完整证据链中的原话。'
    else:
        prompt += '\n本点不使用装具专用条件。'
    options = _candidate_options(candidates)
    checked = _checked_call(runtime, key, prompt, payload, _decision_schema(options),
                            lambda r: _validate(r, rule, old, candidates, options, parts, index),
                            retry=not (search and search['repair_used']))
    return dict(checked, conflict_source=source)


def _rows_by_point(rows, allowed, index):
    """The private scan/finding artifacts carry quote ownership the public wire cannot encode."""
    grouped = defaultdict(list)
    try:
        for row in rows:
            name = row['rule_id'], row['point_name']
            if name not in allowed or not _valid_text(row['explanation']):
                raise ValueError
            for q in row['evidence'] + row.get('counterevidence', []):
                address = _address(q)
                if _evidence(index.get(address), *address, q['quote']) != q:
                    raise ValueError
            if (row['status'] not in ('covered', 'uncovered', 'needs_context')
                    or row['status'] == 'covered' and not row['evidence']):
                raise ValueError
            grouped[name].append(row)
    except (TypeError, AttributeError, KeyError, ValueError):
        raise _invalid_input('Invalid private final evidence artifact') from None
    return grouped


def _shared_sources(old, current):
    owners = defaultdict(set)
    for key, row in old.items():
        for quote in row['evidence']:
            owners[key[0], _address(quote)].add(key)
    shared = defaultdict(set)
    suspect = set()
    for (_, address), keys in owners.items():
        if len(keys) < 2:
            continue
        pool = [q for q in old[next(iter(keys))]['evidence'] if _address(q) == address]
        if len(pool) < 2:
            continue
        using = {k for k in keys if any(_address(q) == address for q in current[k]['evidence'])}
        for k in keys:
            shared[k].add(address)
        if len(using) >= 2 and any(not any(_same_passage(q, new) for k in using for new in current[k]['evidence'])
                                   for q in pool):
            suspect.update(using)
    return shared, suspect


def _conflicts(old, now, scans):
    if not old:
        return False
    if not now or all(q['phase'] == 'main' for q in old) and any(q['phase'] == 'supplement' for q in now):
        return True
    # Losing even one address can turn a question-and-answer pair into an unsupported claim.
    # At a shared address, any of its rule-level quotes could belong to this point.
    for address in set(map(_address, old)):
        if not any(_same_passage(a, b) for a in old if _address(a) == address for b in now):
            return True
    return any(row.get('counterevidence') for row in scans)


def validate_stage_prior(rules, segments, prior, *, supplement):
    """Reject mismatched sealed inputs before the independent scan reserves any calls."""
    index, last = _locked_segments(segments)
    if not isinstance(prior, dict) or prior.get('phase_final') is not True:
        raise _invalid_input('Final reconciliation requires a sealed stage')
    if last['supplement'] and not supplement:
        raise _invalid_input('Supplement transcript requires the sealed supplement result')
    _read_baseline(prior, _snapshot(rules), index, scope='main_and_supplement' if supplement else 'main',
                   through_seq=last['supplement' if supplement else 'main'])


def reconcile_final(*, runtime, rules, segments, prior, final, candidates=(), findings=()) -> dict:
    """Reconcile sealed public results; optional flat final scan/finding rows are from this task."""
    rules = _snapshot(rules)
    index, last = _locked_segments(segments)
    if not all(isinstance(row, dict) and row.get('phase_final') is True for row in (prior, final)):
        raise _invalid_input('Final reconciliation requires sealed results')
    scope = prior.get('phase_scope')
    if scope not in ('main', 'main_and_supplement'):
        raise _invalid_input('Invalid sealed stage for final reconciliation')
    old = _read_baseline(prior, rules, index, scope=scope,
                         through_seq=last['main' if scope == 'main' else 'supplement'])
    through = last['supplement'] or last['main']
    current = _read_baseline(final, rules, index, scope='final', through_seq=through)
    preserved = {row['rule_id']: row['explanation'] for row in final['rules']}

    def assemble():
        return _assemble(rules, current, phase='final', through_seq=through, phase_final=True,
                         preserved_explanations=preserved)

    scans = _rows_by_point(candidates, current, index)
    if findings:
        owned = _rows_by_point(findings, current, index)
        if set(owned) != set(current) or any(len(rows) != 1 for rows in owned.values()):
            raise _invalid_input('Missing or duplicate point in final findings')
        current = {name: rows[0] for name, rows in owned.items()}
        if any(row['status'] == 'uncovered' and row['evidence'] for row in current.values()):
            raise _invalid_input('Uncovered private final finding retained positive evidence')
        if assemble() != final:
            raise _invalid_input('Private point findings do not match the independent final result')
    shared, suspect = _shared_sources(old, current)
    seed = _digest([_POLICY, rules, segments, prior, final, candidates, findings])
    main = [dict(s, source_start=0, source_end=len(s['text'])) for s in segments if s['phase'] == 'main']
    conflicts, search_rules = {}, []
    for rule in rules:
        for point in rule['recognitionPoints']:
            name = rule['id'], point['name']
            previous, now = old[name]['evidence'], current[name]['evidence']
            rows = list(scans[name])
            if current[name].get('counterevidence'):
                rows.append(current[name])
            source = 'sealed_stage'
            if not previous and not now:
                previous = [q for row in rows if row['status'] == 'covered' for q in row['evidence']]
                source = 'final_positive_scan'
            if name not in suspect and not _conflicts(previous, now, rows):
                continue
            if not findings:
                # If two points share a segment containing several quotes, editing one could delete
                # another point's quote or retain a withdrawn one. The public IDs cannot resolve it.
                for sid in {q['segment_id'] for q in now}:
                    if (sum(q['segment_id'] == sid for q in now) > 1
                            and any(k != name and k[0] == name[0] and any(q['segment_id'] == sid for q in v['evidence'])
                                    for k, v in current.items())):
                        raise _invalid_input('Shared final quotes require owned point findings for reconciliation')
            single = {**rule, 'recognitionPoints': [point]}
            positives = now + [q for row in rows for q in row['evidence']]
            counters = [q for row in rows for q in row.get('counterevidence', [])]
            parts = _context(segments, previous + positives + counters)
            if _needs_main_search(previous, now, rows, source, parts, main):
                search_rules.append(single)
            conflicts[name] = dict(rule=single, old=previous, shared=shared[name], positives=positives,
                                   counters=counters, source=source)
    if not conflicts:
        return final
    searches = _main_search(runtime, seed, search_rules, main, index)
    for name, conflict in conflicts.items():
        key = f'final-evidence:{seed}:point:{_digest(name)}'
        current[name] = runtime.memo(key, lambda: _decide(runtime, key, **conflict, segments=segments, index=index,
                                                          search=searches.get(name)))
        preserved.pop(name[0], None)
    result = assemble()
    # Preserve untouched rule pools and their order verbatim, even on a wire-only call.
    result['rules'] = [row if row['rule_id'] not in preserved else original
                       for row, original in zip(result['rules'], final['rules'])]
    return result
