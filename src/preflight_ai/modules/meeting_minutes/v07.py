from datetime import datetime, timezone
from hashlib import sha256
import inspect
import json
import logging

from pydantic import ValidationError

from preflight_ai.contracts.sop_v07 import MeetingInfo
from preflight_ai.modules.sop_review.v07_windows import WindowBudgetError, transcript_windows
from preflight_ai.platform.parallel import ordered_parallel
from preflight_ai.platform.retry import RetryPolicy, compute_backoff, sleep_with_cancel
from preflight_ai.platform.sop_v07_model import ExecutionError

from ._v07_content import (
    BATCH_DRAFT_PROMPT,
    DRAFT_PROMPT,
    DRAFT_RETRY_PROMPT,
    ROUTE_PROMPT,
    ROUTE_RETRY_PROMPT,
    BatchDraftOutput,
    DraftOutput,
    MinutesError,
    Presented,
    RouteOutput,
    address,
    build_batch_draft_prompt,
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
_PREFIX = 'minutes/v10'
_OTHER = '其他会议事项'
_BATCH_MAX_SEGMENTS = 18
_BATCH_MAX_TOPICS = 4
_SHORT_ANCHOR_QUOTE_CHARS = 30
_MACRO_OVERVIEW_STAGE = '航班信息'
_MACRO_OVERVIEW_KEYWORDS = ('航班信息', '重点风险识别', '航班概况', '总体概况')
_COMPLEX_QA_STAGE = '号位职责'
_COMPLEX_QA_KEYWORDS = ('抽查', '多轮', '问答')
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


def _has_remaining_budget(runtime, min_seconds: float = 15.0) -> bool:
    """Return True when runtime has at least min_seconds left (or is a bare test double without remaining())."""
    remaining_fn = getattr(runtime, 'remaining', None)
    if not callable(remaining_fn):
        return True
    try:
        return float(remaining_fn()) >= min_seconds
    except ExecutionError:
        return False


def _context_limit() -> MinutesError:
    return MinutesError('MODEL_CONTEXT_LIMIT', 'Minutes cannot read all required sources within the configured context')


def _cached_memo(runtime, key: str):
    """Best-effort read-only memo check so already-verified topics are not re-batched on rerun."""
    store = getattr(runtime, 'store', None)
    claim = getattr(runtime, 'claim', None)
    if store is not None and claim is not None and hasattr(store, 'artifact'):
        return store.artifact(claim, sha256(key.encode()).hexdigest())
    memos = getattr(runtime, 'memos', None)
    if isinstance(memos, dict):
        return memos.get(key)
    return None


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


def _short_anchor_quote(quote: str, max_chars: int = _SHORT_ANCHOR_QUOTE_CHARS) -> str:
    cleaned = ' '.join((quote or '').split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars] + '…'


def _light_coverage_evidence(refs: list[dict]) -> list[dict]:
    """Send compact (phase, seq, short_quote) anchor hints instead of duplicating full VAD texts."""
    seen: set[tuple[str, int, str]] = set()
    light: list[dict] = []
    for ref in refs:
        short = _short_anchor_quote(ref.get('quote', ''))
        sig = (ref['phase'], ref['seq'], short)
        if sig in seen:
            continue
        seen.add(sig)
        light.append({'phase': ref['phase'], 'seq': ref['seq'], 'short_quote': short})
    return light


def _is_macro_overview_rule(rule: dict | None) -> bool:
    if rule is None:
        return False
    if rule.get('sopStage') == _MACRO_OVERVIEW_STAGE or rule.get('id') == 'sop-base-07':
        return True
    name = rule.get('name') or ''
    return any(kw in name for kw in _MACRO_OVERVIEW_KEYWORDS)


def _arbitrate_required_anchors(
    covered_rules: list[dict],
    required: dict[str, list[dict]],
    routed_main: dict[str | None, set[int]],
    routed_supp: dict[str | None, set[int]],
) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
    """Demote cross-rule macro anchors owned by specialized covered rules from mandatory to optional."""
    specialized_ids = {rule['id'] for rule in covered_rules if not _is_macro_overview_rule(rule)}
    specialized_positions: set[tuple[str, int]] = set()
    for sid in specialized_ids:
        # Only trust authoritative final_coverage anchors of specialized rules (never unvalidated Stage 1 routes).
        for ref in required.get(sid, ()):
            specialized_positions.add((ref['phase'], ref['seq']))

    effective_required: dict[str, list[dict]] = {}
    optional_anchors: dict[str, list[dict]] = {}
    for rule in covered_rules:
        ident = rule['id']
        refs = list(required.get(ident, ()))
        if not _is_macro_overview_rule(rule) or not specialized_positions:
            effective_required[ident] = refs
            optional_anchors[ident] = []
            continue
        kept = [ref for ref in refs if (ref['phase'], ref['seq']) not in specialized_positions]
        demoted = [ref for ref in refs if (ref['phase'], ref['seq']) in specialized_positions]
        if not kept and refs:
            # Always keep at least one authoritative anchor so a covered macro rule never collapses to blocks=[].
            kept = [refs[0]]
            demoted = refs[1:]
        effective_required[ident] = kept
        optional_anchors[ident] = demoted
        if demoted:
            kept_main = any(ref['phase'] == 'main' for ref in kept)
            kept_supp = any(ref['phase'] == 'supplement' for ref in kept)
            demoted_main = {ref['seq'] for ref in demoted if ref['phase'] == 'main'}
            demoted_supp = {ref['seq'] for ref in demoted if ref['phase'] == 'supplement'}
            if demoted_main and ident in routed_main:
                if (routed_main[ident] - demoted_main) or kept_main:
                    routed_main[ident].difference_update(demoted_main)
            if demoted_supp and ident in routed_supp:
                if (routed_supp[ident] - demoted_supp) or kept_supp:
                    routed_supp[ident].difference_update(demoted_supp)
            log.info(
                'minutes_macro_anchor_arbitrated rule_id=%s kept=%d demoted=%d',
                ident, len(kept), len(demoted),
            )
    return effective_required, optional_anchors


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
            # Pass through valid main seqs so generate() reclaims uncovered-rule segments to __other__ like pre_route.
            good_main = sorted({seq for seq in entry.main_seqs if seq in valid_main})
            if good_main:
                cleaned.append({
                    'rule_id': entry.rule_id,
                    'main_seqs': good_main,
                    'supplement_seqs': [],
                    'notes': '',
                })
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


def _collect_citable_and_context(
    main_seqs: list[int],
    supplement_seqs: list[int],
    required: list[dict],
    by_position: dict,
) -> tuple[list[dict], list[dict]]:
    """Physically separate primary citable segments from read-only ±1 neighbor context segments."""
    primary_positions = {('main', seq) for seq in main_seqs} | {('supplement', seq) for seq in supplement_seqs}
    for ref in required:
        primary_positions.add((ref['phase'], ref['seq']))

    primary: dict[tuple[str, str, int], dict] = {}
    context_only: dict[tuple[str, str, int], dict] = {}
    for phase, seq in sorted(primary_positions, key=lambda pair: (pair[0] == 'supplement', pair[1])):
        seg = by_position.get((phase, seq))
        if seg is not None:
            primary[address(seg)] = seg
        for nearby in (seq - 1, seq + 1):
            if (phase, nearby) in primary_positions:
                continue
            neighbor = by_position.get((phase, nearby))
            if neighbor is not None:
                context_only[address(neighbor)] = neighbor

    citable = sorted(primary.values(), key=order)
    context = sorted(context_only.values(), key=order)
    return citable, context


def _topic_segments(runtime, prompt: str, payload: dict, main_seqs: list[int], supplement_seqs: list[int],
                    required: list[dict], by_position: dict) -> tuple[list[list[dict]], list[dict]]:
    """Plan citable segment windows while keeping ±1 context physically isolated from citable segments."""
    citable, context = _collect_citable_and_context(main_seqs, supplement_seqs, required, by_position)
    if not citable:
        return [], []

    if context:
        with_ctx = {**payload, 'segments': _llm_segments(citable), 'context_segments': _llm_segments(context)}
        if runtime.fits(prompt, with_ctx, DraftOutput):
            return [citable], context

    if runtime.fits(prompt, {**payload, 'segments': _llm_segments(citable)}, DraftOutput):
        return [citable], []

    def window_fits(win: list[dict]) -> bool:
        win_req = _scope_required(win, required)
        return runtime.fits(
            prompt,
            {**payload, 'coverage_evidence': _light_coverage_evidence(win_req), 'segments': _llm_segments(win)},
            DraftOutput,
        )

    windows: list[list[dict]] = []
    current: list[dict] = []
    for seg in citable:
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
    return windows, []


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
                  win_citable: list[dict], win_required: list[dict], *,
                  supplement_required: bool, sources: dict, rule: dict | None,
                  context_segments: list[dict] | None = None,
                  draft_prompt: str = DRAFT_PROMPT,
                  draft_retry_prompt: str = DRAFT_RETRY_PROMPT) -> dict:
    win_base = {**base_payload, 'coverage_evidence': _light_coverage_evidence(win_required)}
    payload = {**win_base, 'segments': _llm_segments(win_citable)}
    if context_segments:
        payload['context_segments'] = _llm_segments(context_segments)
    # Presented receives ONLY citable segments — never ±1 context_segments!
    presented = Presented(win_citable, sources)
    topic_label = rule['name'] if rule is not None else _OTHER

    def attempt(call_key: str, call_prompt: str, call_payload: dict, *,
                salvage: bool = False) -> tuple[list[dict], list[tuple[str, str]], DraftOutput | None]:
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
            output, presented, required=win_required, supplement_required=supplement_required,
            salvage=salvage, topic_label=topic_label,
        )
        return valid, errors, output

    valid, errors, prev_output = attempt(draft_key, draft_prompt, payload, salvage=False)
    if not errors:
        return {'blocks': valid}

    # Up to 3 targeted rewrite retries for this window with explicit validation feedback and bounded backoff.
    seen_context_violation = False
    retry_keys = (retry_key, f'{retry_key}:2', f'{retry_key}:3')
    for retry_idx, current_retry_key in enumerate(retry_keys):
        if any('未提供给本议题的可引用段址' in msg or 'context_segments' in msg for _, msg in errors):
            seen_context_violation = True
        missing_anchors = _missing_required_anchors(valid, win_required)
        retry_base = {
            **win_base,
            'operation': 'minutes_draft_retry',
            'validation_errors': [msg for _, msg in errors],
            'valid_seqs': _valid_seqs(win_citable),
            'missing_required_anchors': missing_anchors,
        }
        if prev_output is not None:
            retry_base['previous_output'] = prev_output.model_dump(exclude_none=True)

        retry_payload = {**retry_base, 'segments': _llm_segments(win_citable)}
        if context_segments and not (retry_idx >= 1 and seen_context_violation):
            retry_payload['context_segments'] = _llm_segments(context_segments)
        if not runtime.fits(draft_retry_prompt, retry_payload, DraftOutput) and 'context_segments' in retry_payload:
            retry_payload = {k: v for k, v in retry_payload.items() if k != 'context_segments'}
        if not runtime.fits(draft_retry_prompt, retry_payload, DraftOutput) and 'previous_output' in retry_base:
            retry_base = {k: v for k, v in retry_base.items() if k != 'previous_output'}
            retry_payload = {**retry_base, 'segments': _llm_segments(win_citable)}
        if not runtime.fits(draft_retry_prompt, retry_payload, DraftOutput):
            retry_base = {**retry_base, 'validation_errors': [msg for _, msg in errors[:3]]}
            retry_payload = {**retry_base, 'segments': _llm_segments(win_citable)}
        if not runtime.fits(draft_retry_prompt, retry_payload, DraftOutput):
            raise _context_limit()

        if not _minutes_retry_backoff(runtime, retry_idx):
            break
        is_final_retry = retry_idx == len(retry_keys) - 1
        valid, errors, prev_output = attempt(
            current_retry_key, draft_retry_prompt, retry_payload, salvage=is_final_retry,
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
                 optional_anchors: list[dict] | None = None,
                 sibling_covered_topics: list[str] | None = None,
                 draft_prompt: str = DRAFT_PROMPT,
                 draft_retry_prompt: str = DRAFT_RETRY_PROMPT) -> dict:
    main_seqs = route_entry['main_seqs']
    supp_seqs = route_entry['supplement_seqs'] if supplement_required else []
    if not main_seqs and not supp_seqs and not required:
        return {'blocks': []}

    base_payload: dict = {
        'operation': 'minutes_draft',
        'rule': rule,
        'supplement_required': supplement_required,
        'final_review': final_review,
        'sibling_covered_topics': list(sibling_covered_topics or ()),
        'coverage_evidence': _light_coverage_evidence(required),
        'routed_seqs': {'main': main_seqs, 'supplement': supp_seqs},
        'route_notes': route_entry['notes'],
    }
    citable_positions = {('main', seq) for seq in main_seqs} | {('supplement', seq) for seq in supp_seqs}
    for ref in required:
        citable_positions.add((ref['phase'], ref['seq']))
    visible_optional = [
        ref for ref in (optional_anchors or ())
        if (ref['phase'], ref['seq']) in citable_positions
    ]
    if visible_optional:
        base_payload['optional_anchors'] = _light_coverage_evidence(visible_optional)

    windows, context = _topic_segments(
        runtime, draft_prompt, base_payload, main_seqs, supp_seqs, required, by_position,
    )
    if not windows:
        return {'blocks': []}
    if len(windows) == 1:
        return _draft_window(
            runtime, draft_key, retry_key, base_payload, windows[0], required,
            supplement_required=supplement_required, sources=sources, rule=rule,
            context_segments=context or None, draft_prompt=draft_prompt, draft_retry_prompt=draft_retry_prompt,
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
                context_segments=None, draft_prompt=draft_prompt, draft_retry_prompt=draft_retry_prompt,
            ),
        )
        combined.extend(res['blocks'])
    return {'blocks': combined}


def _is_batch_eligible(rule: dict | None, route_entry: dict, citable: list[dict]) -> bool:
    if rule is None or not citable or len(citable) > _BATCH_MAX_SEGMENTS:
        return False
    if rule.get('sopStage') == _COMPLEX_QA_STAGE:
        return False
    name = rule.get('name') or ''
    notes = route_entry.get('notes') or ''
    if any(kw in name or kw in notes for kw in _COMPLEX_QA_KEYWORDS):
        return False
    question_marks = sum((seg.get('text') or '').count('？') + (seg.get('text') or '').count('?') for seg in citable)
    if question_marks >= 3:
        return False
    return True


def _build_batch_payload(
    stage: str,
    entries: list[dict],
    *,
    by_position: dict,
    other_stage_siblings: list[str],
    include_context: bool = True,
) -> tuple[dict, list[dict]]:
    shared_citable_map: dict[tuple[str, str, int], dict] = {}
    for entry in entries:
        for seg in entry['citable']:
            shared_citable_map[address(seg)] = seg
    shared_citable = sorted(shared_citable_map.values(), key=order)
    citable_positions = {(seg['phase'], seg['seq']) for seg in shared_citable}

    shared_context: list[dict] = []
    if include_context:
        ctx_map: dict[tuple[str, str, int], dict] = {}
        for phase, seq in citable_positions:
            for nearby in (seq - 1, seq + 1):
                if (phase, nearby) in citable_positions:
                    continue
                neighbor = by_position.get((phase, nearby))
                if neighbor is not None:
                    ctx_map[address(neighbor)] = neighbor
        shared_context = sorted(ctx_map.values(), key=order)

    topics_payload = []
    for entry in entries:
        item: dict = {
            'topic_id': entry['rule']['id'],
            'rule': entry['rule'],
            'supplement_required': entry['supp_req'],
            'final_review': entry['final_review'],
            'coverage_evidence': _light_coverage_evidence(entry['refs']),
            'citable_seqs': _valid_seqs(entry['citable']),
            'routed_seqs': {
                'main': entry['route_entry']['main_seqs'],
                'supplement': entry['route_entry']['supplement_seqs'] if entry['supp_req'] else [],
            },
            'route_notes': entry['route_entry']['notes'],
        }
        entry_citable_pos = {(seg['phase'], seg['seq']) for seg in entry['citable']}
        visible_optional = [
            ref for ref in entry['optional_anchors']
            if (ref['phase'], ref['seq']) in entry_citable_pos
        ]
        if visible_optional:
            item['optional_anchors'] = _light_coverage_evidence(visible_optional)
        topics_payload.append(item)

    payload: dict = {
        'operation': 'minutes_draft_batch',
        'sop_stage': stage,
        'segments': _llm_segments(shared_citable),
        'topics': topics_payload,
        'sibling_covered_topics': other_stage_siblings,
    }
    if shared_context:
        payload['context_segments'] = _llm_segments(shared_context)
    return payload, shared_citable


def _block_order(block: dict) -> tuple[bool, float, int]:
    """Order blocks by median evidence seq (tie-broken by earliest seq) instead of dragging to evidence[0]."""
    ev = block['evidence']
    orders = sorted(order(cite) for cite in ev)
    n = len(orders)
    mid = n // 2
    median_seq = float(orders[mid][1]) if n % 2 == 1 else (orders[mid - 1][1] + orders[mid][1]) / 2.0
    return orders[0][0], median_seq, orders[0][1]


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
        for block in sorted(blocks, key=_block_order):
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


def _verified_route_key(
    base_prefix: str,
    group: int,
    index: int,
    batch: list[dict],
    include_other: bool,
    total_plans: int = 1,
    *,
    required_anchors: list[dict] | None = None,
    retry_generation: int = 0,
) -> str:
    deps = json.dumps(
        {
            'batch_rule_ids': [r['id'] for r in batch],
            'include_other': bool(include_other),
            'total_plans': int(total_plans),
            'required_anchors': required_anchors or [],
            'retry_generation': int(retry_generation),
        },
        sort_keys=True,
        ensure_ascii=True,
        separators=(',', ':'),
    )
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
        verified_key = _verified_route_key(
            base_prefix, group, index, batch, include_other, len(plans),
            required_anchors=[], retry_generation=retry_generation,
        )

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


def verified_topic_key_for(
    base_prefix: str,
    rule: dict | None,
    route_entry: dict,
    refs: list[dict],
    final_review: dict | None = None,
    supplement_required: bool = False,
) -> str:
    """Stable per-topic memo key depending solely on this rule's own (rule_id, anchors, segments, review)."""
    rule_id = rule['id'] if rule is not None else '__other__'
    anchor_sigs = sorted(
        (ref['phase'], ref['seq'], ref.get('segment_id', ''), ref.get('quote', ''))
        for ref in refs
    )
    seg_sigs = {
        'main': sorted(set(route_entry.get('main_seqs', ()))),
        'supplement': sorted(set(route_entry.get('supplement_seqs', ()))) if supplement_required else [],
    }
    deps = json.dumps(
        [rule_id, anchor_sigs, seg_sigs, final_review, bool(supplement_required)],
        sort_keys=True,
        ensure_ascii=False,
        separators=(',', ':'),
    )
    safe_id = sha256(rule_id.encode('utf-8')).hexdigest()[:12]
    return f'{base_prefix}/verified/topic/{safe_id}/{sha256(deps.encode()).hexdigest()}'


def generate(*, runtime, rules: list[dict], segments: list[dict], meeting_info: dict,
             main_baseline: dict, final_coverage: dict, align_final_evidence: bool = False,
             retry_generation: int = 0, asr_glossary: dict[str, str] | None = None,
             precomputed_routes: dict | None = None,
             prelaunched_drafts: dict | None = None) -> dict:
    """Generate a V0.8 MinutesDocument via a 2-stage Map-Reduce pipeline (direct ordered_parallel + memo)."""
    try:
        MeetingInfo.model_validate(meeting_info)
        if not rules or len({rule['id'] for rule in rules}) != len(rules):
            raise ValueError
    except (ValidationError, ValueError, TypeError, KeyError):
        raise MinutesError('INVALID_MINUTES_INPUT', 'Invalid meeting metadata or rule snapshot') from None

    supplement_used = meeting_info['supplement_used']
    sources, through = locked_sources(segments, supplement_used)
    raw_required = review_anchors(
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
    batch_draft_prompt = build_batch_draft_prompt(effective_glossary) if effective_glossary else BATCH_DRAFT_PROMPT

    def review_for(rule: dict | None) -> dict | None:
        if rule is None:
            return None
        ctx = contexts[rule['id']]
        return {k: ctx[k] for k in ('status', 'covered_by', 'missing_points')}

    def sibling_topics_for(rule: dict | None) -> list[str]:
        return [r['name'] for r in covered_compact_rules if rule is None or r['id'] != rule['id']]

    inputs, by_position = _prepare_inputs(segments)

    def compute_routed() -> dict:
        by_rule_main: dict[str | None, set[int]] = {rule['id']: set() for rule in covered_compact_rules}
        by_rule_main[None] = set()
        by_rule_supp: dict[str | None, set[int]] = {rule['id']: set() for rule in covered_compact_rules}
        by_rule_supp[None] = set()
        by_rule_notes: dict[str | None, list[str]] = {rule['id']: [] for rule in covered_compact_rules}
        by_rule_notes[None] = []
        reclaimed_other_main: set[int] = set()

        if inputs:
            if precomputed_routes is not None and 'raw_results' in precomputed_routes:
                results = precomputed_routes['raw_results']
            else:
                plans = _route_plan(runtime, covered_compact_rules, inputs, raw_required, route_prompt=route_prompt)
                items = []
                for group, (batch, include_other, windows) in enumerate(plans):
                    _verify_route_windows(windows, sources)
                    for index, window in enumerate(windows):
                        items.append((group, index, batch, include_other, window))

                def run_window(item):
                    group, index, batch, include_other, window = item
                    window_key = f'{prefix}/route/{group}/{index}'
                    win_anchors = _window_anchors(batch, raw_required, window)
                    verified_key = _verified_route_key(
                        base_prefix, group, index, batch, include_other, len(plans),
                        required_anchors=win_anchors, retry_generation=retry_generation,
                    )

                    def execute_window():
                        try:
                            return _route_window(
                                runtime, window_key, batch, include_other, window, raw_required,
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
                if not any(ref['phase'] == 'main' for ref in raw_required.get(ident, ()))
            } if align_final_evidence else set()
            for result in results:
                for entry in result['routes']:
                    ident = entry['rule_id']
                    if ident is not None and ident not in covered_ids:
                        # Reassign main segments pre-routed to uncovered rules into __other__ instead of dropping.
                        reclaimed_other_main.update(entry['main_seqs'])
                        continue
                    if ident not in pure_supplement_ids:
                        by_rule_main[ident].update(entry['main_seqs'])
                    if ident in supplement_allowed:
                        by_rule_supp[ident].update(entry['supplement_seqs'])
                    if entry['notes'] and entry['notes'] not in by_rule_notes[ident]:
                        by_rule_notes[ident].append(entry['notes'])

        # Cross-rule anchor arbitration: demote specialized-owned segments from macro overview mandatory anchors.
        effective_required, optional_anchors = _arbitrate_required_anchors(
            covered_compact_rules, raw_required, by_rule_main, by_rule_supp,
        )

        # Merge authoritative mandatory final_coverage anchors so no covered rule or key segment is lost.
        for ident, refs in effective_required.items():
            if ident not in covered_ids:
                continue
            for ref in refs:
                if ref['phase'] == 'main':
                    by_rule_main[ident].add(ref['seq'])
                elif ident in supplement_allowed:
                    by_rule_supp[ident].add(ref['seq'])

        # Flow uncovered-rule pre-routed segments to __other__, then deduct all segments claimed by covered rules.
        claimed_main: set[int] = set()
        for rule in covered_compact_rules:
            claimed_main.update(by_rule_main[rule['id']])
        by_rule_main[None].update(reclaimed_other_main)
        by_rule_main[None].difference_update(claimed_main)

        merged = {}
        for ident in [*[rule['id'] for rule in covered_compact_rules], None]:
            merged_key = '__other__' if ident is None else ident
            merged[merged_key] = {
                'main_seqs': sorted(by_rule_main[ident]),
                'supplement_seqs': sorted(by_rule_supp[ident]) if ident in supplement_allowed else [],
                'notes': '；'.join(by_rule_notes[ident])[:200],
            }
        return {
            'routes': merged,
            'effective_required': effective_required,
            'optional_anchors': optional_anchors,
        }

    def compute_drafted(routed_data: dict) -> dict:
        routed = routed_data['routes']
        eff_required = routed_data['effective_required']
        opt_anchors = routed_data['optional_anchors']
        speculative = prelaunched_drafts or {}

        items: list[tuple[dict | None, dict, list[dict]]] = [
            (rule, routed[rule['id']], eff_required.get(rule['id'], []))
            for rule in covered_compact_rules
        ]
        items.append((None, routed['__other__'], []))

        topic_results: list[dict | None] = [None] * len(items)

        def execute_single_topic(index: int, rule: dict | None, route_entry: dict, refs: list[dict]) -> dict:
            ident = rule['id'] if rule is not None else None
            supp_req = ident in supplement_allowed
            opt_refs = opt_anchors.get(ident, []) if ident is not None else []
            draft_key = f'{prefix}/draft/{index}'
            retry_key = f'{prefix}/draft-retry/{index}'
            vkey = verified_topic_key_for(base_prefix, rule, route_entry, refs, review_for(rule), supp_req)

            def execute_topic():
                try:
                    return _draft_topic(
                        runtime, draft_key, retry_key, rule, route_entry, refs,
                        supplement_required=supp_req, final_review=review_for(rule),
                        sources=sources, by_position=by_position,
                        optional_anchors=opt_refs or None,
                        sibling_covered_topics=sibling_topics_for(rule),
                        draft_prompt=draft_prompt, draft_retry_prompt=draft_retry_prompt,
                    )
                except MinutesError as exc:
                    return {'error': {'code': exc.code, 'message': str(exc), 'retryable': exc.retryable}}

            return runtime.memo(vkey, execute_topic, cache_if=lambda res: 'error' not in res)

        # Partition topics: empty/speculative-hit topics vs stage-batchable short topics vs single topics.
        stage_buckets: dict[str, list[dict]] = {}
        work_units: list[tuple[str, object]] = []
        used_spec_ids: set[str] = set()

        def _cancel_spec(spec_entry) -> None:
            if len(spec_entry) >= 3 and spec_entry[2] is not None:
                spec_entry[2].set()
            spec_entry[1].cancel()

        for index, (rule, route_entry, refs) in enumerate(items):
            ident = rule['id'] if rule is not None else None
            if ident is not None and ident not in covered_ids:
                topic_results[index] = {'blocks': []}
                continue
            supp_req = ident in supplement_allowed
            if not route_entry['main_seqs'] and not (supp_req and route_entry['supplement_seqs']) and not refs:
                topic_results[index] = {'blocks': []}
                continue

            vkey = verified_topic_key_for(base_prefix, rule, route_entry, refs, review_for(rule), supp_req)
            if ident in speculative:
                spec_entry = speculative[ident]
                spec_vkey, spec_future = spec_entry[0], spec_entry[1]
                if spec_vkey == vkey:
                    used_spec_ids.add(ident)
                    work_units.append(('spec', (index, spec_future)))
                    continue
                _cancel_spec(spec_entry)
            cached = _cached_memo(runtime, vkey)
            if isinstance(cached, dict) and 'error' not in cached:
                topic_results[index] = cached
                continue

            main_seqs = route_entry['main_seqs']
            supp_seqs = route_entry['supplement_seqs'] if supp_req else []
            citable, _ = _collect_citable_and_context(main_seqs, supp_seqs, refs, by_position)
            if _is_batch_eligible(rule, route_entry, citable):
                stage = rule['sopStage']
                stage_buckets.setdefault(stage, []).append({
                    'index': index,
                    'rule': rule,
                    'route_entry': route_entry,
                    'refs': refs,
                    'optional_anchors': opt_anchors.get(ident, []),
                    'supp_req': supp_req,
                    'final_review': review_for(rule),
                    'citable': citable,
                    'vkey': vkey,
                })
            else:
                work_units.append(('single', (index, rule, route_entry, refs)))

        for spec_id, spec_entry in speculative.items():
            if spec_id not in used_spec_ids:
                _cancel_spec(spec_entry)

        # Pack eligible short topics per sopStage into batches (2.._BATCH_MAX_TOPICS topics, <= 18 unique segments).
        for stage, entries in stage_buckets.items():
            batches: list[list[dict]] = []
            cur_batch: list[dict] = []
            cur_seg_keys: set[tuple[str, str, int]] = set()
            for entry in entries:
                entry_keys = {address(seg) for seg in entry['citable']}
                combined_keys = cur_seg_keys | entry_keys
                if cur_batch and (len(cur_batch) >= _BATCH_MAX_TOPICS or len(combined_keys) > _BATCH_MAX_SEGMENTS):
                    batches.append(cur_batch)
                    cur_batch = [entry]
                    cur_seg_keys = set(entry_keys)
                else:
                    cur_batch.append(entry)
                    cur_seg_keys = combined_keys
            if cur_batch:
                batches.append(cur_batch)

            for batch_idx, batch_entries in enumerate(batches):
                if len(batch_entries) < 2:
                    only = batch_entries[0]
                    work_units.append(('single', (only['index'], only['rule'], only['route_entry'], only['refs'])))
                    continue
                batch_id_set = {entry['rule']['id'] for entry in batch_entries}
                batch_siblings = [r['name'] for r in covered_compact_rules if r['id'] not in batch_id_set]
                payload, _ = _build_batch_payload(
                    stage, batch_entries, by_position=by_position,
                    other_stage_siblings=batch_siblings, include_context=True,
                )
                if not runtime.fits(batch_draft_prompt, payload, BatchDraftOutput):
                    payload, _ = _build_batch_payload(
                        stage, batch_entries, by_position=by_position,
                        other_stage_siblings=batch_siblings, include_context=False,
                    )
                if runtime.fits(batch_draft_prompt, payload, BatchDraftOutput):
                    work_units.append(('batch', (stage, batch_idx, batch_entries, payload)))
                else:
                    for entry in batch_entries:
                        work_units.append(('single', (entry['index'], entry['rule'], entry['route_entry'], entry['refs'])))

        def run_unit(unit):
            kind, arg = unit
            if kind == 'spec':
                index, spec_future = arg
                return [(index, spec_future.result())]
            if kind == 'single':
                index, rule, route_entry, refs = arg
                return [(index, execute_single_topic(index, rule, route_entry, refs))]

            # kind == 'batch'
            stage, batch_idx, batch_entries, batch_payload = arg
            batch_ids = [e['rule']['id'] for e in batch_entries]
            batch_key = f'{prefix}/draft-batch/{sha256(f"{stage}:{batch_idx}:{batch_ids}".encode()).hexdigest()[:16]}'
            resolved: dict[int, dict] = {}
            failed_entries: list[dict] = []
            batch_err_reason = ''
            try:
                raw_output = _call_minutes(
                    runtime, batch_key, batch_draft_prompt, batch_payload, BatchDraftOutput,
                    capability='minutes_compose',
                )
                output = (
                    raw_output
                    if isinstance(raw_output, BatchDraftOutput)
                    else BatchDraftOutput.model_validate(
                        raw_output.model_dump() if hasattr(raw_output, 'model_dump') else raw_output
                    )
                )
            except Exception as exc:
                err_code = getattr(exc, 'code', None)
                can_timeout_fallback = err_code == 'MODEL_TIMEOUT' and _has_remaining_budget(runtime, min_seconds=15.0)
                if (
                    not isinstance(exc, ValidationError)
                    and err_code not in ('MODEL_INVALID_OUTPUT', 'MODEL_OUTPUT_LIMIT')
                    and not can_timeout_fallback
                ):
                    raise
                batch_err_reason = f'{type(exc).__name__}:{err_code or "schema"}'
                failed_entries = list(batch_entries)
            else:
                by_tid: dict[str, list] = {}
                for topic_draft in output.topics:
                    by_tid.setdefault(topic_draft.topic_id, []).append(topic_draft)
                for entry in batch_entries:
                    tid = entry['rule']['id']
                    matched = by_tid.get(tid)
                    if not matched or len(matched) != 1:
                        failed_entries.append(entry)
                        batch_err_reason = batch_err_reason or f'missing_or_dup_topic:{tid}'
                        continue
                    presented = Presented(entry['citable'], sources)
                    valid, errors = _validate_draft_output(
                        DraftOutput(blocks=matched[0].blocks),
                        presented,
                        required=entry['refs'],
                        supplement_required=entry['supp_req'],
                        salvage=False,
                        topic_label=entry['rule']['name'],
                    )
                    if errors:
                        failed_entries.append(entry)
                        batch_err_reason = batch_err_reason or f'topic_validation:{tid}'
                    else:
                        res = {'blocks': valid}
                        runtime.memo(entry['vkey'], lambda r=res: r)
                        resolved[entry['index']] = res

            if failed_entries:
                log.warning(
                    'minutes_batch_draft_fallback stage=%s total=%d failed=%d reason=%s',
                    stage, len(batch_entries), len(failed_entries), batch_err_reason or 'validation',
                )
                fallback_results = ordered_parallel(
                    failed_entries,
                    lambda e: (e['index'], execute_single_topic(e['index'], e['rule'], e['route_entry'], e['refs'])),
                    limit=min(parallel_limit, len(failed_entries)),
                )
                for idx, res in fallback_results:
                    resolved[idx] = res
            return [(e['index'], resolved[e['index']]) for e in batch_entries]

        unit_outputs = ordered_parallel(work_units, run_unit, limit=parallel_limit)
        for pairs in unit_outputs:
            for index, res in pairs:
                topic_results[index] = res

        finalized = [res if res is not None else {'blocks': []} for res in topic_results]
        errors = [res['error'] for res in finalized if 'error' in res]
        if errors:
            chosen = next((e for e in errors if e['code'] == 'INVALID_EVIDENCE'), errors[0])
            raise MinutesError(chosen['code'], chosen['message'], retryable=chosen['retryable'])
        return {'topics': finalized}

    def build_document():
        routed_data = runtime.memo(f'{prefix}/routed', compute_routed)
        drafted_data = runtime.memo(f'{prefix}/drafted', lambda: compute_drafted(routed_data))
        routed = routed_data['routes']
        eff_required = routed_data['effective_required']
        items: list[tuple[dict | None, dict, list[dict]]] = [
            (rule, routed[rule['id']], eff_required.get(rule['id'], []))
            for rule in covered_compact_rules
        ]
        items.append((None, routed['__other__'], []))
        stage_order = [rule['sopStage'] for rule in compact_rules]
        return {
            'title': f"{meeting_info['flight_no']} 航前协作会议纪要",
            'generated_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
            'meeting_info': dict(meeting_info),
            'sections': _assemble(items, drafted_data['topics'], 'main', covered_ids=covered_ids, stage_order=stage_order),
            'supplement_sections': _assemble(
                items, drafted_data['topics'], 'supplement', covered_ids=covered_ids, stage_order=stage_order,
            ),
        }

    return runtime.memo(document_key, build_document)
