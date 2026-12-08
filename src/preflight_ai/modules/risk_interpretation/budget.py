from collections.abc import Sequence
from dataclasses import dataclass
import json
import re
from typing import Any

from preflight_ai.contracts.risk_interpretation import RiskInterpretRequest


_SENTENCE_BOUNDARIES = ('。', '；', '！', '？', ';')
_CLAUSE_SPLIT_RE = re.compile(r'\n{2,}')
_TERM_SPLIT_RE = re.compile(r'[\s,，。；;：:、！？!?（）()\[\]【】《》“”"\'/\\|<>]+')
_ALNUM_TOKEN_RE = re.compile(r'[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*')
_CN_SEQ_RE = re.compile(r'[\u4e00-\u9fff]{2,}')
_STOP_TERMS = frozenset({
    '风险', '提醒', '提示', '要求', '规定', '情况', '信息', '本次', '航班', '旅客',
    '乘务', '客舱', '注意', '工作', '检查', '确认', '处理', '措施', '相关', '因素',
    '规则', '条件', '异常', '问题', '重点', '服务', '安全', '运行', '准备', '操作',
})


class InputTooLargeError(ValueError):
    """Raised when mandatory fact payload exceeds the safe input UTF-8 byte budget."""


@dataclass(frozen=True)
class BudgetedContext:
    fact_payload: dict[str, Any]
    fact_bytes: int
    knowledge_content: str
    knowledge_bytes: int
    knowledge_truncated: bool
    total_bytes: int


def _utf8_len(text: str) -> int:
    return len(text.encode('utf-8'))


def _json_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def _truncate_prefix(cleaned: str, max_bytes: int) -> str:
    prefix = cleaned.encode('utf-8')[:max_bytes].decode('utf-8', errors='ignore')
    min_acceptable_bytes = max_bytes // 2

    # Priority 1: paragraph boundary (\n), avoiding collapse when only an early header has a newline
    para_pos = prefix.rfind('\n')
    if para_pos > 0:
        candidate = prefix[:para_pos].rstrip()
        if candidate and _utf8_len(candidate) >= min_acceptable_bytes:
            return candidate

    # Priority 2: sentence boundary (。 / ； / ！ / ？ / ;)
    sent_pos = max((prefix.rfind(ch) for ch in _SENTENCE_BOUNDARIES), default=-1)
    if sent_pos >= 0:
        candidate = prefix[: sent_pos + 1].rstrip()
        if candidate and _utf8_len(candidate) >= min_acceptable_bytes:
            return candidate

    # Fallback: clean UTF-8 boundary
    return prefix.rstrip()


def _extract_query_terms(keywords: Sequence[str]) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        norm = tok.strip().lower()
        if len(norm) < 2 or norm in _STOP_TERMS or norm in seen:
            return
        seen.add(norm)
        terms.append(norm)

    for raw in keywords:
        if not isinstance(raw, str) or not raw.strip():
            continue
        for chunk in _TERM_SPLIT_RE.split(raw):
            chunk = chunk.strip()
            if not chunk:
                continue
            for alnum in _ALNUM_TOKEN_RE.findall(chunk):
                if len(alnum) >= 2:
                    _add(alnum)
            for cn in _CN_SEQ_RE.findall(chunk):
                if len(cn) <= 6:
                    _add(cn)
                # Generate compact 2-4 char sliding sub-terms for compound Chinese domain phrases.
                for n in (4, 3, 2):
                    if len(cn) >= n:
                        for idx in range(0, len(cn) - n + 1):
                            _add(cn[idx : idx + n])
                            if len(terms) >= 80:
                                return terms
        if len(terms) >= 80:
            break
    return terms


def _split_knowledge_blocks(cleaned: str, max_bytes: int) -> list[str]:
    raw_blocks = [b.strip() for b in _CLAUSE_SPLIT_RE.split(cleaned) if b.strip()]
    if len(raw_blocks) <= 1:
        raw_blocks = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if len(raw_blocks) <= 1:
        return raw_blocks

    # Further split oversized multi-line paragraphs so a single huge paragraph doesn't starve relevant clauses.
    target_block_bytes = max(256, max_bytes // 2)
    blocks: list[str] = []
    for block in raw_blocks:
        if _utf8_len(block) > target_block_bytes and '\n' in block:
            for line in block.splitlines():
                stripped = line.strip()
                if stripped:
                    blocks.append(stripped)
        else:
            blocks.append(block)
    return blocks


def _collect_request_keywords(request: RiskInterpretRequest) -> list[str]:
    keywords: list[str] = [request.rule.rule_name]

    def _walk(obj: Any, depth: int = 0) -> None:
        if depth > 3 or len(keywords) >= 48:
            return
        if isinstance(obj, str):
            text = obj.strip()
            if 2 <= len(text) <= 80:
                keywords.append(text)
        elif isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(k, str) and 2 <= len(k) <= 40:
                    keywords.append(k)
                _walk(v, depth + 1)
        elif isinstance(obj, list):
            for item in obj[:12]:
                _walk(item, depth + 1)

    for factor in request.factors:
        keywords.append(factor.factor_name)
        for cond in factor.matched_conditions:
            keywords.append(cond)
        _walk(factor.source_data)
    return keywords


def truncate_knowledge(
    text: str,
    max_bytes: int,
    *,
    keywords: Sequence[str] | None = None,
) -> tuple[str, bool]:
    """Truncate knowledge_content to <= max_bytes UTF-8 bytes, prioritizing clauses relevant to keywords in original order."""
    cleaned = text.strip()
    if not cleaned:
        return '', False
    if max_bytes <= 0:
        return '', True
    if _utf8_len(cleaned) <= max_bytes:
        return cleaned, False

    terms = _extract_query_terms(keywords) if keywords else []
    blocks = _split_knowledge_blocks(cleaned, max_bytes) if terms else []
    if len(blocks) >= 2 and terms:
        scored: list[tuple[float, float, int, int, float]] = []
        for idx, block in enumerate(blocks):
            lowered = block.lower()
            unique_score = 0.0
            tf_bonus = 0.0
            for term in terms:
                cnt = lowered.count(term)
                if cnt > 0:
                    weight = min(len(term), 4) * 1.0
                    unique_score += weight
                    tf_bonus += min(cnt - 1, 3) * 0.2
            # Give a modest provenance bonus to a short opening manual-title block (《...》).
            title_bonus = 0.5 if idx == 0 and '《' in block and '》' in block and len(block) <= 120 else 0.0
            total_score = unique_score + tf_bonus + title_bonus
            scored.append((total_score, unique_score, idx, _utf8_len(block), title_bonus))

        # Only enable relevance pruning when at least one block has real keyword hits (excluding title_bonus).
        if any(u_score > 0.0 for _, u_score, _, _, _ in scored):
            ranked = sorted(scored, key=lambda item: (-item[0], item[2]))
            best_score, _, best_idx, best_len, _ = ranked[0]
            if best_len > max_bytes:
                # Top-scoring clause alone exceeds budget: keep short title (if budget permits) + truncated top clause.
                title_len = scored[0][3]
                if best_idx != 0 and scored[0][4] > 0.0:
                    rem = max_bytes - title_len - 1
                    if rem >= max(64, max_bytes // 2):
                        return f'{blocks[0]}\n{_truncate_prefix(blocks[best_idx], rem)}', True
                return _truncate_prefix(blocks[best_idx], max_bytes), True

            selected_indices: list[int] = []
            used_bytes = 0
            for score, _u_score, idx, b_len, _t_bonus in ranked:
                if score <= 0.0 and selected_indices:
                    break
                sep = 1 if selected_indices else 0
                if used_bytes + sep + b_len <= max_bytes:
                    selected_indices.append(idx)
                    used_bytes += sep + b_len
            if not selected_indices:
                best_block = blocks[best_idx]
                return _truncate_prefix(best_block, max_bytes), True
            selected_indices.sort()
            assembled = '\n'.join(blocks[i] for i in selected_indices)
            if _utf8_len(assembled) <= max_bytes:
                return assembled, True
            return _truncate_prefix(assembled, max_bytes), True

    return _truncate_prefix(cleaned, max_bytes), True


def assemble_budgeted_context(
    request: RiskInterpretRequest,
    *,
    context_budget_bytes: int = 48_000,
    fact_max_bytes: int = 44_000,
    knowledge_max_bytes: int = 24_000,
) -> BudgetedContext:
    """Validate mandatory fact budget and fit optional knowledge_content within remaining budget."""
    rule_fact: dict[str, Any] = {
        'rule_id': request.rule.rule_id,
        'rule_name': request.rule.rule_name,
        'ai_prompt': request.rule.ai_prompt,
    }
    if request.rule.combination_logic is not None:
        rule_fact['combination_logic'] = request.rule.combination_logic

    # Order shared rule metadata ahead of per-flight variable payload to maximize KV Prefix Cache hits.
    fact_payload: dict[str, Any] = {
        'rule': rule_fact,
        'flight': request.flight.model_dump(mode='json', exclude_none=True),
        'factors': [factor.model_dump(mode='json', exclude_none=True) for factor in request.factors],
    }

    fact_bytes = _utf8_len(_json_compact(fact_payload))
    effective_fact_limit = min(fact_max_bytes, context_budget_bytes)
    if fact_bytes > effective_fact_limit:
        raise InputTooLargeError(
            f'事实源数据（{fact_bytes} 字节）超出安全输入上限（{effective_fact_limit} 字节）。'
        )

    raw_knowledge = (request.rule.knowledge_content or '').strip()
    if not raw_knowledge:
        return BudgetedContext(
            fact_payload=fact_payload,
            fact_bytes=fact_bytes,
            knowledge_content='',
            knowledge_bytes=0,
            knowledge_truncated=False,
            total_bytes=fact_bytes,
        )

    remaining = max(0, context_budget_bytes - fact_bytes)
    knowledge_budget = min(knowledge_max_bytes, remaining)
    keywords = _collect_request_keywords(request)
    knowledge_content, truncated = truncate_knowledge(raw_knowledge, knowledge_budget, keywords=keywords)
    knowledge_bytes = _utf8_len(knowledge_content)
    return BudgetedContext(
        fact_payload=fact_payload,
        fact_bytes=fact_bytes,
        knowledge_content=knowledge_content,
        knowledge_bytes=knowledge_bytes,
        knowledge_truncated=truncated,
        total_bytes=fact_bytes + knowledge_bytes,
    )
