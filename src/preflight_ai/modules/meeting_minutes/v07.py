from datetime import datetime, timezone
from hashlib import sha256
import inspect
import json
import logging
from threading import Lock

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
    _extract_sentence_excerpt,
    _validate_qa_turns,
    address,
    build_draft_prompt,
    build_draft_retry_prompt,
    build_route_prompt,
    build_route_retry_prompt,
    convert_block_to_paragraph,
    find_ungrounded_facts,
    normalize_evidence,
    order,
    public_block,
    strip_ungrounded_sentences,
    text_bigram_overlap,
)
from ._v07_coverage import (
    covered_rule_ids,
    final_contexts,
    final_explanations,
    locked_sources,
    review_anchors,
    supplement_rule_ids,
)

log = logging.getLogger(__name__)
_PREFIX = 'minutes/v12'
_OTHER = '其他会议事项'
_SHORT_ANCHOR_QUOTE_CHARS = 200
_BACKFILL_MIN_CHARS = 25
_MACRO_DEDUP_MIN_OVERLAP = 0.40
_DEFAULT_SOFT_BUDGET = 40
_MACRO_OVERVIEW_KEYWORDS = ('航班信息', '重点风险识别', '航班概况', '总体概况')
_MINUTES_RETRY_POLICY = RetryPolicy(
    max_retries=3,
    base_delay=0.5,
    max_delay=2.0,
    min_remaining_seconds=2.0,
)


class _MinutesBudgetExhausted(Exception):
    """Internal signal when the minutes-stage soft call budget is reached."""


class _MinutesBudget:
    """Thread-safe soft call budget for a single minutes generate() invocation (excludes final_review)."""

    def __init__(self, limit: int = _DEFAULT_SOFT_BUDGET):
        self.limit = max(1, int(limit))
        self._lock = Lock()
        self._used = 0
        self._pending_required = 0

    def set_pending_required(self, count: int) -> None:
        with self._lock:
            self._pending_required = max(0, int(count))

    def mark_required_started(self) -> None:
        with self._lock:
            if self._pending_required > 0:
                self._pending_required -= 1

    @property
    def used(self) -> int:
        with self._lock:
            return self._used

    def remaining(self) -> int:
        with self._lock:
            return max(0, self.limit - self._used)

    def can_retry(self) -> bool:
        with self._lock:
            rem = self.limit - self._used
            return rem > 0 and rem > self._pending_required

    def can_backfill(self) -> bool:
        with self._lock:
            return (self.limit - self._used) >= 2

    def try_consume(self, *, reserve_for_required: bool = False, is_required_initial: bool = False) -> bool:
        with self._lock:
            rem = self.limit - self._used
            if rem <= 0:
                return False
            if reserve_for_required and rem <= self._pending_required:
                return False
            self._used += 1
            if is_required_initial and self._pending_required > 0:
                self._pending_required -= 1
            return True


def _resolve_soft_budget(runtime) -> _MinutesBudget:
    raw = getattr(runtime, 'minutes_soft_budget', _DEFAULT_SOFT_BUDGET)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0:
        return _MinutesBudget(_DEFAULT_SOFT_BUDGET)
    return _MinutesBudget(int(raw))


def _minutes_retry_backoff(runtime, attempt: int, *, budget: _MinutesBudget | None = None) -> bool:
    """Bounded backoff before route/draft validation retries; skips cleanly on bare test doubles or low soft budget."""
    if budget is not None and not budget.can_retry():
        return False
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


def _context_limit() -> MinutesError:
    return MinutesError('MODEL_CONTEXT_LIMIT', 'Minutes cannot read all required sources within the configured context')


def _cached_memo(runtime, key: str):
    """Best-effort read-only memo check so already-verified topics are not re-drafted on rerun."""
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


def _call_minutes(runtime, key: str, prompt: str, payload: dict, schema, *,
                  capability: str = 'minutes_compose',
                  budget: _MinutesBudget | None = None,
                  reserve_for_required: bool = False,
                  is_required_initial: bool = False):
    if budget is not None and not budget.try_consume(
        reserve_for_required=reserve_for_required,
        is_required_initial=is_required_initial,
    ):
        raise _MinutesBudgetExhausted()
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
    keys = ('id', 'name', 'sopStage', 'itemCategory', 'ruleType', 'riskLevel', 'coverageMode', 'recognitionPoints')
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
    if rule.get('id') == 'sop-base-07':
        return True
    if rule.get('ruleType') == 'dynamic':
        return False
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
    specialized_sole_supp_positions: set[tuple[str, int]] = set()
    for sid in specialized_ids:
        # Only trust authoritative final_coverage anchors of specialized rules (never unvalidated Stage 1 routes).
        sid_supp_pos: set[tuple[str, int]] = set()
        for ref in required.get(sid, ()):
            pos = (ref['phase'], ref['seq'])
            specialized_positions.add(pos)
            if ref['phase'] == 'supplement':
                sid_supp_pos.add(pos)
        if len(sid_supp_pos) == 1:
            specialized_sole_supp_positions.update(sid_supp_pos)

    effective_required: dict[str, list[dict]] = {}
    optional_anchors: dict[str, list[dict]] = {}
    for rule in covered_rules:
        ident = rule['id']
        refs = list(required.get(ident, ()))
        if not _is_macro_overview_rule(rule) or not specialized_positions:
            effective_required[ident] = refs
            optional_anchors[ident] = []
            continue
        main_refs = [ref for ref in refs if ref['phase'] == 'main']
        supp_refs = [ref for ref in refs if ref['phase'] == 'supplement']
        kept_main = [ref for ref in main_refs if (ref['phase'], ref['seq']) not in specialized_positions]
        demoted_main = [ref for ref in main_refs if (ref['phase'], ref['seq']) in specialized_positions]
        kept_supp = [ref for ref in supp_refs if (ref['phase'], ref['seq']) not in specialized_positions]
        demoted_supp = [ref for ref in supp_refs if (ref['phase'], ref['seq']) in specialized_positions]
        if not kept_supp and supp_refs:
            # Per-phase retention: keep earliest supplement anchor unless it duplicates a specialized rule's sole supplement point.
            non_sole = [ref for ref in supp_refs if (ref['phase'], ref['seq']) not in specialized_sole_supp_positions]
            if non_sole:
                chosen = non_sole[0]
                kept_supp = [chosen]
                demoted_supp = [ref for ref in supp_refs if ref is not chosen]
        kept = [*kept_main, *kept_supp]
        demoted = [*demoted_main, *demoted_supp]
        if not kept and refs:
            # Always keep at least one authoritative anchor so a covered macro rule never collapses to blocks=[].
            kept = [refs[0]]
            demoted = refs[1:]
        effective_required[ident] = kept
        optional_anchors[ident] = demoted
        if demoted:
            # Keep routed_main / routed_supp intact so macro overview rules retain access to
            # multi-topic flight/route/aircraft/pax/weather segments via citable + optional_anchors.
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
    unknown_rule_ids: list[str] = []
    for entry in output.routes:
        if entry.rule_id is None and not include_other:
            continue
        if entry.rule_id in ignored_rule_ids:
            # Pass through valid main seqs so generate() reclaims uncovered-rule segments to __other__.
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
            unknown_rule_ids.append(str(entry.rule_id))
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
    if unknown_rule_ids:
        if salvage_invalid_seqs and cleaned:
            hashes = [sha256(u.encode('utf-8')).hexdigest()[:8] for u in unknown_rule_ids[:5]]
            log.warning(
                'minutes_route_salvaged_unknown_rule_ids dropped=%d hashes=%s',
                len(unknown_rule_ids), hashes,
            )
        else:
            errors.append(('MODEL_INVALID_OUTPUT', '存在未知或越界 rule_id（仅允许输入 rules[*].id）'))
    return cleaned, errors


def _route_window(runtime, work_key: str, rules: list[dict], include_other: bool,
                  window: list[dict], required: dict[str, list[dict]], *,
                  ignored_rule_ids: set[str] | frozenset[str] = frozenset(),
                  route_prompt: str = ROUTE_PROMPT,
                  route_retry_prompt: str = ROUTE_RETRY_PROMPT,
                  budget: _MinutesBudget | None = None) -> dict:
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
                salvage_invalid_seqs: bool = False,
                reserve_for_required: bool = False) -> tuple[list[dict], list[tuple[str, str]]]:
        try:
            output = _call_minutes(
                runtime, call_key, call_prompt, call_payload, RouteOutput,
                capability='minutes_route', budget=budget, reserve_for_required=reserve_for_required,
            )
        except _MinutesBudgetExhausted:
            log.warning('minutes_route_soft_budget_exhausted work_key=%s', call_key)
            return [], [('MODEL_INVALID_OUTPUT', '纪要阶段软调用预算耗尽')]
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
        if not _minutes_retry_backoff(runtime, retry_idx, budget=budget):
            break
        is_final_retry = retry_idx == len(retry_keys) - 1
        cleaned, errors = attempt(
            current_retry_key, retry_prompt, retry_payload,
            salvage_invalid_seqs=is_final_retry, reserve_for_required=True,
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


def _is_qa_boundary_pair(prev_seg: dict, next_seg: dict) -> bool:
    """Detect adjacent Q->A speaker-alternating pair that should not be split across draft windows (M10d)."""
    if prev_seg.get('phase') != next_seg.get('phase'):
        return False
    prev_spk = prev_seg.get('speaker_ref')
    next_spk = next_seg.get('speaker_ref')
    if prev_spk is not None and next_spk is not None and prev_spk != next_spk:
        return True
    prev_text = prev_seg.get('text') or ''
    return '？' in prev_text or '?' in prev_text


def _window_scoped_base_payload(
    base_payload: dict,
    win: list[dict],
    win_required: list[dict],
    *,
    main_seqs: list[int],
    supp_seqs: list[int],
    visible_optional: list[dict] | None = None,
) -> dict:
    """Scope coverage_evidence, routed_seqs, and optional_anchors strictly to the segments in win (M10d)."""
    win_positions = {(seg['phase'], seg['seq']) for seg in win}
    scoped = {
        **base_payload,
        'coverage_evidence': _light_coverage_evidence(win_required),
        'routed_seqs': {
            'main': [s for s in main_seqs if ('main', s) in win_positions],
            'supplement': [s for s in supp_seqs if ('supplement', s) in win_positions],
        },
    }
    if visible_optional is not None:
        win_opt = [ref for ref in visible_optional if (ref['phase'], ref['seq']) in win_positions]
        if win_opt:
            scoped['optional_anchors'] = _light_coverage_evidence(win_opt)
        else:
            scoped.pop('optional_anchors', None)
    return scoped


def _retry_margin_payload(win_base: dict, win: list[dict], win_required: list[dict]) -> dict:
    """Representative retry payload for M10c fits margin reservation."""
    return {
        **win_base,
        'operation': 'minutes_draft_retry',
        'validation_errors': ['重试校验反馈占位：请核对引用段号、原文锚点并完整覆盖终审必需依据段址。'] * 3,
        'valid_seqs': _valid_seqs(win),
        'missing_required_anchors': [{'phase': r['phase'], 'seq': r['seq']} for r in win_required],
        'segments': _llm_segments(win),
    }


def _topic_segments(runtime, prompt: str, payload: dict, main_seqs: list[int], supplement_seqs: list[int],
                    required: list[dict], by_position: dict, *,
                    visible_optional: list[dict] | None = None,
                    draft_retry_prompt: str = DRAFT_RETRY_PROMPT) -> tuple[list[list[dict]], list[dict]]:
    """Plan citable segment windows with retry-feedback margin (M10c) and Q->A boundary preservation (M10d)."""
    citable, context = _collect_citable_and_context(main_seqs, supplement_seqs, required, by_position)
    if not citable:
        return [], []

    def window_fits(win: list[dict], *, require_retry_margin: bool = True) -> bool:
        win_req = _scope_required(win, required)
        win_base = _window_scoped_base_payload(
            payload, win, win_req,
            main_seqs=main_seqs, supp_seqs=supplement_seqs, visible_optional=visible_optional,
        )
        if not runtime.fits(prompt, {**win_base, 'segments': _llm_segments(win)}, DraftOutput):
            return False
        if require_retry_margin and len(win) > 1:
            return runtime.fits(draft_retry_prompt, _retry_margin_payload(win_base, win, win_req), DraftOutput)
        return True

    if context:
        with_ctx = {**payload, 'segments': _llm_segments(citable), 'context_segments': _llm_segments(context)}
        if runtime.fits(prompt, with_ctx, DraftOutput) and window_fits(citable, require_retry_margin=True):
            return [citable], context

    if window_fits(citable, require_retry_margin=True):
        return [citable], []

    windows: list[list[dict]] = []
    current: list[dict] = []
    for seg in citable:
        candidate = [*current, seg]
        if window_fits(candidate, require_retry_margin=True):
            current = candidate
            continue
        if not current or not window_fits([seg], require_retry_margin=False):
            raise _context_limit()
        if len(current) >= 2 and _is_qa_boundary_pair(current[-1], seg) and window_fits([current[-1], seg], require_retry_margin=True):
            windows.append(current[:-1])
            current = [current[-1], seg]
        else:
            windows.append(current)
            current = [seg]
    if current:
        windows.append(current)
    if not windows:
        raise _context_limit()
    return windows, []


def _validate_draft_output(output: DraftOutput, presented: Presented, *,
                           required: list[dict], supplement_required: bool,
                           salvage: bool = False, topic_label: str = '',
                           is_macro: bool = False,
                           has_citable: bool = False,
                           allow_empty: bool = False,
                           asr_glossary: dict[str, str] | None = None,
                           meeting_info: dict | None = None) -> tuple[list[dict], list[tuple[str, str]]]:
    valid: list[dict] = []
    errors: list[tuple[str, str]] = []
    required_positions = {(ref['phase'], ref['seq']) for ref in required}
    for idx, block in enumerate(output.blocks):
        if block.phase == 'supplement' and not supplement_required:
            errors.append(('INVALID_EVIDENCE', f'第 {idx + 1} 个块非法：supplement_required 为 false 时禁止输出 supplement 块'))
            continue
        try:
            public = public_block(block, presented)
        except MinutesError as exc:
            if salvage:
                log.warning(
                    'minutes_draft_block_rejected topic=%s block_idx=%d code=%s detail=%s',
                    topic_label, idx + 1, exc.code, str(exc)[:120],
                )
            errors.append((exc.code, f'第 {idx + 1} 个块校验失败：{exc}'))
            continue

        # M10a: Macro overview rules must deterministically output paragraph only.
        if is_macro and public['kind'] in ('qa', 'case'):
            log.info(
                'minutes_macro_block_converted_to_paragraph topic=%s orig_kind=%s',
                topic_label, public['kind'],
            )
            public = convert_block_to_paragraph(public)

        # M2: Real-answer QA deterministic validation & degradation (no extra LLM call).
        if public['kind'] == 'qa':
            public = _validate_qa_turns(
                public, presented.sources,
                asr_glossary=asr_glossary,
                required_positions=required_positions,
                shared_positions=presented.shared_positions,
            )

        # M3: Deterministic factual-anchoring check against cited evidence augmented with same-phase topic citable segments.
        same_phase_citable = [
            {'phase': p, 'segment_id': ident, 'seq': seq, 'quote': text}
            for p, ident, seq, text in presented.citable_entries
            if p == block.phase
        ]
        ungrounded = find_ungrounded_facts(
            public, presented.sources,
            asr_glossary=asr_glossary, meeting_info=meeting_info, extra_evidence=same_phase_citable,
        )
        if ungrounded:
            if salvage:
                cleaned = strip_ungrounded_sentences(
                    public, presented.sources,
                    asr_glossary=asr_glossary, meeting_info=meeting_info, extra_evidence=same_phase_citable,
                )
                if cleaned is not None:
                    log.warning(
                        'minutes_factual_hallucination_stripped topic=%s tokens=%s',
                        topic_label, ungrounded,
                    )
                    valid.append(cleaned)
                else:
                    log.warning(
                        'minutes_factual_hallucination_dropped_block topic=%s tokens=%s',
                        topic_label, ungrounded,
                    )
                    errors.append((
                        'INVALID_EVIDENCE',
                        f'第 {idx + 1} 个块包含原文未提及的事实/数字/专名（{", ".join(ungrounded)}）',
                    ))
                continue
            errors.append((
                'INVALID_EVIDENCE',
                f'第 {idx + 1} 个块包含原文未提及的事实/数字/专名（{", ".join(ungrounded)}），'
                '请严格依据已引用 segments 原文修改并删除未提及细节',
            ))
            continue

        valid.append(public)

    # M7: Reject unexpected empty blocks when citable segments or required anchors exist.
    if not output.blocks and (has_citable or required):
        if required:
            errors.append(('MODEL_INVALID_OUTPUT', 'EMPTY_DRAFT: 本议题存在终审必需依据，禁止返回空 blocks 列表'))
        elif allow_empty:
            pass
        elif salvage:
            log.warning('minutes_draft_empty_accepted topic=%s', topic_label)
            return [], []
        else:
            errors.append(('MODEL_INVALID_OUTPUT', 'EMPTY_DRAFT: 本议题存在可引用发言段，不得返回空 blocks 列表'))

    missing_anchors = _missing_required_anchors(valid, required)
    for anchor in missing_anchors:
        errors.append((
            'INVALID_EVIDENCE',
            f'缺少终审必需依据段址 ({anchor["phase"]}, seq={anchor["seq"]}) 的纪要引用',
        ))

    if salvage and errors and not missing_anchors and (valid or not required):
        if not valid and not required and has_citable:
            log.warning('minutes_draft_empty_accepted topic=%s', topic_label)
        else:
            dropped = len(output.blocks) - len(valid)
            log.warning(
                'minutes_draft_salvaged_blocks topic=%s valid=%d dropped=%d errors=%s',
                topic_label, len(valid), dropped, '; '.join(msg for _, msg in errors[:3]),
            )
        return valid, []
    return valid, errors


def _build_degraded_fallback_blocks(
    required: list[dict],
    *,
    supplement_required: bool,
    sources: dict,
    explanation: str = '',
    topic_label: str = '',
    shared_positions: set[tuple[str, int]] | None = None,
) -> list[dict]:
    """M7 deterministic paragraph fallback built ONLY from verified required anchor excerpts (never copies rule explanation)."""
    _ = explanation  # Intentionally unused: explanation can quote rule-description examples absent from transcript.
    by_phase: dict[str, list[dict]] = {'main': [], 'supplement': []}
    seen_addr: set[tuple[str, str, int]] = set()
    shared = shared_positions or set()
    for ref in required:
        phase = ref['phase']
        if phase == 'supplement' and not supplement_required:
            continue
        addr = address(ref)
        if addr in seen_addr:
            continue
        seen_addr.add(addr)
        src = sources.get(addr)
        quote = ref.get('quote', '')
        if isinstance(src, dict) and src.get('text'):
            src_text = src['text']
            pos = src_text.find(quote) if quote else -1
            if pos >= 0:
                prefer_sent = (phase, ref['seq']) in shared
                quote = _extract_sentence_excerpt(
                    src_text, pos, pos + len(quote), prefer_sentence_window=prefer_sent,
                )
            elif len(src_text) <= 260:
                quote = src_text.strip()
            else:
                quote = _extract_sentence_excerpt(src_text, 0, min(len(src_text), 120))
        norm_ref = normalize_evidence(
            {'phase': phase, 'segment_id': ref['segment_id'], 'seq': ref['seq'], 'quote': quote},
            sources,
        )
        by_phase[phase].append(norm_ref)

    blocks: list[dict] = []
    for phase in ('main', 'supplement'):
        refs = sorted(by_phase[phase], key=order)
        if not refs:
            continue
        snippets = [r['quote'].strip() for r in refs if r.get('quote', '').strip()]
        joined_snippets = '；'.join(snippets)
        if len(joined_snippets) > 260:
            joined_snippets = joined_snippets[:257] + '…'
        if joined_snippets:
            text = f'围绕{topic_label}，会上要点如下：{joined_snippets}' if topic_label else joined_snippets
        else:
            text = f'会上已涉及{topic_label or "本议题"}相关要求。'
        blocks.append({
            'kind': 'paragraph',
            'text': text,
            'evidence': refs,
        })
    return blocks


def _draft_window(runtime, draft_key: str, retry_key: str, base_payload: dict,
                  win_citable: list[dict], win_required: list[dict], *,
                  supplement_required: bool, sources: dict, rule: dict | None,
                  context_segments: list[dict] | None = None,
                  draft_prompt: str = DRAFT_PROMPT,
                  draft_retry_prompt: str = DRAFT_RETRY_PROMPT,
                  asr_glossary: dict[str, str] | None = None,
                  budget: _MinutesBudget | None = None,
                  explanation: str = '',
                  allow_empty: bool = False,
                  shared_positions: set[tuple[str, int]] | None = None,
                  meeting_info: dict | None = None,
                  required_slot_pending: list[bool] | None = None) -> dict:
    win_base = {**base_payload, 'coverage_evidence': _light_coverage_evidence(win_required)}
    payload = {**win_base, 'segments': _llm_segments(win_citable)}
    if context_segments:
        payload['context_segments'] = _llm_segments(context_segments)
    # Pass ±1 context_segments separately for controlled Stage 1.5 verbatim-anchor promotion.
    presented = Presented(win_citable, sources, context_segments=context_segments, shared_positions=shared_positions)
    topic_label = rule['name'] if rule is not None else _OTHER
    is_macro = _is_macro_overview_rule(rule)
    has_citable = bool(win_citable)
    budget_hit = False

    def attempt(call_key: str, call_prompt: str, call_payload: dict, *,
                salvage: bool = False,
                reserve_for_required: bool = False,
                call_presented: Presented = presented) -> tuple[list[dict], list[tuple[str, str]], DraftOutput | None]:
        nonlocal budget_hit
        claim_required_initial = False
        if not reserve_for_required and required_slot_pending and required_slot_pending[0]:
            required_slot_pending[0] = False
            claim_required_initial = True
        try:
            output = _call_minutes(
                runtime, call_key, call_prompt, call_payload, DraftOutput,
                budget=budget, reserve_for_required=reserve_for_required,
                is_required_initial=claim_required_initial,
            )
        except _MinutesBudgetExhausted:
            if claim_required_initial and budget is not None:
                budget.mark_required_started()
            budget_hit = True
            log.warning('minutes_draft_soft_budget_exhausted work_key=%s topic=%s', call_key, topic_label)
            return [], [('SOFT_BUDGET_EXHAUSTED', '纪要阶段软调用预算耗尽')], None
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
            salvage=salvage, topic_label=topic_label, is_macro=is_macro,
            has_citable=has_citable, allow_empty=allow_empty, asr_glossary=asr_glossary,
            meeting_info=meeting_info,
        )
        return valid, errors, output

    valid, errors, prev_output = attempt(draft_key, draft_prompt, payload, salvage=False, reserve_for_required=False)
    if not errors:
        return {'blocks': valid}

    # Up to 3 targeted rewrite retries for this window with explicit validation feedback and bounded backoff.
    retry_keys = (retry_key, f'{retry_key}:2', f'{retry_key}:3')
    if not budget_hit:
        for retry_idx, current_retry_key in enumerate(retry_keys):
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
            if context_segments:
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
                # M10c: Do not crash the document with MODEL_CONTEXT_LIMIT on retry overflow; fall back to salvage/M7.
                log.warning('minutes_draft_retry_context_limit work_key=%s topic=%s', current_retry_key, topic_label)
                break

            if not _minutes_retry_backoff(runtime, retry_idx, budget=budget):
                break
            is_final_retry = retry_idx == len(retry_keys) - 1
            retry_presented = (
                presented
                if ('context_segments' in retry_payload or not context_segments)
                else Presented(win_citable, sources, shared_positions=shared_positions)
            )
            valid, errors, prev_output = attempt(
                current_retry_key, draft_retry_prompt, retry_payload,
                salvage=is_final_retry, reserve_for_required=True, call_presented=retry_presented,
            )
            if not errors:
                return {'blocks': valid}
            if budget_hit:
                break

    # Try salvage if valid blocks already cover all required anchors (e.g., retry stopped early by budget/context).
    missing_final = _missing_required_anchors(valid, win_required)
    if not missing_final and (valid or (not win_required and allow_empty)):
        if valid:
            log.warning(
                'minutes_draft_salvaged_blocks topic=%s valid=%d reason=%s',
                topic_label, len(valid), '; '.join(msg for _, msg in errors[:3]),
            )
        return {'blocks': valid}

    if any(c == 'SOFT_BUDGET_EXHAUSTED' for c, _ in errors):
        code = 'SOFT_BUDGET_EXHAUSTED'
    elif any(c == 'INVALID_EVIDENCE' for c, _ in errors):
        code = 'INVALID_EVIDENCE'
    elif any(c == 'MODEL_OUTPUT_LIMIT' for c, _ in errors):
        code = 'MODEL_OUTPUT_LIMIT'
    else:
        code = 'MODEL_INVALID_OUTPUT'

    # M7/M8: Never fail the whole minutes document on topic draft failure; emit deterministic degraded fallback blocks.
    if win_required:
        missing_keys = {(a['phase'], a['seq']) for a in missing_final}
        missing_refs = [r for r in win_required if (r['phase'], r['seq']) in missing_keys]
        fallback_blocks = _build_degraded_fallback_blocks(
            missing_refs or win_required,
            supplement_required=supplement_required,
            sources=sources,
            explanation=explanation,
            topic_label=topic_label,
            shared_positions=shared_positions,
        )
        combined_blocks = [*valid, *fallback_blocks] if (valid and missing_refs) else fallback_blocks
        log.warning(
            'minutes_topic_degraded_fallback topic=%s rule_id=%s code=%s fallback_blocks=%d',
            topic_label, rule['id'] if rule is not None else '__other__', code, len(fallback_blocks),
        )
        return {'blocks': combined_blocks, 'degraded': True, 'degraded_reason': code}

    log.warning(
        'minutes_topic_degraded_empty topic=%s rule_id=%s code=%s',
        topic_label, rule['id'] if rule is not None else '__other__', code,
    )
    return {'blocks': valid, 'degraded': True, 'degraded_reason': code}


def _draft_topic(runtime, draft_key: str, retry_key: str, rule: dict | None,
                 route_entry: dict, required: list[dict], *,
                 supplement_required: bool, final_review: dict | None,
                 sources: dict, by_position: dict,
                 optional_anchors: list[dict] | None = None,
                 sibling_covered_topics: list[str] | None = None,
                 draft_prompt: str = DRAFT_PROMPT,
                 draft_retry_prompt: str = DRAFT_RETRY_PROMPT,
                 asr_glossary: dict[str, str] | None = None,
                 budget: _MinutesBudget | None = None,
                 explanation: str = '',
                 allow_empty: bool = False,
                 shared_positions: set[tuple[str, int]] | None = None,
                 meeting_info: dict | None = None,
                 required_slot_pending: list[bool] | None = None) -> dict:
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
        visible_optional=visible_optional, draft_retry_prompt=draft_retry_prompt,
    )
    if not windows:
        return {'blocks': []}
    if len(windows) == 1:
        return _draft_window(
            runtime, draft_key, retry_key, base_payload, windows[0], required,
            supplement_required=supplement_required, sources=sources, rule=rule,
            context_segments=context or None, draft_prompt=draft_prompt, draft_retry_prompt=draft_retry_prompt,
            asr_glossary=asr_glossary, budget=budget, explanation=explanation,
            allow_empty=allow_empty, shared_positions=shared_positions,
            meeting_info=meeting_info, required_slot_pending=required_slot_pending,
        )

    combined: list[dict] = []
    degraded = False
    for i, win in enumerate(windows):
        win_draft_key = f'{draft_key}:w{i}'
        win_retry_key = f'{retry_key}:w{i}'
        win_required = _scope_required(win, required)
        win_base_payload = _window_scoped_base_payload(
            base_payload, win, win_required,
            main_seqs=main_seqs, supp_seqs=supp_seqs, visible_optional=visible_optional,
        )
        res = runtime.memo(
            win_draft_key,
            lambda dk=win_draft_key, rk=win_retry_key, wbp=win_base_payload, w=win, wreq=win_required: _draft_window(
                runtime, dk, rk, wbp, w, wreq,
                supplement_required=supplement_required, sources=sources, rule=rule,
                context_segments=None, draft_prompt=draft_prompt, draft_retry_prompt=draft_retry_prompt,
                asr_glossary=asr_glossary, budget=budget, explanation=explanation,
                allow_empty=allow_empty, shared_positions=shared_positions,
                meeting_info=meeting_info, required_slot_pending=required_slot_pending,
            ),
            cache_if=lambda r: not r.get('degraded'),
        )
        combined.extend(res['blocks'])
        if res.get('degraded'):
            degraded = True
    out: dict = {'blocks': combined}
    if degraded:
        out['degraded'] = True
    return out


def _dedup_macro_blocks(
    covered_rules: list[dict],
    effective_required: dict[str, list[dict]],
    sop_results: list[dict],
) -> None:
    """M6: Drop macro overview blocks that duplicate a specialized rule's fact on a specialized-required seq."""
    specialized_required_pos: set[tuple[str, int]] = set()
    specialized_texts_by_pos: dict[tuple[str, int], list[str]] = {}
    for rule, res in zip(covered_rules, sop_results):
        if _is_macro_overview_rule(rule):
            continue
        ident = rule['id']
        for ref in effective_required.get(ident, ()):
            specialized_required_pos.add((ref['phase'], ref['seq']))
        for blk in res.get('blocks') or ():
            blk_text = (blk.get('text') or '') + ' ' + ' '.join(t.get('text', '') for t in blk.get('turns') or ())
            for cite in blk.get('evidence') or ():
                specialized_texts_by_pos.setdefault((cite['phase'], cite['seq']), []).append(blk_text)

    if not specialized_required_pos:
        return

    for idx, (rule, res) in enumerate(zip(covered_rules, sop_results)):
        if not _is_macro_overview_rule(rule):
            continue
        ident = rule['id']
        macro_req_pos = {(ref['phase'], ref['seq']) for ref in effective_required.get(ident, ())}
        blocks = list(res.get('blocks') or ())
        if len(blocks) <= 1:
            continue
        # Deduplicate per phase so a macro rule's sole supplement (or main) block is never wiped to 0.
        kept: list[dict] = []
        dropped = 0
        for phase in ('main', 'supplement'):
            phase_blocks = [b for b in blocks if b.get('evidence') and b['evidence'][0].get('phase') == phase]
            if len(phase_blocks) <= 1:
                kept.extend(phase_blocks)
                continue
            kept_phase: list[dict] = []
            dropped_phase = 0
            for blk in phase_blocks:
                blk_pos = {(c['phase'], c['seq']) for c in blk.get('evidence') or ()}
                if blk_pos & macro_req_pos:
                    kept_phase.append(blk)
                    continue
                if blk_pos and blk_pos <= specialized_required_pos:
                    blk_text = (blk.get('text') or '') + ' ' + ' '.join(t.get('text', '') for t in blk.get('turns') or ())
                    peer_texts = [t for pos in blk_pos for t in specialized_texts_by_pos.get(pos, ())]
                    if any(text_bigram_overlap(blk_text, pt) >= _MACRO_DEDUP_MIN_OVERLAP for pt in peer_texts):
                        dropped_phase += 1
                        continue
                kept_phase.append(blk)
            if kept_phase:
                kept.extend(kept_phase)
                dropped += dropped_phase
            else:
                kept.extend(phase_blocks)
        if dropped and kept:
            log.info('minutes_macro_cross_topic_deduped rule_id=%s dropped=%d kept=%d', ident, dropped, len(kept))
            sop_results[idx] = {**res, 'blocks': kept}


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


def verified_topic_key_for(
    base_prefix: str,
    rule: dict | None,
    route_entry: dict,
    refs: list[dict],
    final_review: dict | None = None,
    supplement_required: bool = False,
    optional_anchors: list[dict] | None = None,
    *,
    sibling_covered_topics: list[str] | None = None,
    asr_glossary: dict[str, str] | None = None,
) -> str:
    """Stable per-topic memo key depending on rule, anchors, optional_anchors, segments, review, notes, siblings & glossary."""
    rule_id = rule['id'] if rule is not None else '__other__'
    anchor_sigs = sorted(
        (ref['phase'], ref['seq'], ref.get('segment_id', ''), ref.get('quote', ''))
        for ref in refs
    )
    opt_sigs = sorted(
        (ref['phase'], ref['seq'])
        for ref in (optional_anchors or ())
    )
    seg_sigs = {
        'main': sorted(set(route_entry.get('main_seqs', ()))),
        'supplement': sorted(set(route_entry.get('supplement_seqs', ()))) if supplement_required else [],
    }
    extra_sig = sha256(json.dumps(
        {
            'route_notes': (route_entry.get('notes') or '').strip(),
            'sibling_covered_topics': list(sibling_covered_topics or ()),
            'asr_glossary': sorted((str(k), str(v)) for k, v in (asr_glossary or {}).items()),
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(',', ':'),
    ).encode('utf-8')).hexdigest()[:16]
    deps = json.dumps(
        [rule_id, anchor_sigs, opt_sigs, seg_sigs, final_review, bool(supplement_required), extra_sig],
        sort_keys=True,
        ensure_ascii=False,
        separators=(',', ':'),
    )
    safe_id = sha256(rule_id.encode('utf-8')).hexdigest()[:12]
    return f'{base_prefix}/verified/topic/{safe_id}/{sha256(deps.encode()).hexdigest()}'


def generate(*, runtime, rules: list[dict], segments: list[dict], meeting_info: dict,
             main_baseline: dict, final_coverage: dict, align_final_evidence: bool = False,
             retry_generation: int = 0, asr_glossary: dict[str, str] | None = None) -> dict:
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
    originally_omitted = set(main_baseline['omitted_rule_ids'])
    contexts = final_contexts(main_baseline, final_coverage)
    explanations = final_explanations(final_coverage)
    budget = _resolve_soft_budget(runtime)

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

    def explanation_for(rule: dict | None) -> str:
        if rule is None:
            return ''
        return explanations.get(rule['id'], '')

    def sibling_topics_for(rule: dict | None) -> list[str]:
        if rule is None:
            return []
        return [r['name'] for r in covered_compact_rules if r['id'] != rule['id']]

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
                            budget=budget,
                        )
                    except MinutesError as exc:
                        return {'error': {'code': exc.code, 'message': str(exc), 'retryable': exc.retryable}}

                return runtime.memo(verified_key, execute_window, cache_if=lambda res: 'error' not in res)

            results = ordered_parallel(items, run_window, limit=parallel_limit)
            for result in results:
                if 'error' in result:
                    err = result['error']
                    raise MinutesError(err['code'], err['message'], retryable=err['retryable'])
            # M1: Only suppress stray main routes for rules originally omitted in main_baseline with no main final anchors.
            pure_supplement_ids = {
                ident for ident in (supplement_allowed & originally_omitted)
                if not any(ref['phase'] == 'main' for ref in raw_required.get(ident, ()))
            } if align_final_evidence else set()
            for result in results:
                for entry in result['routes']:
                    ident = entry['rule_id']
                    if ident is not None and ident not in covered_ids:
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

        # Flow uncovered-rule routed segments to __other__, then deduct all segments claimed by covered rules.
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

        sop_items: list[tuple[dict, dict, list[dict]]] = [
            (rule, routed[rule['id']], eff_required.get(rule['id'], []))
            for rule in covered_compact_rules
        ]

        # M10h: Identify segments shared across >= 2 covered topics so quotes prefer focused anchor-sentence windows.
        pos_owners: dict[tuple[str, int], set[str]] = {}
        for rule, r_entry, refs in sop_items:
            ident = rule['id']
            supp_req = ident in supplement_allowed
            for seq in r_entry['main_seqs']:
                pos_owners.setdefault(('main', seq), set()).add(ident)
            if supp_req:
                for seq in r_entry['supplement_seqs']:
                    pos_owners.setdefault(('supplement', seq), set()).add(ident)
            for ref in refs:
                pos_owners.setdefault((ref['phase'], ref['seq']), set()).add(ident)
        shared_positions = {pos for pos, owners in pos_owners.items() if len(owners) >= 2}

        sop_results: list[dict | None] = [None] * len(sop_items)

        def execute_single_topic(index: int, rule: dict | None, route_entry: dict, refs: list[dict], *,
                                 allow_empty: bool = False,
                                 count_required_start: bool = False) -> dict:
            ident = rule['id'] if rule is not None else None
            supp_req = ident in supplement_allowed
            opt_refs = opt_anchors.get(ident, []) if ident is not None else []
            siblings = sibling_topics_for(rule)
            draft_key = f'{prefix}/draft/{index}'
            retry_key = f'{prefix}/draft-retry/{index}'
            vkey = verified_topic_key_for(
                base_prefix, rule, route_entry, refs, review_for(rule), supp_req,
                optional_anchors=opt_refs or None,
                sibling_covered_topics=siblings,
                asr_glossary=effective_glossary,
            )

            def execute_topic():
                required_slot_pending = [count_required_start]
                try:
                    return _draft_topic(
                        runtime, draft_key, retry_key, rule, route_entry, refs,
                        supplement_required=supp_req, final_review=review_for(rule),
                        sources=sources, by_position=by_position,
                        optional_anchors=opt_refs or None,
                        sibling_covered_topics=siblings,
                        draft_prompt=draft_prompt, draft_retry_prompt=draft_retry_prompt,
                        asr_glossary=effective_glossary, budget=budget,
                        explanation=explanation_for(rule),
                        allow_empty=allow_empty,
                        shared_positions=shared_positions,
                        meeting_info=meeting_info,
                        required_slot_pending=required_slot_pending,
                    )
                except MinutesError as exc:
                    return {'error': {'code': exc.code, 'message': str(exc), 'retryable': exc.retryable}}
                finally:
                    # Release reservation only if topic exited without ever consuming its initial call slot.
                    if required_slot_pending[0]:
                        required_slot_pending[0] = False
                        budget.mark_required_started()

            return runtime.memo(vkey, execute_topic, cache_if=lambda res: 'error' not in res and not res.get('degraded'))

        # Phase 1 of drafting: all covered SOP topics in parallel with M8 pending-required budget reservation.
        work_units: list[tuple[int, dict, dict, list[dict], bool]] = []
        pending_req = 0
        for index, (rule, route_entry, refs) in enumerate(sop_items):
            ident = rule['id']
            if ident not in covered_ids:
                sop_results[index] = {'blocks': []}
                continue
            supp_req = ident in supplement_allowed
            if not route_entry['main_seqs'] and not (supp_req and route_entry['supplement_seqs']) and not refs:
                sop_results[index] = {'blocks': []}
                continue
            opt_refs = opt_anchors.get(ident, [])
            vkey = verified_topic_key_for(
                base_prefix, rule, route_entry, refs, review_for(rule), supp_req,
                optional_anchors=opt_refs or None,
                sibling_covered_topics=sibling_topics_for(rule),
                asr_glossary=effective_glossary,
            )
            cached = _cached_memo(runtime, vkey)
            if isinstance(cached, dict) and 'error' not in cached and not cached.get('degraded'):
                sop_results[index] = cached
                continue
            has_req = bool(refs)
            if has_req:
                pending_req += 1
            work_units.append((index, rule, route_entry, refs, has_req))

        budget.set_pending_required(pending_req)

        def run_sop_unit(unit):
            index, rule, route_entry, refs, has_req = unit
            return index, execute_single_topic(index, rule, route_entry, refs, count_required_start=has_req)

        for index, res in ordered_parallel(work_units, run_sop_unit, limit=parallel_limit):
            sop_results[index] = res

        finalized_sop = [res if res is not None else {'blocks': []} for res in sop_results]
        sop_errors = [res['error'] for res in finalized_sop if 'error' in res]
        if sop_errors:
            chosen = next((e for e in sop_errors if e['code'] == 'INVALID_EVIDENCE'), sop_errors[0])
            raise MinutesError(chosen['code'], chosen['message'], retryable=chosen['retryable'])

        # M6: Cross-topic dedup for macro overview rules against specialized covered rules.
        _dedup_macro_blocks(covered_compact_rules, eff_required, finalized_sop)

        # M5: Backfill unreferenced substantive main segments (>=25 chars) into __other__ subject to M8 budget (>=2).
        referenced_pairs: set[tuple[str, int]] = set()
        for res in finalized_sop:
            for blk in res.get('blocks') or ():
                for cite in blk.get('evidence') or ():
                    referenced_pairs.add((cite['phase'], cite['seq']))

        other_entry = dict(routed['__other__'])
        orig_other_main = list(other_entry['main_seqs'])
        orig_other_set = set(orig_other_main)
        unreferenced_main = [
            seg['seq']
            for seg in inputs
            if seg['phase'] == 'main'
            and len(seg['text'].strip()) >= _BACKFILL_MIN_CHARS
            and ('main', seg['seq']) not in referenced_pairs
            and seg['seq'] not in orig_other_set
        ]
        backfill_only = False
        backfill_added = False
        if unreferenced_main:
            if budget.can_backfill():
                other_entry['main_seqs'] = sorted(orig_other_set | set(unreferenced_main))
                backfill_seqs_str = ','.join(str(s) for s in unreferenced_main)
                backfill_note = (
                    f'以下候选主会段[{backfill_seqs_str}]均未被任何已覆盖SOP议题引用，'
                    '凡含实质工作安排、安全/安保/运行/服务要求或职责分工的内容必须提炼成块输出，'
                    '切勿假定已由其他议题覆盖而跳过；仅忽略纯寒暄或无实质过渡句'
                )
                other_entry['notes'] = (
                    f'{backfill_note}；原路由提示：{other_entry["notes"]}'[:320]
                    if other_entry.get('notes') else backfill_note[:320]
                )
                backfill_added = True
                backfill_only = not orig_other_main
                log.info('minutes_backfill_scheduled seqs=%s backfill_only=%s', unreferenced_main, backfill_only)
            else:
                log.warning(
                    'minutes_backfill_skipped_budget remaining=%d unreferenced_count=%d',
                    budget.remaining(), len(unreferenced_main),
                )

        # Phase 2 of drafting: __other__ (original routed main seqs + M5 unreferenced substantive backfill).
        other_index = len(covered_compact_rules)
        if other_entry['main_seqs']:
            other_res = execute_single_topic(other_index, None, other_entry, [], allow_empty=backfill_only)
            if 'error' in other_res:
                err = other_res['error']
                raise MinutesError(err['code'], err['message'], retryable=err['retryable'])
            if backfill_added and not other_res.get('blocks'):
                log.info('minutes_backfill_empty seqs=%s', unreferenced_main)
        else:
            other_res = {'blocks': []}

        finalized = [*finalized_sop, other_res]
        all_items: list[tuple[dict | None, dict, list[dict]]] = [*sop_items, (None, other_entry, [])]
        degraded_topic_ids = [
            (rule['id'] if rule is not None else '__other__')
            for (rule, _, _), res in zip(all_items, finalized)
            if res.get('degraded')
        ]
        return {'topics': finalized, 'degraded_topic_ids': degraded_topic_ids}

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
        doc = {
            'title': f"{meeting_info['flight_no']} 航前协作会议纪要",
            'generated_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
            'meeting_info': dict(meeting_info),
            'sections': _assemble(items, drafted_data['topics'], 'main', covered_ids=covered_ids, stage_order=stage_order),
            'supplement_sections': _assemble(
                items, drafted_data['topics'], 'supplement', covered_ids=covered_ids, stage_order=stage_order,
            ),
        }
        degraded_ids = drafted_data.get('degraded_topic_ids') or []
        if degraded_ids:
            log.warning(
                'minutes_document_degraded degraded_count=%d degraded_topic_ids=%s',
                len(degraded_ids), degraded_ids,
            )
            doc['summary'] = {
                'degraded': True,
                'degraded_topic_count': len(degraded_ids),
                'degraded_topic_ids': list(degraded_ids),
            }
        return doc

    return runtime.memo(document_key, build_document)
