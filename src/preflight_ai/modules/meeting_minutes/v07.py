from collections import Counter, defaultdict
from datetime import datetime, timezone
from hashlib import sha256
import inspect
import json
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from preflight_ai.contracts.sop_v07 import MeetingInfo
from preflight_ai.modules.sop_review.v07_windows import WindowBudgetError, transcript_windows
from preflight_ai.platform.parallel import ordered_parallel

from ._v07_content import (
    DRAFT_PROMPT, REPAIR_PROMPT, SCAN_PROMPT, Candidate, DraftOutput, MinutesError, Presented,
    ScanOutput, SourceRef, address, align_block, covers, normalize_evidence, order, public_block, quote_key,
)
from ._v07_coverage import final_contexts, locked_sources, review_anchors

_PREFIX = 'minutes/v08'
_OTHER = '其他会议事项'
_ROUNDS = 2
_LOCATIONS = 3
_SCAN_RULE_CHUNK = 5
_SCAN_REPAIR_PROMPT = SCAN_PROMPT + '''
本次仅定向回读 problems，跳过常规窗口遍历。每项保留原 rule_id、kind 和全部 locations，给出段内连续逐字 quote。
不得调换段址或增加其他候选。若无法确认某项的事实或发言，无需返回该项。'''


class _State(TypedDict, total=False):
    scan_ref: str
    draft_ref: str
    check_ref: str
    repair_round: int
    remaining: int
    result_ref: str


def _context_limit() -> MinutesError:
    return MinutesError('MODEL_CONTEXT_LIMIT', 'Minutes cannot read all required sources within the configured context')


def _missing_work():
    raise MinutesError('MINUTES_WORK_MISSING', 'A minutes work reference is unavailable')


def _parallel_limit(runtime) -> int:
    slots = getattr(runtime, 'slots', None)
    return getattr(slots, 'per_meeting', 6) or 6


def _call_minutes(runtime, key: str, prompt: str, payload: dict, schema):
    try:
        params = inspect.signature(runtime.call).parameters
        supports = 'capability' in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        supports = False
    if supports:
        return runtime.call(key, prompt, payload, schema, capability='minutes_compose')
    return runtime.call(key, prompt, payload, schema)


def _llm_segments(window: list[dict]) -> list[dict]:
    return [{k: part[k] for k in ('phase', 'segment_id', 'seq', 'text', 'speaker_ref') if k in part} for part in window]


def _scan_payload(rules: list[dict], include_other: bool, window: list[dict]) -> dict:
    return {'rules': rules, 'include_other': include_other, 'segments': _llm_segments(window)}


def _scan_plan(runtime, rules: list[dict], segments: list[dict], *, include_other: bool = True):
    fits = lambda window: runtime.fits(SCAN_PROMPT, _scan_payload(rules, include_other, window), ScanOutput)
    if fits([]):
        try:
            return [(rules, include_other, transcript_windows(segments, fits))]
        except WindowBudgetError:
            pass
    if len(rules) > 1:
        middle = len(rules) // 2
        return (_scan_plan(runtime, rules[:middle], segments, include_other=include_other)
                + _scan_plan(runtime, rules[middle:], segments, include_other=False))
    if rules and include_other:
        return (_scan_plan(runtime, rules, segments, include_other=False)
                + _scan_plan(runtime, [], segments, include_other=True))
    raise _context_limit()


def _verify_scan_ranges(windows: list[list[dict]], sources: dict) -> None:
    covered_to = dict.fromkeys(sources, 0)
    previous = []
    for window in windows:
        if previous and (len(window) < 3 or previous[-2:] != window[:2]):
            raise _context_limit()
        for part in window[(2 if previous else 0):]:
            key = address(part)
            start, end = part['source_start'], part['source_end']
            if (key not in sources or start != covered_to[key] or end <= start
                    or end > len(sources[key]['text']) or sources[key]['text'][start:end] != part['text']):
                raise _context_limit()
            covered_to[key] = end
        previous = window
    if any(end != len(sources[key]['text']) for key, end in covered_to.items()):
        raise _context_limit()


def _scan_identity(candidate: Candidate, by_pos: dict) -> str:
    positions = sorted([ref.phase, ref.segment_id or by_pos.get((ref.phase, ref.seq), ''), ref.seq]
                       for ref in candidate.evidence)
    return json.dumps([candidate.rule_id, candidate.kind, positions], ensure_ascii=False, separators=(',', ':'))


def _reread_scan(runtime, key: str, window: list[dict], rules: list[dict], include_other: bool,
                 targets: dict, positions: set, sources: dict) -> dict | None:
    slices = [part for part in window if address(part) in positions]
    repair_payload = {**_scan_payload(rules, include_other, slices), 'problems': list(targets.values())}
    if not runtime.fits(_SCAN_REPAIR_PROMPT, repair_payload, ScanOutput):
        return None
    try:
        output = _call_minutes(runtime, key, _SCAN_REPAIR_PROMPT, repair_payload, ScanOutput)
    except Exception as exc:
        if not isinstance(exc, ValidationError) and getattr(exc, 'code', None) != 'MODEL_INVALID_OUTPUT':
            raise
        return {}
    presented = Presented(slices, sources)
    proposals = defaultdict(list)
    for candidate in output.candidates:
        identity = _scan_identity(candidate, presented.by_pos)
        if identity in targets:
            proposals[identity].append(candidate)
    fixed = {}
    for identity, options in proposals.items():
        if len(options) != 1:
            continue
        candidate = options[0]
        try:
            cites = presented.evidence(candidate.evidence, 'main' if candidate.rule_id is None else None)
        except ValueError:
            continue
        fixed[identity] = {**candidate.model_dump(exclude={'evidence'}), 'evidence': cites}
    return fixed


def _scan_window(runtime, work_key: str, rules: list[dict], include_other: bool, window: list[dict], sources: dict,
                 *, collect_repairs: bool = False):
    payload = _scan_payload(rules, include_other, window)
    prompt = SCAN_PROMPT
    if not include_other:
        prompt += '\n本次 include_other=false：严禁返回 rule_id=null；只保留明确属于所给 rules[*].id 的候选。'
    if not runtime.fits(prompt, payload, ScanOutput):
        raise _context_limit()
    allowed = {rule['id'] for rule in rules}
    if include_other:
        allowed.add(None)
    output = _call_minutes(runtime, work_key, prompt, payload, ScanOutput)
    presented = Presented(window, sources)
    identities = Counter(_scan_identity(candidate, presented.by_pos) for candidate in output.candidates) if collect_repairs else {}
    candidates, rejected, targets = [], [], {}
    target_positions = set()
    dropped = 0
    for candidate in output.candidates:
        if candidate.rule_id is None and not include_other:
            dropped += 1
            continue
        if candidate.rule_id not in allowed:
            raise MinutesError('MODEL_INVALID_OUTPUT', 'Minutes candidate is outside its planned rule group',
                               retryable=True)
        phase = 'main' if candidate.rule_id is None else None
        try:
            cites = presented.evidence(candidate.evidence, phase)
        except ValueError:
            if candidate.kind == 'case':
                dropped += 1
                continue
            refs = []
            for ref in candidate.evidence:
                sid = presented.by_pos.get((ref.phase, ref.seq)) or ref.segment_id or ''
                refs.append({'phase': ref.phase, 'segment_id': sid, 'seq': ref.seq})
            if not refs or any(address(ref) not in presented.parts for ref in refs):
                raise MinutesError('INVALID_EVIDENCE', 'A scan candidate has no valid location to repair',
                                   retryable=True) from None
            identity = _scan_identity(candidate, presented.by_pos) if collect_repairs else None
            rejected.append((identity, [
                {**_issue('INVALID_EVIDENCE', ref, detail='候选引文不符，按段址回读',
                          kind='question' if candidate.kind == 'question' and ref['phase'] == 'main' else None),
                 'rule_id': candidate.rule_id} for ref in refs
            ]))
            if collect_repairs and identities[identity] == 1:
                positions = target_positions | {address(ref) for ref in refs}
                if len(positions) <= _LOCATIONS:
                    try:
                        presented.evidence([SourceRef(**ref) for ref in refs], phase)
                    except ValueError:
                        pass
                    else:
                        targets[identity] = {'rule_id': candidate.rule_id, 'kind': candidate.kind, 'locations': refs}
                        target_positions = positions
            continue
        candidates.append({**candidate.model_dump(exclude={'evidence'}), 'evidence': cites})
    return {
        'candidates': candidates,
        'rejected': [[identity, issues] for identity, issues in rejected],
        'targets': targets,
        'target_positions': [list(pos) for pos in sorted(target_positions)],
        'dropped_optional_evidence': dropped,
    }


def _merge_candidates(items: list[dict]) -> dict[str | None, list[dict]]:
    by_topic = defaultdict(dict)
    for item in items:
        key = item['kind'], tuple(quote_key(cite) for cite in item['evidence'])
        by_topic[item['rule_id']].setdefault(key, item)
    return {ident: sorted(unique.values(), key=lambda item: order(item['evidence'][0]))
            for ident, unique in by_topic.items()}


def _source_reads(runtime, prompt: str, payload: dict, refs: list[dict],
                  sources: dict, by_position: dict) -> list[dict]:
    reading = {}
    for ref in refs:
        phase, _, seq = address(ref)
        for nearby in (seq - 1, seq, seq + 1):
            segment = by_position.get((phase, nearby))
            if segment is not None:
                reading[address(segment)] = segment
    full = sorted(reading.values(), key=order)
    if runtime.fits(prompt, {**payload, 'segments': _llm_segments(full)}, DraftOutput):
        return full

    spans = defaultdict(list)
    for ref in refs:
        key = address(ref)
        text = sources[key]['text']
        start = text.index(ref['quote'])
        spans[key].append((max(0, start - 64), min(len(text), start + len(ref['quote']) + 64)))
    narrow = []
    for segment in full:
        key = address(segment)
        text = segment['text']
        bounds = sorted(spans.get(key) or [(0, min(len(text), 64))])
        union: list[tuple[int, int]] = []
        for start, end in bounds:
            if union and start <= union[-1][1]:
                first, last = union.pop()
                union.append((first, max(last, end)))
            else:
                union.append((start, end))
        narrow.extend({**segment, 'text': text[start:end], 'source_start': start, 'source_end': end}
                      for start, end in union)
    if runtime.fits(prompt, {**payload, 'segments': _llm_segments(narrow)}, DraftOutput):
        return narrow
    raise _context_limit()


def _issue(code: str, ref: dict, *, detail: str, kind: str | None = None) -> dict:
    phase, ident, seq = address(ref)
    return {'code': code, 'phase': phase, 'segment_id': ident, 'seq': seq, 'detail': detail, 'kind': kind}


def _draft_topic(runtime, key: str, rule: dict | None, candidates: list[dict], required: list[dict],
                 sources: dict, by_position: dict, *, problems: list[dict] | None = None,
                 prior_questions: list[dict] | None = None, final_review: dict | None = None) -> dict:
    prior_questions = prior_questions or []
    supplement = any(cite['phase'] == 'supplement' for cite in required)
    refs = [*required, *(cite for item in candidates for cite in item['evidence'])]
    payload = {'rule': rule, 'candidates': candidates, 'coverage_evidence': required, 'supplement_required': supplement}
    if problems is not None:
        locations = {address(problem): problem for problem in problems}
        payload['locations'] = [dict(phase=phase, segment_id=ident, seq=seq) for phase, ident, seq in locations]
        payload['problems'] = problems
        payload['prior_questions'] = prior_questions
        refs = [ref for ref in refs if address(ref) in locations]
        located = {address(ref) for ref in refs}
        for location in locations:
            if location not in located:
                seg = sources[location]
                refs.append({**seg, 'quote': seg['text'].lstrip()[:64]})
    if not refs or (problems is None and not supplement and not any(ref['phase'] == 'main' for ref in refs)):
        return {'blocks': [], 'issues': [], 'dropped_optional': []}

    prompt = REPAIR_PROMPT if problems is not None else DRAFT_PROMPT
    if final_review is not None:
        payload['final_review'] = final_review
        prompt += ('\n以 final_review 为当前判断。主会旧依据已撤销或有补录来源竞争时（main_source_disputed），'
                   '主会仅记录实际发言。该主会和引用终审依据的主会正文/轮次须逐字呈现完整原段或该条终审引文。'
                   '补录只取对应的终审引文。每项单独成段，不得借同段其他事项、风险名称或补录事实推断主会结论。')
    reading = _source_reads(runtime, prompt, payload, refs, sources, by_position)
    payload['segments'] = _llm_segments(reading)
    try:
        output = _call_minutes(runtime, key, prompt, payload, DraftOutput)
    except Exception as exc:
        if not isinstance(exc, ValidationError) and getattr(exc, 'code', None) != 'MODEL_INVALID_OUTPUT':
            raise
        sites = {address(ref): ref for ref in refs if ref['phase'] == 'main' or supplement}
        issues = [_issue('MODEL_INVALID_OUTPUT', ref, detail='纪要块响应结构非法') for ref in sites.values()]
        return {'blocks': [], 'issues': issues, 'dropped_optional': []}
    carried = [ref for turn in prior_questions for ref in turn['evidence']]
    presented = Presented(reading, sources, carried_questions=carried)
    questions = carried + [ref for item in candidates if item['kind'] == 'question' for ref in item['evidence']]
    question_sites = {address(problem) for problem in problems or [] if problem['kind'] == 'question'}
    valid, issues, dropped = [], [], []
    for block in output.blocks:
        if block.phase == 'supplement' and not supplement:
            continue
        try:
            public = public_block(block, presented)
            if final_review is not None:
                public = align_block(public, literal=final_review['main_source_disputed'] or block.phase == 'supplement',
                                     anchors=required, sources=sources, title=rule['name'])
            if block.phase == 'supplement' and not any(
                ref['phase'] == 'supplement' and _covers_anchor([public], questions, ref) for ref in required
            ):
                continue
            if problems is not None and not any(address(ref) in locations for ref in public['evidence']):
                continue
            if public.get('source_mode') == 'dialogue':
                unsupported = [ref for ref in public['turns'][0]['evidence']
                               if address(ref) not in question_sites and not covers(questions, ref)
                               and not any(covers([ref], question) for question in questions)]
                if unsupported:
                    issues.extend(_issue('INVALID_EVIDENCE', ref, detail='真实问句缺少提问候选支持') for ref in unsupported)
                    continue
            valid.append(public)
        except ValueError as exc:
            code = getattr(exc, 'code', 'MODEL_INVALID_OUTPUT')
            proposal = [{**cite.model_dump(), 'segment_id': cite.segment_id or presented.by_pos.get((cite.phase, cite.seq), '')}
                        for cite in (block.evidence or [cite for turn in block.turns or [] for cite in turn.evidence])]
            location = next((ref for ref in proposal if address(ref) in presented.parts and ref['phase'] == block.phase),
                            next((ref for ref in refs if ref['phase'] == block.phase), refs[0]))
            optional = block.kind == 'case' or (block.kind == 'qa' and block.source_mode == 'summarized')
            if optional:
                dropped.append({'code': code, 'kind': block.kind})
            else:
                issues.append(_issue(code, location, detail='纪要块证据或结构非法', kind=block.kind))
    return {'blocks': valid, 'issues': issues, 'dropped_optional': dropped}


def _fact_evidence(block: dict) -> list[dict]:
    if block.get('_verified_question') or block.get('_verified_anchor'):
        return []
    if 'text' in block and '_prose_evidence' not in block:
        return block['evidence']
    return block.get('_prose_evidence', []) + [
        ref for turn in block['turns'] if turn['role'] == 'answer' for ref in turn['evidence']]


def _question_evidence(blocks: list[dict]) -> list[dict]:
    refs = []
    for block in blocks:
        if block.get('source_mode') == 'dialogue':
            refs.extend(block['turns'][0]['evidence'])
        elif block.get('_verified_question'):
            refs.extend(block['evidence'])
    return refs


def _covers_anchor(blocks: list[dict], scanned_questions: list[dict], ref: dict) -> bool:
    if any(covers(_fact_evidence(block), ref) or
           (block.get('_verified_anchor') and ref in block['evidence']) for block in blocks):
        return True
    return covers(scanned_questions, ref) and covers(_question_evidence(blocks), ref)


def _scanned_questions(candidates: list[dict]) -> list[dict]:
    return [ref for candidate in candidates if candidate['kind'] == 'question' for ref in candidate['evidence']]


def _validate_topics(topics: list[dict], items: list[tuple[dict | None, list[dict], list[dict]]]) -> list[dict]:
    issues = []
    for index, (topic, (_, candidates, required)) in enumerate(zip(topics, items)):
        blocks = topic['blocks']
        facts = [ref for block in blocks for ref in _fact_evidence(block)]
        missing = [ref for ref in required if not _covers_anchor(blocks, _scanned_questions(candidates), ref)]
        if missing:
            issues.extend({**_issue('INVALID_EVIDENCE', ref, detail='缺少终审关键原文的正式纪要内容'), 'topic': index}
                          for ref in missing)
        dialogue_questions = _question_evidence(blocks)
        for candidate in candidates:
            kind = candidate['kind']
            if kind not in ('question', 'answer', 'correction', 'counterevidence'):
                continue
            represented = dialogue_questions if kind == 'question' else facts
            for ref in candidate['evidence']:
                if ref['phase'] == 'main' and not covers(represented, ref):
                    issues.append({**_issue('INVALID_EVIDENCE', ref, detail=f'缺少主会发言（{kind}）',
                                            kind='question' if kind == 'question' else None), 'topic': index})
        issues.extend({**problem, 'topic': index} for problem in topic['issues'])
    return issues


def _unique_span(text: str, quote: str) -> tuple[int, int] | None:
    start = text.find(quote)
    if start < 0 or text.find(quote, start + 1) >= 0:
        return None
    return start, start + len(quote)


def _can_excerpt_with_questions(ref: dict, questions: list[dict], sources: dict) -> bool:
    text = sources[address(ref)]['text']
    span = _unique_span(text, ref['quote'])
    if span is None:
        return False
    for question in questions:
        question_span = _unique_span(text, question['quote'])
        if question_span is None:
            return False
        overlaps = span[0] < question_span[1] and question_span[0] < span[1]
        if overlaps and not (span[0] <= question_span[0] and question_span[1] <= span[1]):
            return False
    return True


def _extract_verified(topic: dict, candidates: list[dict], required: list[dict], sources: dict, *,
                      contested_main: bool = False, align_final_evidence: bool = False) -> dict:
    """Use literal excerpts if bounded repair still cannot render verified speech."""
    blocks = list(topic['blocks'])
    questions = _scanned_questions(candidates)
    missing = [ref for ref in required if not _covers_anchor(blocks, questions, ref)]
    for candidate in candidates:
        kind = candidate['kind']
        represented = _question_evidence(blocks) if kind == 'question' else [
            ref for block in blocks for ref in _fact_evidence(block)]
        for ref in candidate['evidence']:
            if covers(represented, ref):
                continue
            supports_anchor = any(covers([ref], anchor) for anchor in missing)
            main_speech = ref['phase'] == 'main' and kind != 'case'
            if not supports_anchor and not main_speech:
                continue
            if contested_main and main_speech:
                ref = {**ref, 'quote': sources[address(ref)]['text']}
            excerpts = ([anchor for anchor in missing if covers([ref], anchor)]
                        if contested_main and ref['phase'] == 'supplement' else [ref])
            for excerpt in excerpts:
                cite = normalize_evidence(excerpt, sources)
                label = '提问原文：' if kind == 'question' else '原文摘录：'
                block = {'kind': 'paragraph', 'text': label + cite['quote'], 'evidence': [cite]}
                if kind == 'question':
                    block['_verified_question'] = True
                if block not in blocks:
                    blocks.append(block)
    for ref in missing:
        if _covers_anchor(blocks, questions, ref) or (ref['phase'] != 'main' and not align_final_evidence):
            continue
        nearby_questions = [question for question in questions if address(question) == address(ref)]
        if nearby_questions and (not align_final_evidence or not _can_excerpt_with_questions(ref, nearby_questions, sources)):
            continue
        cite = normalize_evidence(ref, sources)
        blocks.append({'kind': 'paragraph', 'text': '原文摘录：' + cite['quote'],
                       'evidence': [cite], '_verified_anchor': True})
    if not blocks:
        return topic
    draft_errors = {'纪要块响应结构非法', '纪要块证据或结构非法', '真实问句缺少提问候选支持'}
    resolved_blocks = [block for block in blocks if not block.get('_verified_anchor')]
    return {**topic, 'blocks': blocks, 'issues': [
        p for p in topic['issues'] if p['detail'] not in draft_errors and not _resolves(p, resolved_blocks)
    ]}


def _merge_dialogues(blocks: list[dict]) -> list[dict]:
    merged = []
    at_question = {}
    for block in blocks:
        if block.get('source_mode') != 'dialogue':
            merged.append(block)
            continue
        question, *answers = block['turns']
        key = frozenset(quote_key(ref) for ref in question['evidence'])
        if key not in at_question:
            at_question[key] = len(merged)
            merged.append(block)
            continue
        index = at_question[key]
        previous = merged[index]
        turns = {tuple(quote_key(ref) for ref in turn['evidence']): turn for turn in previous['turns'][1:]}
        for answer in answers:
            turns.setdefault(tuple(quote_key(ref) for ref in answer['evidence']), answer)
        cites = {quote_key(ref): ref for ref in previous['evidence'] + block['evidence']}
        merged[index] = {**previous, 'evidence': sorted(cites.values(), key=order),
                         'turns': [previous['turns'][0], *sorted(turns.values(), key=lambda turn: order(turn['evidence'][0]))]}
    return merged


def _assemble(items: list[tuple[dict | None, list[dict], list[dict]]], topics: list[dict], phase: str):
    grouped = {rule['sopStage']: [] for rule, _, _ in items if rule is not None}
    for (rule, _, _), topic in zip(items, topics):
        if rule is None and phase == 'supplement':
            continue
        stage = rule['sopStage'] if rule is not None else _OTHER
        blocks = [{key: value for key, value in block.items() if key not in ('_verified_question', '_verified_anchor', '_prose_evidence')}
                  for block in topic['blocks'] if block['evidence'][0]['phase'] == phase]
        unique = []
        for block in sorted(blocks, key=lambda block: order(block['evidence'][0])):
            if block not in unique:
                unique.append(block)
        if unique:
            grouped.setdefault(stage, []).append({'rule_id': rule['id'] if rule is not None else None,
                                                  'topic': rule['name'] if rule is not None else _OTHER,
                                                  'blocks': unique})
    return [{'sop_stage': stage, 'topics': stage_topics} for stage, stage_topics in grouped.items() if stage_topics]


def _resolves(problem: dict, blocks: list[dict]) -> bool:
    kind = problem['kind']
    for block in blocks:
        if kind == 'question':
            if block.get('source_mode') != 'dialogue':
                continue
            refs = block['turns'][0]['evidence']
        elif kind is None or kind == block['kind']:
            refs = block['evidence']
        else:
            continue
        if any(address(ref) == address(problem) for ref in refs):
            return True
    return False


def generate(*, runtime, rules: list[dict], segments: list[dict], meeting_info: dict,
             main_baseline: dict, final_coverage: dict, align_final_evidence: bool = False,
             retry_generation: int = 0) -> dict:
    """Generate a V0.7 MinutesDocument from locked data and an independent final review."""
    try:
        MeetingInfo.model_validate(meeting_info)
        if not rules or len({rule['id'] for rule in rules}) != len(rules):
            raise ValueError
    except (ValidationError, ValueError, TypeError, KeyError):
        raise MinutesError('INVALID_MINUTES_INPUT', 'Invalid meeting metadata or rule snapshot') from None
    supplement_used = meeting_info['supplement_used']
    sources, through = locked_sources(segments, supplement_used)
    required = review_anchors(rules, sources, through, main_baseline=main_baseline,
                              final_coverage=final_coverage, supplement_used=supplement_used)

    base_prefix = 'minutes/v08/aligned-4' if align_final_evidence else _PREFIX
    prefix = f'{base_prefix}/rerun/{retry_generation}' if retry_generation else base_prefix
    document_key = f'{base_prefix}/verified/document'
    contexts = final_contexts(main_baseline, final_coverage) if align_final_evidence else {}
    parallel_limit = _parallel_limit(runtime)

    def review_for(rule):
        return contexts.get(rule['id']) if rule else None

    speakers = {}
    inputs = []
    for original in segments:
        speaker = original['speaker_id']
        opaque = speakers.setdefault(speaker, len(speakers) + 1) if speaker is not None else None
        inputs.append({key: original[key] for key in ('phase', 'segment_id', 'seq', 'text')} | {'speaker_ref': opaque})
    by_position = {(seg['phase'], seg['seq']): seg for seg in inputs}

    def load(key: str):
        return runtime.memo(key, _missing_work)

    def scan(_state: _State):
        key = f'{prefix}/scanned'

        def compute():
            all_candidates, problems, dropped = [], {}, 0
            scan_repair_used = False
            if inputs:
                plans = _scan_plan(runtime, rules, inputs)
                items = []
                for group, (batch, include_other, windows) in enumerate(plans):
                    _verify_scan_ranges(windows, sources)
                    chunks = [batch[offset:offset + _SCAN_RULE_CHUNK]
                              for offset in range(0, len(batch), _SCAN_RULE_CHUNK)] or [[]]
                    for index, window in enumerate(windows):
                        for chunk, rules_chunk in enumerate(chunks):
                            items.append((group, index, chunk, rules_chunk, include_other and chunk == 0, window))

                def run(item):
                    group, index, chunk, batch, include_other, window = item
                    window_key = f'{prefix}/scan/{group}/{index}/{chunk}'
                    verified_key = f'{base_prefix}/verified/scan/{group}/{index}/{chunk}'
                    return runtime.memo(window_key, lambda: runtime.memo(
                        verified_key, lambda: _scan_window(
                            runtime, window_key, batch, include_other, window, sources,
                            collect_repairs=align_final_evidence),
                        cache_if=lambda result: not result['rejected']))

                # Run every scan batch concurrently, then run at most one bounded post-scan repair pass.
                results = ordered_parallel(items, run, limit=parallel_limit)
                for item, result in zip(items, results):
                    group, index, chunk, batch, include_other, window = item
                    candidates = list(result['candidates'])
                    targets = dict(result['targets'])
                    fixed = {}
                    if align_final_evidence and not scan_repair_used and targets:
                        repair_key = f'{prefix}/scan-repair/{group}/{index}/{chunk}'
                        positions = {tuple(pos) for pos in result['target_positions']}
                        reread = runtime.memo(repair_key, lambda: _reread_scan(
                            runtime, repair_key, window, batch, include_other, targets, positions, sources))
                        if reread is not None:
                            fixed = reread
                            scan_repair_used = True
                            candidates.extend(fixed.values())
                    all_candidates.extend(candidates)
                    remaining_rejected = []
                    for identity, issues in result['rejected']:
                        if identity not in fixed:
                            remaining_rejected.append([identity, issues])
                            for problem in issues:
                                position = (problem['rule_id'], address(problem), problem['kind'])
                                problems.setdefault(position, problem)
                    if align_final_evidence and fixed and not remaining_rejected:
                        verified_key = f'{base_prefix}/verified/scan/{group}/{index}/{chunk}'
                        clean_result = {
                            'candidates': candidates,
                            'rejected': [],
                            'targets': {},
                            'target_positions': [],
                            'dropped_optional_evidence': result['dropped_optional_evidence'],
                        }
                        runtime.memo(verified_key, lambda clean=clean_result: clean)
                    dropped += result['dropped_optional_evidence']
            result = {'candidates': all_candidates, 'issues': list(problems.values()), 'dropped_optional_evidence': dropped}
            if align_final_evidence:
                result['scan_repair_used'] = scan_repair_used
            return result

        scanned = runtime.memo(key, compute)
        if align_final_evidence:
            return {'scan_ref': key, 'repair_round': int(scanned['scan_repair_used'])}
        return {'scan_ref': key}

    def topics_for(state: _State):
        candidates = _merge_candidates(load(state['scan_ref'])['candidates'])
        return [(rule, candidates.get(rule['id'], []), required.get(rule['id'], [])) for rule in rules] + [
            (None, candidates.get(None, []), [])]

    def verified_topic_key(state, index, item):
        rule, candidates, refs = item
        ident = rule['id'] if rule is not None else None
        problems = [problem for problem in load(state['scan_ref'])['issues'] if problem['rule_id'] == ident]
        dependencies = json.dumps([rule, candidates, refs, review_for(rule), problems], sort_keys=True, ensure_ascii=False)
        return f'{base_prefix}/verified/topic/{index}/{sha256(dependencies.encode()).hexdigest()}'

    def verify_topics(state, topics, items):
        issues = _validate_topics(topics, items)
        affected = {problem['topic'] for problem in issues}
        for index, (topic, item) in enumerate(zip(topics, items)):
            if index not in affected:
                runtime.memo(verified_topic_key(state, index, item), lambda: topic)
        return issues

    def draft(state: _State):
        key = f'{prefix}/drafted'

        def compute():
            scan_issues = defaultdict(list)
            for problem in load(state['scan_ref'])['issues']:
                scan_issues[problem['rule_id']].append({key: val for key, val in problem.items() if key != 'rule_id'})
            items = list(enumerate(topics_for(state)))

            def run(item):
                index, (rule, candidates, refs) = item
                ident = rule['id'] if rule is not None else None
                if not candidates and not refs and not scan_issues[ident]:
                    return {'blocks': [], 'issues': [], 'dropped_optional': []}
                work = f'{prefix}/draft/{index}'
                required_positions = {address(ref) for ref in refs}

                def compute_topic():
                    topic = _draft_topic(runtime, work, rule, candidates, refs, sources, by_position,
                                         final_review=review_for(rule))
                    return {**topic, 'issues': topic['issues'] + [problem for problem in scan_issues[ident]
                            if (problem['phase'] == 'main' or address(problem) in required_positions)
                            and not _resolves(problem, topic['blocks'])]}

                verified_key = verified_topic_key(state, index, (rule, candidates, refs))
                return runtime.memo(work, lambda: runtime.memo(
                    verified_key, compute_topic,
                    cache_if=lambda result: not _validate_topics([result], [(rule, candidates, refs)])))

            return {'topics': ordered_parallel(items, run, limit=parallel_limit), 'tried': []}

        runtime.memo(key, compute)
        return {'draft_ref': key}

    def check(state: _State):
        key = f"{prefix}/checked/{state['repair_round']}"
        bundle = load(state['draft_ref'])
        issues = runtime.memo(key, lambda: verify_topics(state, bundle['topics'], topics_for(state)))
        return {'check_ref': key, 'remaining': len(issues)}

    def repair(state: _State):
        round_no = state['repair_round'] + 1
        key = f'{prefix}/repaired/{round_no}'

        def compute():
            bundle = load(state['draft_ref'])
            items = topics_for(state)
            tried = {tuple(item) for item in bundle['tried']}
            places = {}
            for issue in load(state['check_ref']):
                places.setdefault((issue['topic'], *address(issue)), []).append(issue)
            targets = sorted(places, key=lambda loc: (loc in tried, places[loc][0]['detail'].startswith('纪要块')))
            selected = targets[:_LOCATIONS]
            by_topic = defaultdict(list)
            for location in selected:
                by_topic[location[0]].extend(places[location])
            updated = list(bundle['topics'])
            for index, problems in by_topic.items():
                rule, candidates, refs = items[index]
                locations = {address(problem) for problem in problems}
                focused = [item for item in candidates if any(address(cite) in locations for cite in item['evidence'])]
                phases = {phase for phase, _, _ in locations}
                previous = updated[index]
                questions = [block['turns'][0] for block in previous['blocks']
                             if block.get('source_mode') == 'dialogue' and block['evidence'][0]['phase'] in phases]
                work = f'{prefix}/repair/{round_no}/{index}'
                fixed = runtime.memo(work, lambda: _draft_topic(
                    runtime, work, rule, focused, refs, sources, by_position, problems=problems,
                    prior_questions=questions, final_review=review_for(rule)))
                updated[index] = {
                    'blocks': _merge_dialogues(previous['blocks'] + fixed['blocks']),
                    'issues': [problem for problem in previous['issues'] if not _resolves(problem, fixed['blocks'])]
                               + fixed['issues'],
                    'dropped_optional': previous['dropped_optional'] + fixed['dropped_optional'],
                }
            return {'topics': updated, 'tried': [*bundle['tried'], *[list(location) for location in selected]]}

        runtime.memo(key, compute)
        return {'draft_ref': key, 'repair_round': round_no}

    def route(state: _State):
        if not state['remaining']:
            return 'assemble'
        return 'repair' if state['repair_round'] < _ROUNDS else 'extract'

    def extract(state: _State):
        key = f'{prefix}/extracted-3' if align_final_evidence else f'{prefix}/extracted'

        def compute():
            bundle = load(state['draft_ref'])
            affected = {problem['topic'] for problem in load(state['check_ref'])}
            items = topics_for(state)
            topics = [_extract_verified(topic, candidates, refs, sources,
                                        contested_main=(review_for(rule) or {}).get('main_source_disputed', False),
                                        align_final_evidence=align_final_evidence)
                      if index in affected else topic
                      for index, (topic, (rule, candidates, refs)) in enumerate(zip(bundle['topics'], items))]
            return {**bundle, 'topics': topics, 'remaining_issues': verify_topics(state, topics, items)}

        issues = runtime.memo(key, compute)['remaining_issues']
        if issues:
            code = 'INVALID_EVIDENCE' if any(p['code'] == 'INVALID_EVIDENCE' for p in issues) else 'MODEL_INVALID_OUTPUT'
            raise MinutesError(code, 'Required minutes evidence or structure is invalid after bounded repair', retryable=True)
        return {'draft_ref': key}

    def assemble(state: _State):
        key = f'{prefix}/document'

        def compute():
            topics = load(state['draft_ref'])['topics']
            items = topics_for(state)
            return {
                'title': f"{meeting_info['flight_no']} 航前协作会议纪要",
                'generated_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
                'meeting_info': dict(meeting_info),
                'sections': _assemble(items, topics, 'main'),
                'supplement_sections': _assemble(items, topics, 'supplement'),
            }

        runtime.memo(key, lambda: runtime.memo(document_key, compute))
        return {'result_ref': key}

    graph = StateGraph(_State)
    graph.add_node('scan', scan)
    graph.add_node('draft', draft)
    graph.add_node('check', check)
    graph.add_node('repair', repair)
    graph.add_node('extract', extract)
    graph.add_node('assemble', assemble)
    graph.add_edge(START, 'scan')
    graph.add_edge('scan', 'draft')
    graph.add_edge('draft', 'check')
    graph.add_conditional_edges('check', route, ['assemble', 'repair', 'extract'])
    graph.add_edge('repair', 'check')
    graph.add_edge('extract', 'assemble')
    graph.add_edge('assemble', END)

    def build_document():
        completed = runtime.run_graph(prefix, graph, {'repair_round': 0})
        return load(completed['result_ref'])

    return runtime.memo(document_key, build_document)
