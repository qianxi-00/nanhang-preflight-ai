from datetime import datetime, timezone
from hashlib import sha256
import inspect
import json
import logging
from typing import TypedDict

from preflight_ai.platform.sop_v07_runtime import END, START, StateGraph
from pydantic import ValidationError

from preflight_ai.contracts.sop_v07 import MeetingInfo
from preflight_ai.modules.sop_review.v07_windows import WindowBudgetError, transcript_windows
from preflight_ai.platform.parallel import ordered_parallel
from preflight_ai.platform.retry import RetryPolicy, compute_backoff, sleep_with_cancel
from preflight_ai.platform.sop_v07_model import ExecutionError

from ._v07_content import (
    DRAFT_PROMPT,
    DRAFT_RETRY_PROMPT,
    ROUTE_PROMPT,
    ROUTE_RETRY_PROMPT,
    DraftOutput,
    MinutesError,
    Presented,
    RouteOutput,
    address,
    build_draft_prompt,
    build_draft_retry_prompt,
    build_route_prompt,
    build_route_retry_prompt,
    order,
    public_block,
)
from ._v07_coverage import (
    covered_rule_ids,
    final_contexts,
    locked_sources,
    review_anchors,
    supplement_rule_ids,
)

log = logging.getLogger(__name__)
_PREFIX = 'minutes/v09'
_OTHER = '其他会议事项'
_MINUTES_RETRY_POLICY = RetryPolicy(
    max_retries=3,
    base_delay=0.5,
    max_delay=2.0,
    min_remaining_seconds=2.0,
)


def _minutes_retry_backoff(runtime, attempt: int) -> bool:
    """Bounded backoff before route/draft validation retries; skips cleanly on bare test doubles."""
    remaining_fn = getattr(runtime, 'remaining', None)
    cancel_event = getattr(runtime, 'cancel_event', None)
    if not callable(remaining_fn) and cancel_event is None:
        return True
    rem = None
    if callable(remaining_fn):
        try:
            rem = float(remaining_fn())
        except ExecutionError:
            return False
        if rem < _MINUTES_RETRY_POLICY.min_remaining_seconds:
            return False
    delay = compute_backoff(attempt, policy=_MINUTES_RETRY_POLICY, remaining=rem)
    if sleep_with_cancel(delay, cancel_event):
        if callable(remaining_fn):
            remaining_fn()
        return False
    return True


class _State(TypedDict, total=False):
    route_ref: str
    draft_ref: str
    result_ref: str


def _context_limit() -> MinutesError:
    return MinutesError('MODEL_CONTEXT_LIMIT', 'Minutes cannot read all required sources within the configured context')


def _missing_work():
    raise MinutesError('MINUTES_WORK_MISSING', 'A minutes work reference is unavailable')


def _parallel_limit(runtime) -> int:
    slots = getattr(runtime, 'slots', None)
    return getattr(slots, 'per_meeting', 6) or 6


def _call_minutes(runtime, key: str, prompt: str, payload: dict, schema, *, capability: str = 'minutes_compose'):
    try:
        params = inspect.signature(runtime.call).parameters
        supports = 'capability' in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        supports = False
    if supports:
        return runtime.call(key, prompt, payload, schema, capability=capability)
    return runtime.call(key, prompt, payload, schema)


def _llm_segments(window: list[dict]) -> list[dict]:
    return [{k: part[k] for k in ('phase', 'segment_id', 'seq', 'text', 'speaker_ref') if k in part} for part in window]


def _compact_rule(rule: dict) -> dict:
    keys = ('id', 'name', 'sopStage', 'itemCategory', 'riskLevel', 'coverageMode', 'recognitionPoints')
    compacted = {k: rule[k] for k in keys if k in rule}
    prompt = rule.get('recognitionPrompt')
    if isinstance(prompt, str) and prompt.strip():
        compacted['recognitionPrompt'] = prompt.strip()
    return compacted


def _window_anchors(rules: list[dict], required: dict[str, list[dict]], window: list[dict]) -> list[dict]:
    positions = {(part['phase'], part['seq']) for part in window}
    anchors = []
    for rule in rules:
        ident = rule['id']
        refs = required.get(ident, [])
        main_seqs = sorted({ref['seq'] for ref in refs if ref['phase'] == 'main' and ('main', ref['seq']) in positions})
        supp_seqs = sorted({ref['seq'] for ref in refs if ref['phase'] == 'supplement' and ('supplement', ref['seq']) in positions})
        if main_seqs or supp_seqs:
            anchors.append({'rule_id': ident, 'main_seqs': main_seqs, 'supplement_seqs': supp_seqs})
    return anchors


def _route_payload(rules: list[dict], include_other: bool, required: dict[str, list[dict]], window: list[dict]) -> dict:
    # Keep stable segments before rules to preserve upstream KV Prefix Cache across rule batches.
    return {
        'operation': 'minutes_route',
        'segments': _llm_segments(window),
        'rules': rules,
        'include_other': include_other,
        'coverage_anchors': _window_anchors(rules, required, window),
    }


def _route_plan(runtime, rules: list[dict], segments: list[dict], required: dict[str, list[dict]], *,
                include_other: bool = True, route_prompt: str = ROUTE_PROMPT):
    prompt = route_prompt if include_other else (
        route_prompt + '\n本次 include_other=false：严禁返回 rule_id=null，仅路由所给 rules[*].id。'
    )
    fits = lambda window: runtime.fits(prompt, _route_payload(rules, include_other, required, window), RouteOutput)
    if fits(segments):
        return [(rules, include_other, [segments])]
    if fits([]):
        try:
            return [(rules, include_other, transcript_windows(segments, fits))]
        except WindowBudgetError:
            pass
    if len(rules) > 1:
        middle = len(rules) // 2
        return (
            _route_plan(runtime, rules[:middle], segments, required, include_other=include_other, route_prompt=route_prompt)
            + _route_plan(runtime, rules[middle:], segments, required, include_other=False, route_prompt=route_prompt)
        )
    if rules and include_other:
        return (
            _route_plan(runtime, rules, segments, required, include_other=False, route_prompt=route_prompt)
            + _route_plan(runtime, [], segments, required, include_other=True, route_prompt=route_prompt)
        )
    raise _context_limit()


def _verify_route_windows(windows: list[list[dict]], sources: dict) -> None:
    if len(windows) == 1 and all('source_start' not in part for part in windows[0]):
        seen = {address(part): part['text'] for part in windows[0]}
        if set(seen) != set(sources) or any(sources[key]['text'] != text for key, text in seen.items()):
            raise _context_limit()
        return
    covered_to = dict.fromkeys(sources, 0)
    previous = []
    for window in windows:
        if previous and (len(window) < 3 or previous[-2:] != window[:2]):
            raise _context_limit()
        for part in window[(2 if previous else 0):]:
            key = address(part)
            start = part.get('source_start', 0)
            end = part.get('source_end', len(part['text']))
            if (key not in sources or start < 0 or start > covered_to[key] or end <= covered_to[key]
                    or end > len(sources[key]['text']) or sources[key]['text'][start:end] != part['text']):
                raise _context_limit()
            covered_to[key] = end
        previous = window
    if any(end != len(sources[key]['text']) for key, end in covered_to.items()):
        raise _context_limit()


def _valid_seqs(segments: list[dict]) -> dict[str, list[int]]:
    return {
        'main': sorted({seg['seq'] for seg in segments if seg['phase'] == 'main'}),
        'supplement': sorted({seg['seq'] for seg in segments if seg['phase'] == 'supplement'}),
    }


def _missing_required_anchors(valid: list[dict], required: list[dict]) -> list[dict]:
    cited = {address(cite) for blk in valid for cite in blk['evidence']}
    return [
        {'phase': anchor['phase'], 'seq': anchor['seq']}
        for anchor in required
        if address(anchor) not in cited
    ]


def _validate_route_output(output: RouteOutput, allowed: set[str | None], include_other: bool,
                           valid_main: set[int], valid_supp: set[int], *,
                           ignored_rule_ids: set[str] | frozenset[str] = frozenset(),
                           salvage_invalid_seqs: bool = False) -> tuple[list[dict], list[tuple[str, str]]]:
    cleaned = []
    errors: list[tuple[str, str]] = []
    for entry in output.routes:
        if entry.rule_id is None and not include_other:
            continue
        if entry.rule_id in ignored_rule_ids:
            continue
        if entry.rule_id not in allowed:
            errors.append(('MODEL_INVALID_OUTPUT', '存在未知或越界 rule_id（仅允许输入 rules[*].id）'))
            continue
        good_main = [seq for seq in entry.main_seqs if seq in valid_main]
        bad_main = [seq for seq in entry.main_seqs if seq not in valid_main]
        supp_seqs = [] if entry.rule_id is None else list(entry.supplement_seqs)
        good_supp = [seq for seq in supp_seqs if seq in valid_supp]
        bad_supp = [seq for seq in supp_seqs if seq not in valid_supp]
        if bad_main or bad_supp:
            if salvage_invalid_seqs and (good_main or good_supp):
                log.warning(
                    'minutes_route_salvaged_seqs rule_id=%s dropped_main=%s dropped_supp=%s',
                    entry.rule_id, bad_main, bad_supp,
                )
            else:
                if bad_main:
                    errors.append(('INVALID_EVIDENCE', f'rule_id={entry.rule_id!r} 包含不存在的主会段号: {bad_main}'))
                if bad_supp:
                    errors.append(('INVALID_EVIDENCE', f'rule_id={entry.rule_id!r} 包含不存在的补录段号: {bad_supp}'))
                continue
        main_unique = sorted(set(good_main))
        supp_unique = sorted(set(good_supp))
        if main_unique or supp_unique:
            cleaned.append({
                'rule_id': entry.rule_id,
                'main_seqs': main_unique,
                'supplement_seqs': supp_unique,
                'notes': (entry.notes or '').strip()[:200],
            })
    return cleaned, errors


def _route_window(runtime, work_key: str, rules: list[dict], include_other: bool,
                  window: list[dict], required: dict[str, list[dict]], *,
                  ignored_rule_ids: set[str] | frozenset[str] = frozenset(),
                  route_prompt: str = ROUTE_PROMPT,
                  route_retry_prompt: str = ROUTE_RETRY_PROMPT) -> dict:
    payload = _route_payload(rules, include_other, required, window)
    prompt = route_prompt if include_other else (
        route_prompt + '\n本次 include_other=false：严禁返回 rule_id=null，仅路由所给 rules[*].id。'
    )
    if not runtime.fits(prompt, payload, RouteOutput):
        raise _context_limit()
    allowed: set[str | None] = {rule['id'] for rule in rules}
    if include_other:
        allowed.add(None)
    valid_main = {part['seq'] for part in window if part['phase'] == 'main'}
    valid_supp = {part['seq'] for part in window if part['phase'] == 'supplement'}

    def attempt(call_key: str, call_prompt: str, call_payload: dict, *,
                salvage_invalid_seqs: bool = False) -> tuple[list[dict], list[tuple[str, str]]]:
        try:
            output = _call_minutes(runtime, call_key, call_prompt, call_payload, RouteOutput, capability='minutes_route')
        except Exception as exc:
            err_code = getattr(exc, 'code', None)
            if not isinstance(exc, ValidationError) and err_code not in ('MODEL_INVALID_OUTPUT', 'MODEL_OUTPUT_LIMIT'):
                raise
            log.warning('minutes_route_invalid_output work_key=%s error_type=%s code=%s',
                        call_key, type(exc).__name__, err_code)
            if err_code == 'MODEL_OUTPUT_LIMIT':
                return [], [('MODEL_OUTPUT_LIMIT', '模型输出超长被截断，请精简 notes 并严格只输出必要路由条目')]
            return [], [('MODEL_INVALID_OUTPUT', '模型输出不符合 RouteOutput JSON 结构规范')]
        return _validate_route_output(
            output, allowed, include_other, valid_main, valid_supp,
            ignored_rule_ids=ignored_rule_ids, salvage_invalid_seqs=salvage_invalid_seqs,
        )

    cleaned, errors = attempt(work_key, prompt, payload, salvage_invalid_seqs=False)
    if not errors:
        return {'routes': cleaned}

    retry_prompt = route_retry_prompt if include_other else (
        route_retry_prompt + '\n本次 include_other=false：严禁返回 rule_id=null，仅路由所给 rules[*].id。'
    )
    retry_keys = (f'{work_key}/retry', f'{work_key}/retry:2', f'{work_key}/retry:3')
    for retry_idx, current_retry_key in enumerate(retry_keys):
        retry_payload = {
            **payload,
            'validation_errors': [msg for _, msg in errors],
            'valid_seqs': {'main': sorted(valid_main), 'supplement': sorted(valid_supp)},
        }
        if not runtime.fits(retry_prompt, retry_payload, RouteOutput):
            retry_payload = {**payload, 'validation_errors': [msg for _, msg in errors[:3]]}
        if not runtime.fits(retry_prompt, retry_payload, RouteOutput):
            break
        if not _minutes_retry_backoff(runtime, retry_idx):
            break
        is_final_retry = retry_idx == len(retry_keys) - 1
        cleaned, errors = attempt(
            current_retry_key, retry_prompt, retry_payload, salvage_invalid_seqs=is_final_retry,
        )
        if not errors:
            return {'routes': cleaned}

    if any(c == 'INVALID_EVIDENCE' for c, _ in errors):
        code = 'INVALID_EVIDENCE'
    elif any(c == 'MODEL_OUTPUT_LIMIT' for c, _ in errors):
        code = 'MODEL_OUTPUT_LIMIT'
    else:
        code = 'MODEL_INVALID_OUTPUT'
    raise MinutesError(code, f'议题路由校验失败：{"; ".join(msg for _, msg in errors[:3])}', retryable=True)


def _scope_required(win_segments: list[dict], required: list[dict]) -> list[dict]:
    win_keys = {address(seg) for seg in win_segments}
    return [ref for ref in required if address(ref) in win_keys]


def _topic_segments(runtime, prompt: str, payload: dict, main_seqs: list[int], supplement_seqs: list[int],
                    required: list[dict], by_position: dict) -> tuple[list[list[dict]], list[dict]]:
    primary_positions = {('main', seq) for seq in main_seqs} | {('supplement', seq) for seq in supplement_seqs}
    for ref in required:
        primary_positions.add((ref['phase'], ref['seq']))

    expanded = {}
    primary = {}
    for phase, seq in sorted(primary_positions, key=lambda pair: (pair[0] == 'supplement', pair[1])):
        seg = by_position.get((phase, seq))
        if seg is not None:
            primary[address(seg)] = seg
        for nearby in (seq - 1, seq, seq + 1):
            neighbor = by_position.get((phase, nearby))
            if neighbor is not None:
                expanded[address(neighbor)] = neighbor

    full = sorted(expanded.values(), key=order)
    compact = sorted(primary.values(), key=order)
    if runtime.fits(prompt, {**payload, 'segments': _llm_segments(full)}, DraftOutput):
        return [full], compact

    if runtime.fits(prompt, {**payload, 'segments': _llm_segments(compact)}, DraftOutput):
        return [compact], compact

    def window_fits(win: list[dict]) -> bool:
        win_req = _scope_required(win, required)
        return runtime.fits(
            prompt,
            {**payload, 'coverage_evidence': win_req, 'segments': _llm_segments(win)},
            DraftOutput,
        )

    windows: list[list[dict]] = []
    current: list[dict] = []
    for seg in compact:
        candidate = [*current, seg]
        if window_fits(candidate):
            current = candidate
            continue
        if not current or not window_fits([seg]):
            raise _context_limit()
        windows.append(current)
        current = [seg]
    if current:
        windows.append(current)
    if not windows:
        raise _context_limit()
    return windows, compact


def _validate_draft_output(output: DraftOutput, presented: Presented, *,
                           required: list[dict], supplement_required: bool,
                           salvage: bool = False, topic_label: str = '') -> tuple[list[dict], list[tuple[str, str]]]:
    valid: list[dict] = []
    errors: list[tuple[str, str]] = []
    for idx, block in enumerate(output.blocks):
        if block.phase == 'supplement' and not supplement_required:
            errors.append(('INVALID_EVIDENCE', f'第 {idx + 1} 个块非法：supplement_required 为 false 时禁止输出 supplement 块'))
            continue
        try:
            public = public_block(block, presented)
        except MinutesError as exc:
            errors.append((exc.code, f'第 {idx + 1} 个块校验失败：{exc}'))
            continue
        valid.append(public)

    missing_anchors = _missing_required_anchors(valid, required)
    for anchor in missing_anchors:
        errors.append((
            'INVALID_EVIDENCE',
            f'缺少终审必需依据段址 ({anchor["phase"]}, seq={anchor["seq"]}) 的纪要引用',
        ))

    if salvage and errors and not missing_anchors and (valid or not required):
        dropped = len(output.blocks) - len(valid)
        log.warning(
            'minutes_draft_salvaged_blocks topic=%s valid=%d dropped=%d errors=%s',
            topic_label, len(valid), dropped, '; '.join(msg for _, msg in errors[:3]),
        )
        return valid, []
    return valid, errors


def _draft_window(runtime, draft_key: str, retry_key: str, base_payload: dict,
                  win_segments: list[dict], win_required: list[dict], *,
                  supplement_required: bool, sources: dict, rule: dict | None,
                  compact_fallback: list[dict] | None = None,
                  draft_prompt: str = DRAFT_PROMPT,
                  draft_retry_prompt: str = DRAFT_RETRY_PROMPT) -> dict:
    win_base = {**base_payload, 'coverage_evidence': win_required}
    payload = {**win_base, 'segments': _llm_segments(win_segments)}
    presented = Presented(win_segments, sources)
    topic_label = rule['name'] if rule is not None else _OTHER

    def attempt(call_key: str, call_prompt: str, call_payload: dict,
                call_presented: Presented, *, salvage: bool = False) -> tuple[list[dict], list[tuple[str, str]], DraftOutput | None]:
        try:
            output = _call_minutes(runtime, call_key, call_prompt, call_payload, DraftOutput)
        except Exception as exc:
            err_code = getattr(exc, 'code', None)
            if not isinstance(exc, ValidationError) and err_code not in ('MODEL_INVALID_OUTPUT', 'MODEL_OUTPUT_LIMIT'):
                raise
            log.warning('minutes_draft_invalid_output work_key=%s topic=%s error_type=%s code=%s',
                        call_key, topic_label, type(exc).__name__, err_code)
            if err_code == 'MODEL_OUTPUT_LIMIT':
                return [], [('MODEL_OUTPUT_LIMIT', '模型输出超长被截断，请精简块数与文字篇幅并输出完整合法 JSON')], None
            return [], [('MODEL_INVALID_OUTPUT', '模型输出不符合 DraftOutput JSON 结构规范')], None
        valid, errors = _validate_draft_output(
            output, call_presented, required=win_required, supplement_required=supplement_required,
            salvage=salvage, topic_label=topic_label,
        )
        return valid, errors, output

    valid, errors, prev_output = attempt(draft_key, draft_prompt, payload, presented, salvage=False)
    if not errors:
        return {'blocks': valid}

    # Up to 3 targeted rewrite retries for this window with explicit validation feedback and bounded backoff.
    retry_keys = (retry_key, f'{retry_key}:2', f'{retry_key}:3')
    for retry_idx, current_retry_key in enumerate(retry_keys):
        missing_anchors = _missing_required_anchors(valid, win_required)
        retry_base = {
            **win_base,
            'operation': 'minutes_draft_retry',
            'validation_errors': [msg for _, msg in errors],
            'valid_seqs': _valid_seqs(win_segments),
            'missing_required_anchors': missing_anchors,
        }
        if prev_output is not None:
            retry_base['previous_output'] = prev_output.model_dump(exclude_none=True)

        retry_presented = presented
        retry_payload = {**retry_base, 'segments': _llm_segments(win_segments)}
        if not runtime.fits(draft_retry_prompt, retry_payload, DraftOutput) and 'previous_output' in retry_base:
            retry_base = {k: v for k, v in retry_base.items() if k != 'previous_output'}
            retry_payload = {**retry_base, 'segments': _llm_segments(win_segments)}
        if not runtime.fits(draft_retry_prompt, retry_payload, DraftOutput):
            retry_base = {**retry_base, 'validation_errors': [msg for _, msg in errors[:3]]}
            retry_payload = {**retry_base, 'segments': _llm_segments(win_segments)}
        if not runtime.fits(draft_retry_prompt, retry_payload, DraftOutput):
            if compact_fallback is None:
                raise _context_limit()
            fallback_base = {**retry_base, 'valid_seqs': _valid_seqs(compact_fallback)}
            retry_payload = {**fallback_base, 'segments': _llm_segments(compact_fallback)}
            if not runtime.fits(draft_retry_prompt, retry_payload, DraftOutput):
                raise _context_limit()
            retry_presented = Presented(compact_fallback, sources)

        if not _minutes_retry_backoff(runtime, retry_idx):
            break
        is_final_retry = retry_idx == len(retry_keys) - 1
        valid, errors, prev_output = attempt(
            current_retry_key, draft_retry_prompt, retry_payload, retry_presented, salvage=is_final_retry,
        )
        if not errors:
            return {'blocks': valid}

    if any(c == 'INVALID_EVIDENCE' for c, _ in errors):
        code = 'INVALID_EVIDENCE'
    elif any(c == 'MODEL_OUTPUT_LIMIT' for c, _ in errors):
        code = 'MODEL_OUTPUT_LIMIT'
    else:
        code = 'MODEL_INVALID_OUTPUT'
    raise MinutesError(
        code,
        f'议题「{topic_label}」重写校验仍失败：{"; ".join(msg for _, msg in errors[:3])}',
        retryable=True,
    )


def _draft_topic(runtime, draft_key: str, retry_key: str, rule: dict | None,
                 route_entry: dict, required: list[dict], *,
                 supplement_required: bool, final_review: dict | None,
                 sources: dict, by_position: dict,
                 sibling_covered_topics: list[str] | None = None,
                 draft_prompt: str = DRAFT_PROMPT,
                 draft_retry_prompt: str = DRAFT_RETRY_PROMPT) -> dict:
    main_seqs = route_entry['main_seqs']
    supp_seqs = route_entry['supplement_seqs'] if supplement_required else []
    if not main_seqs and not supp_seqs and not required:
        return {'blocks': []}

    base_payload = {
        'operation': 'minutes_draft',
        'rule': rule,
        'supplement_required': supplement_required,
        'final_review': final_review,
        'sibling_covered_topics': list(sibling_covered_topics or ()),
        'coverage_evidence': required,
        'routed_seqs': {'main': main_seqs, 'supplement': supp_seqs},
        'route_notes': route_entry['notes'],
    }
    windows, compact = _topic_segments(
        runtime, draft_prompt, base_payload, main_seqs, supp_seqs, required, by_position,
    )
    if len(windows) == 1:
        win = windows[0]
        fallback = compact if len(win) > len(compact) else None
        return _draft_window(
            runtime, draft_key, retry_key, base_payload, win, required,
            supplement_required=supplement_required, sources=sources, rule=rule,
            compact_fallback=fallback, draft_prompt=draft_prompt, draft_retry_prompt=draft_retry_prompt,
        )

    combined: list[dict] = []
    for i, win in enumerate(windows):
        win_draft_key = f'{draft_key}:w{i}'
        win_retry_key = f'{retry_key}:w{i}'
        win_required = _scope_required(win, required)
        res = runtime.memo(
            win_draft_key,
            lambda dk=win_draft_key, rk=win_retry_key, w=win, wreq=win_required: _draft_window(
                runtime, dk, rk, base_payload, w, wreq,
                supplement_required=supplement_required, sources=sources, rule=rule,
                compact_fallback=None, draft_prompt=draft_prompt, draft_retry_prompt=draft_retry_prompt,
            ),
        )
        combined.extend(res['blocks'])
    return {'blocks': combined}


def _assemble(items: list[tuple[dict | None, dict, list[dict]]], topics: list[dict], phase: str, *,
              covered_ids: set[str] | None = None,
              stage_order: list[str] | None = None) -> list[dict]:
    if stage_order is not None:
        grouped: dict[str, list[dict]] = {stage: [] for stage in stage_order}
    else:
        grouped = {
            rule['sopStage']: [] for rule, _, _ in items
            if rule is not None and (covered_ids is None or rule['id'] in covered_ids)
        }
    for (rule, _, _), topic in zip(items, topics):
        if rule is not None and covered_ids is not None and rule['id'] not in covered_ids:
            continue
        if rule is None and phase == 'supplement':
            continue
        stage = rule['sopStage'] if rule is not None else _OTHER
        blocks = [block for block in topic['blocks'] if block['evidence'][0]['phase'] == phase]
        unique = []
        for block in sorted(blocks, key=lambda blk: order(blk['evidence'][0])):
            if block not in unique:
                unique.append(block)
        if unique:
            grouped.setdefault(stage, []).append({
                'rule_id': rule['id'] if rule is not None else None,
                'topic': rule['name'] if rule is not None else _OTHER,
                'blocks': unique,
            })
    return [{'sop_stage': stage, 'topics': stage_topics} for stage, stage_topics in grouped.items() if stage_topics]


def _prepare_inputs(segments: list[dict]) -> tuple[list[dict], dict[tuple[str, int], dict]]:
    speakers: dict[str, int] = {}
    inputs: list[dict] = []
    for original in segments:
        speaker = original['speaker_id']
        opaque = speakers.setdefault(speaker, len(speakers) + 1) if speaker is not None else None
        inputs.append({key: original[key] for key in ('phase', 'segment_id', 'seq', 'text')} | {'speaker_ref': opaque})
    by_position = {(seg['phase'], seg['seq']): seg for seg in inputs}
    return inputs, by_position


def _verified_route_key(base_prefix: str, group: int, index: int, batch: list[dict],
                        include_other: bool, total_plans: int) -> str:
    if total_plans == 1:
        return f'{base_prefix}/verified/route/{group}/{index}'
    deps = json.dumps([[r['id'] for r in batch], include_other], ensure_ascii=True, separators=(',', ':'))
    return f'{base_prefix}/verified/route/{group}/{index}/{sha256(deps.encode()).hexdigest()[:16]}'


def pre_route_meeting(*, runtime, rules: list[dict], segments: list[dict], supplement_used: bool,
                      align_final_evidence: bool = False, retry_generation: int = 0,
                      asr_glossary: dict[str, str] | None = None) -> dict:
    """Run Stage 1 topic routing at t=0 in parallel with independent final SOP review."""
    sources, _ = locked_sources(segments, supplement_used)
    base_prefix = f'{_PREFIX}/aligned' if align_final_evidence else _PREFIX
    prefix = f'{base_prefix}/rerun/{retry_generation}' if retry_generation else base_prefix
    compact_rules = [_compact_rule(rule) for rule in rules]
    inputs, by_position = _prepare_inputs(segments)
    effective_glossary = asr_glossary if asr_glossary is not None else getattr(runtime, 'asr_glossary', None)
    route_prompt = build_route_prompt(effective_glossary)
    route_retry_prompt = build_route_retry_prompt(effective_glossary)
    if not inputs:
        return {'raw_results': [], 'inputs': inputs, 'by_position': by_position, 'sources': sources}
    plans = _route_plan(runtime, compact_rules, inputs, {}, route_prompt=route_prompt)
    items = []
    for group, (batch, include_other, windows) in enumerate(plans):
        _verify_route_windows(windows, sources)
        for index, window in enumerate(windows):
            items.append((group, index, batch, include_other, window))

    def run_window(item):
        group, index, batch, include_other, window = item
        window_key = f'{prefix}/route/{group}/{index}'
        verified_key = _verified_route_key(base_prefix, group, index, batch, include_other, len(plans))

        def execute_window():
            try:
                return _route_window(
                    runtime, window_key, batch, include_other, window, {},
                    route_prompt=route_prompt, route_retry_prompt=route_retry_prompt,
                )
            except MinutesError as exc:
                return {'error': {'code': exc.code, 'message': str(exc), 'retryable': exc.retryable}}

        return runtime.memo(verified_key, execute_window, cache_if=lambda res: 'error' not in res)

    results = ordered_parallel(items, run_window, limit=_parallel_limit(runtime))
    for result in results:
        if 'error' in result:
            err = result['error']
            raise MinutesError(err['code'], err['message'], retryable=err['retryable'])
    return {'raw_results': results, 'inputs': inputs, 'by_position': by_position, 'sources': sources}


def verified_topic_key_for(base_prefix: str, index: int, rule: dict | None, route_entry: dict,
                           refs: list[dict], final_review: dict | None, supplement_required: bool,
                           sibling_topics: list[str]) -> str:
    deps = json.dumps(
        [rule, route_entry, refs, final_review, supplement_required, sibling_topics],
        sort_keys=True, ensure_ascii=False,
    )
    return f'{base_prefix}/verified/topic/{index}/{sha256(deps.encode()).hexdigest()}'


def generate(*, runtime, rules: list[dict], segments: list[dict], meeting_info: dict,
             main_baseline: dict, final_coverage: dict, align_final_evidence: bool = False,
             retry_generation: int = 0, asr_glossary: dict[str, str] | None = None,
             precomputed_routes: dict | None = None,
             prelaunched_drafts: dict | None = None) -> dict:
    """Generate a V0.7/V0.8 MinutesDocument via a 2-stage Map-Reduce pipeline."""
    try:
        MeetingInfo.model_validate(meeting_info)
        if not rules or len({rule['id'] for rule in rules}) != len(rules):
            raise ValueError
    except (ValidationError, ValueError, TypeError, KeyError):
        raise MinutesError('INVALID_MINUTES_INPUT', 'Invalid meeting metadata or rule snapshot') from None

    supplement_used = meeting_info['supplement_used']
    sources, through = locked_sources(segments, supplement_used)
    required = review_anchors(
        rules, sources, through,
        main_baseline=main_baseline, final_coverage=final_coverage, supplement_used=supplement_used,
    )
    covered_ids = covered_rule_ids(final_coverage)
    uncovered_ids = {rule['id'] for rule in rules} - covered_ids
    supplement_allowed = supplement_rule_ids(main_baseline, final_coverage)
    contexts = final_contexts(main_baseline, final_coverage)

    base_prefix = f'{_PREFIX}/aligned' if align_final_evidence else _PREFIX
    prefix = f'{base_prefix}/rerun/{retry_generation}' if retry_generation else base_prefix
    document_key = f'{base_prefix}/document'
    parallel_limit = _parallel_limit(runtime)
    compact_rules = [_compact_rule(rule) for rule in rules]
    covered_compact_rules = [rule for rule in compact_rules if rule['id'] in covered_ids]

    effective_glossary = asr_glossary if asr_glossary is not None else getattr(runtime, 'asr_glossary', None)
    route_prompt = build_route_prompt(effective_glossary)
    route_retry_prompt = build_route_retry_prompt(effective_glossary)
    draft_prompt = build_draft_prompt(effective_glossary) if effective_glossary else DRAFT_PROMPT
    draft_retry_prompt = build_draft_retry_prompt(effective_glossary) if effective_glossary else DRAFT_RETRY_PROMPT

    def review_for(rule: dict | None) -> dict | None:
        if rule is None:
            return None
        ctx = contexts[rule['id']]
        return {k: ctx[k] for k in ('status', 'covered_by', 'missing_points')}

    def sibling_topics_for(rule: dict | None) -> list[str]:
        return [r['name'] for r in covered_compact_rules if rule is None or r['id'] != rule['id']]

    inputs, by_position = _prepare_inputs(segments)

    def load(key: str):
        return runtime.memo(key, _missing_work)

    def route(_state: _State):
        key = f'{prefix}/routed'

        def compute():
            by_rule_main: dict[str | None, set[int]] = {rule['id']: set() for rule in covered_compact_rules}
            by_rule_main[None] = set()
            by_rule_supp: dict[str | None, set[int]] = {rule['id']: set() for rule in covered_compact_rules}
            by_rule_supp[None] = set()
            by_rule_notes: dict[str | None, list[str]] = {rule['id']: [] for rule in covered_compact_rules}
            by_rule_notes[None] = []

            if inputs:
                if precomputed_routes is not None and 'raw_results' in precomputed_routes:
                    results = precomputed_routes['raw_results']
                else:
                    plans = _route_plan(runtime, covered_compact_rules, inputs, required, route_prompt=route_prompt)
                    items = []
                    for group, (batch, include_other, windows) in enumerate(plans):
                        _verify_route_windows(windows, sources)
                        for index, window in enumerate(windows):
                            items.append((group, index, batch, include_other, window))

                    def run_window(item):
                        group, index, batch, include_other, window = item
                        window_key = f'{prefix}/route/{group}/{index}'
                        verified_key = _verified_route_key(base_prefix, group, index, batch, include_other, len(plans))

                        def execute_window():
                            try:
                                return _route_window(
                                    runtime, window_key, batch, include_other, window, required,
                                    ignored_rule_ids=uncovered_ids,
                                    route_prompt=route_prompt, route_retry_prompt=route_retry_prompt,
                                )
                            except MinutesError as exc:
                                return {'error': {'code': exc.code, 'message': str(exc), 'retryable': exc.retryable}}

                        return runtime.memo(verified_key, execute_window, cache_if=lambda res: 'error' not in res)

                    results = ordered_parallel(items, run_window, limit=parallel_limit)
                for result in results:
                    if 'error' in result:
                        err = result['error']
                        raise MinutesError(err['code'], err['message'], retryable=err['retryable'])
                pure_supplement_ids = {
                    ident for ident in supplement_allowed
                    if not any(ref['phase'] == 'main' for ref in required.get(ident, ()))
                } if align_final_evidence else set()
                for result in results:
                    for entry in result['routes']:
                        ident = entry['rule_id']
                        if ident is not None and ident not in covered_ids:
                            continue
                        if ident not in pure_supplement_ids:
                            by_rule_main[ident].update(entry['main_seqs'])
                        if ident in supplement_allowed:
                            by_rule_supp[ident].update(entry['supplement_seqs'])
                        if entry['notes'] and entry['notes'] not in by_rule_notes[ident]:
                            by_rule_notes[ident].append(entry['notes'])

            # Always merge authoritative independent final_coverage anchors so no covered rule or key segment is lost.
            for ident, refs in required.items():
                if ident not in covered_ids:
                    continue
                for ref in refs:
                    if ref['phase'] == 'main':
                        by_rule_main[ident].add(ref['seq'])
                    elif ident in supplement_allowed:
                        by_rule_supp[ident].add(ref['seq'])

            merged = {}
            for ident in [*[rule['id'] for rule in covered_compact_rules], None]:
                merged_key = '__other__' if ident is None else ident
                merged[merged_key] = {
                    'main_seqs': sorted(by_rule_main[ident]),
                    'supplement_seqs': sorted(by_rule_supp[ident]) if ident in supplement_allowed else [],
                    'notes': '；'.join(by_rule_notes[ident])[:200],
                }
            return {'routes': merged}

        runtime.memo(key, compute)
        return {'route_ref': key}

    def topic_items(state: _State) -> list[tuple[dict | None, dict, list[dict]]]:
        routed = load(state['route_ref'])['routes']
        items: list[tuple[dict | None, dict, list[dict]]] = [
            (rule, routed[rule['id']], required.get(rule['id'], []))
            for rule in covered_compact_rules
        ]
        items.append((None, routed['__other__'], []))
        return items

    def verified_topic_key(index: int, rule: dict | None, route_entry: dict, refs: list[dict]) -> str:
        ident = rule['id'] if rule is not None else None
        return verified_topic_key_for(
            base_prefix, index, rule, route_entry, refs,
            review_for(rule), ident in supplement_allowed, sibling_topics_for(rule),
        )

    def draft(state: _State):
        key = f'{prefix}/drafted'

        def compute():
            items = list(enumerate(topic_items(state)))
            speculative = prelaunched_drafts or {}

            def run_topic(item):
                index, (rule, route_entry, refs) = item
                ident = rule['id'] if rule is not None else None
                if ident is not None and ident not in covered_ids:
                    return {'blocks': []}
                supp_req = ident in supplement_allowed
                if not route_entry['main_seqs'] and not (supp_req and route_entry['supplement_seqs']) and not refs:
                    return {'blocks': []}

                draft_key = f'{prefix}/draft/{index}'
                retry_key = f'{prefix}/draft-retry/{index}'
                vkey = verified_topic_key(index, rule, route_entry, refs)
                if ident in speculative:
                    spec_vkey, spec_future = speculative[ident]
                    if spec_vkey == vkey:
                        return spec_future.result()

                def execute_topic():
                    try:
                        return _draft_topic(
                            runtime, draft_key, retry_key, rule, route_entry, refs,
                            supplement_required=supp_req, final_review=review_for(rule),
                            sources=sources, by_position=by_position,
                            sibling_covered_topics=sibling_topics_for(rule),
                            draft_prompt=draft_prompt, draft_retry_prompt=draft_retry_prompt,
                        )
                    except MinutesError as exc:
                        return {'error': {'code': exc.code, 'message': str(exc), 'retryable': exc.retryable}}

                return runtime.memo(vkey, execute_topic, cache_if=lambda res: 'error' not in res)

            results = ordered_parallel(items, run_topic, limit=parallel_limit)
            errors = [res['error'] for res in results if 'error' in res]
            if errors:
                chosen = next((e for e in errors if e['code'] == 'INVALID_EVIDENCE'), errors[0])
                raise MinutesError(chosen['code'], chosen['message'], retryable=chosen['retryable'])
            return {'topics': results}

        runtime.memo(key, compute)
        return {'draft_ref': key}

    def assemble(state: _State):
        def compute():
            topics = load(state['draft_ref'])['topics']
            items = topic_items(state)
            stage_order = [rule['sopStage'] for rule in compact_rules]
            return {
                'title': f"{meeting_info['flight_no']} 航前协作会议纪要",
                'generated_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
                'meeting_info': dict(meeting_info),
                'sections': _assemble(items, topics, 'main', covered_ids=covered_ids, stage_order=stage_order),
                'supplement_sections': _assemble(
                    items, topics, 'supplement', covered_ids=covered_ids, stage_order=stage_order,
                ),
            }

        runtime.memo(document_key, compute)
        return {'result_ref': document_key}

    graph = StateGraph(_State)
    graph.add_node('route', route)
    graph.add_node('draft', draft)
    graph.add_node('assemble', assemble)
    graph.add_edge(START, 'route')
    graph.add_edge('route', 'draft')
    graph.add_edge('draft', 'assemble')
    graph.add_edge('assemble', END)

    def build_document():
        completed = runtime.run_graph(prefix, graph, {})
        return load(completed['result_ref'])

    return runtime.memo(document_key, build_document)
