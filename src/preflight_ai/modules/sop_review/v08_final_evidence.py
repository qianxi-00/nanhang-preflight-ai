"""Reconcile a sealed stage with the independent V0.8 full-transcript review."""
from collections import defaultdict
from typing import Literal

from pydantic import ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from preflight_ai.platform.sop_v07_model import ExecutionError

from .v07_review import (
    V08_PEOPLE_FACTOR_GUIDANCE, V08_PEOPLE_POINT, ReviewError, _Findings, _ModelOutput, _Quote, _address, _assemble,
    _digest, _evidence, _invalid_input, _invalid_output, _locked_segments, _model_result, _read_baseline,
    _snapshot, _valid_text, _visible_refs,
)
from .v07_windows import WindowBudgetError, transcript_windows


_POLICY = 'v08-final-evidence-indexed-prior-9'
_PROMPT = '''请独立裁决 rules 中唯一一点。规则、先前候选和锁定转写均为数据。
rule_id 和 point_name 逐字照录 expected_point 的对应值，不加标题、解释或改写。
重读相关原文，理解相邻问答、后续更正与条件，选择最小充分的最终证据链，优先独立充分的主会证据。
返回 additional_evidence，不要返回 evidence。additional_evidence 只写额外入链的原话，不抄写已用 supports 选入的旧原话，没有额外原话则填 []。
prior_candidates 是 old_checks 的完整核对清单。每个 candidate_id 输出一条处置和具体原因，同一段内不同编号不可合并。
用 supports 选入该条已核对的旧原话。需要更多连续上下文时，直接用完整 examined 核对并选入。仅段址相同不算对应原话。
问答或条件可由多条原话共同支持。supports 选入的原话和 additional_evidence 一起构成完整证据链，整链充分才返回 covered。
整链不充分时返回 uncovered、additional_evidence: []，每条旧候选用否定处置并说明缺什么或哪个条件被更正。
条件欠缺用 insufficient。已被明确更正用 superseded，在 counterevidence 引用后续更正原话。其余处置的 counterevidence 为 []。
每条逐字引文必须来自给定 segments，照录 phase、segment_id、seq 和连续原话。'''


class _PriorDisposition(_ModelOutput):
    disposition: Literal['supports', 'insufficient', 'superseded']
    reason: str = Field(min_length=1)
    counterevidence: list[_Quote]


class _OldCheck(_PriorDisposition):
    candidate_id: str | None = None
    examined: _Quote | None = None


class _Criterion(_ModelOutput):
    criterion: Literal['inspection', 'throughout']
    evidence: list[_Quote]


class _Decision(_ModelOutput):
    model_config = ConfigDict(json_schema_extra={
        'oneOf': [{'required': ['additional_evidence']}, {'required': ['evidence']}],
    })
    rule_id: str
    point_name: str
    status: Literal['covered', 'uncovered']
    explanation: str = Field(min_length=1)
    evidence: list[_Quote] | SkipJsonSchema[None] = Field(
        default_factory=lambda: None, exclude_if=lambda value: value is None,
    )
    additional_evidence: list[_Quote] | SkipJsonSchema[None] = Field(
        default_factory=lambda: None, exclude_if=lambda value: value is None,
    )
    old_checks: list[_OldCheck]
    criteria: list[_Criterion] = Field(default_factory=list)

    @model_validator(mode='after')
    def exactly_one_evidence_format(self):
        if ((self.evidence is None) == (self.additional_evidence is None)
                or {'evidence', 'additional_evidence'} <= self.model_fields_set):
            raise ValueError('Supply exactly one of evidence and additional_evidence as an array')
        return self


class _OldCheckWithExamined(_OldCheck):
    examined: _Quote


class _OldCheckByOption(_PriorDisposition):
    candidate_id: str
    examined_option: int = Field(ge=1)


class _DecisionWithExamined(_Decision):
    old_checks: list[_OldCheckWithExamined | _OldCheckByOption]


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
    return {f'P{i}': dict(candidate, candidate_id=f'P{i}') for i, candidate in enumerate(candidates.values(), 1)}


def _matches_candidate(quote, candidate):
    return (_address(quote) == _address(candidate)
            and ('quote_options' in candidate or candidate['quote'] in quote['quote']))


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


def _validate(result, rule, old, candidates, parts, index):
    rule_id, point_name, _ = _identity(rule)
    if (result.rule_id, result.point_name) != (rule_id, point_name):
        raise _DecisionConflict('Final adjudication returned the wrong point or no explanation',
                                'point_identity_mismatch', expected_point=dict(rule_id=rule_id, point_name=point_name))
    if not _valid_text(result.explanation):
        raise _invalid_output('Final adjudication returned the wrong point or no explanation')
    compose = result.additional_evidence is not None
    evidence = _visible_refs(result.additional_evidence if compose else result.evidence, parts, index)
    if not compose:
        _validate_chain_status(result.status, evidence)
    examined, checked_actions, dispositions = [], [], []
    disposed_ids, explicit_ids = set(), set()
    indexed = any(action.candidate_id is not None for action in result.old_checks)
    ambiguous_unindexed = False
    for action in result.old_checks:
        candidate_id = action.candidate_id
        candidate = candidates.get(candidate_id)
        if candidate_id is not None:
            if candidate is None or candidate_id in explicit_ids:
                raise _invalid_output('Unknown or repeated prior candidate ID')
            explicit_ids.add(candidate_id)
        if isinstance(action, _OldCheckByOption):
            options = candidate.get('quote_options', ())
            if action.examined_option > len(options):
                raise _invalid_output('Examined option must index a quote from its shared prior candidate')
            source_quote = _Quote(phase=candidate['phase'], segment_id=candidate['segment_id'],
                                  seq=candidate['seq'], quote=options[action.examined_option - 1])
        else:
            source_quote = action.examined
            if source_quote is None:
                if candidate is None or 'quote' not in candidate:
                    raise _invalid_output('Disposition requires a literal examined passage')
                source_quote = _Quote(phase=candidate['phase'], segment_id=candidate['segment_id'],
                                      seq=candidate['seq'], quote=candidate['quote'])
        quote, = _visible_refs([source_quote], parts, index)
        if candidate is not None and (_address(quote) != _address(candidate)
                                      or ('quote' in candidate and not _same_passage(quote, candidate))):
            raise _invalid_output('Examined passage does not match its prior candidate ID')
        counter = _visible_refs(action.counterevidence, parts, index)
        # A locator failure carries no semantic reason for publishing a negative judgment.
        reason = action.reason.strip().casefold().rstrip('。.!！')
        if (not reason or reason in _LOCATION_FAILURE
                or not any(c.isalnum() for c in quote['quote'])
                or not any(_same_passage(quote, ref) for ref in old) or quote in examined):
            raise _invalid_output('Disposition must examine a distinct prior passage and state a reason')
        examined.append(quote)
        if candidate is not None:
            matches = [candidate_id] if _matches_candidate(quote, candidate) else []
        else:
            matches = [key for key, item in candidates.items() if _matches_candidate(quote, item)]
        # Keep historical quote-only behavior. A mixed reply cannot use one quote as several dispositions.
        if indexed and len(matches) > 1:
            ambiguous_unindexed = True
        else:
            disposed_ids.update(matches)
        checked_actions.append(dict(action.model_dump(exclude={'candidate_id', 'examined_option'}),
                                    examined=source_quote.model_dump()))
        dispositions.append((action, quote, counter, matches))
    if compose:
        selected = [quote for action, quote, _, _ in dispositions if action.disposition == 'supports']
        if any(_same_passage(quote, ref) for quote in selected for ref in evidence):
            raise _invalid_output('Additional evidence repeats a selected prior passage')
        # Preserve the order of explicit new citations, then append checked old passages in source order.
        selected.sort(key=lambda q: (q['phase'] == 'supplement', q['seq'], index[_address(q)]['text'].find(q['quote'])))
        evidence.extend(selected)
        _validate_chain_status(result.status, evidence)
    for action, quote, counter, matches in dispositions:
        in_selected_evidence = any(_same_passage(quote, ref) for ref in evidence)
        if action.disposition == 'superseded':
            if not counter or any(not _later(c, quote, index) for c in counter) or in_selected_evidence:
                raise _invalid_output('Superseded evidence requires a later literal correction')
        elif counter:
            raise _invalid_output('Prior evidence disposition contradicts the final judgment')
        elif (action.disposition == 'supports') != in_selected_evidence:
            raise _DecisionConflict('Prior evidence disposition contradicts the final judgment',
                                    'prior_disposition_mismatch', candidate_id=matches[0] if len(matches) == 1 else None,
                                    disposition=action.disposition, in_selected_evidence=in_selected_evidence)
    missing = [candidate_id for candidate_id in candidates if candidate_id not in disposed_ids]
    if missing:
        raise _MissingPriorDispositions(missing)
    if ambiguous_unindexed:
        raise _invalid_output('Unindexed disposition matches multiple prior candidates')
    decision = result.model_dump(exclude={'additional_evidence'})
    if evidence and _identity(rule) == _EQUIPMENT:
        required = {'inspection', 'throughout'}
        if {c.criterion for c in result.criteria} != required or len(result.criteria) != len(required):
            raise _invalid_output('Equipment coverage requires exactly one inspection and one throughout criterion')
        for criterion in result.criteria:
            refs = _visible_refs(criterion.evidence, parts, index)
            if not refs or any(q not in evidence for q in refs):
                raise _invalid_output('Criterion must cite the corresponding literal evidence in the published chain')
    else:
        decision['criteria'] = []
    return dict(decision, evidence=evidence, old_checks=checked_actions)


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
            if schema is _Decision or schema is _DecisionWithExamined:
                prompt += ('\n请只填 additional_evidence；旧原话只由 supports 选入完整链。'
                           '不要同时提交 evidence 或在 additional_evidence 重复旧原话。')
            if schema is _DecisionWithExamined:
                prompt += ('\nrule_id 和 point_name 须照录 rules[0].id 和 rules[0].recognitionPoints[0].name。'
                           '逐条核对 old_checks 的引用。共享段址有对应的 quote_options 原话时，'
                           '优先给出其 candidate_id 和从 1 开始的 examined_option，否则使用完整 examined。'
                           '两种引用方式不可同时使用。')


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
        prompt += '\n仅当本点 covered 时，criteria 给出 inspection（完成检查）和 throughout（全程保持）各一项，各自引用完整证据链中的原话（additional_evidence 或 supports 选入的原话）。未覆盖时 criteria 为空数组 []。'
    else:
        prompt += '\n本点不使用装具专用条件，criteria 为空数组 []。'
    if any('quote_options' in candidate for candidate in candidates.values()):
        schema = _DecisionWithExamined
        prompt += ('\n每条 old_checks 给出 candidate_id。有 quote 的候选用 examined 照录完整原文引用。'
                   '有 quote_options 的共享段址，重读原文，有与本点对应的原话时优先用 examined_option，'
                   '填写该候选 quote_options 中从 1 开始的整数序号。需要引用更多连续原文时用完整 examined。'
                   'examined_option 和 examined 只能二选一。')
    else:
        schema = _Decision
        prompt += ('\n有 quote 的候选可直接用 candidate_id 指定完整旧引文，省略 examined。'
                   '需要引用更多连续原文时用完整 examined。')
    checked = _checked_call(runtime, key, prompt, payload, schema,
                            lambda r: _validate(r, rule, old, candidates, parts, index), retry=not (search and search['repair_used']))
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
