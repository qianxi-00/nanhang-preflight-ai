from dataclasses import dataclass
import json
from typing import Any

from preflight_ai.contracts.risk_interpretation import RiskInterpretRequest


_SENTENCE_BOUNDARIES = ('。', '；', '！', '？', ';')


class InputTooLargeError(ValueError):
    """Raised when mandatory fact payload exceeds the safe 32k UTF-8 byte budget."""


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


def truncate_knowledge(text: str, max_bytes: int) -> tuple[str, bool]:
    """Truncate knowledge_content to <= max_bytes UTF-8 bytes at paragraph or sentence boundaries."""
    cleaned = text.strip()
    if not cleaned:
        return '', False
    if max_bytes <= 0:
        return '', True
    if _utf8_len(cleaned) <= max_bytes:
        return cleaned, False

    prefix = cleaned.encode('utf-8')[:max_bytes].decode('utf-8', errors='ignore')
    min_acceptable_bytes = max_bytes // 2

    # Priority 1: paragraph boundary (\n), avoiding collapse when only an early header has a newline
    para_pos = prefix.rfind('\n')
    if para_pos > 0:
        candidate = prefix[:para_pos].rstrip()
        if candidate and _utf8_len(candidate) >= min_acceptable_bytes:
            return candidate, True

    # Priority 2: sentence boundary (。 / ； / ！ / ？ / ;)
    sent_pos = max((prefix.rfind(ch) for ch in _SENTENCE_BOUNDARIES), default=-1)
    if sent_pos >= 0:
        candidate = prefix[: sent_pos + 1].rstrip()
        if candidate and _utf8_len(candidate) >= min_acceptable_bytes:
            return candidate, True

    # Fallback: clean UTF-8 boundary
    return prefix.rstrip(), True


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
    knowledge_content, truncated = truncate_knowledge(raw_knowledge, knowledge_budget)
    knowledge_bytes = _utf8_len(knowledge_content)
    return BudgetedContext(
        fact_payload=fact_payload,
        fact_bytes=fact_bytes,
        knowledge_content=knowledge_content,
        knowledge_bytes=knowledge_bytes,
        knowledge_truncated=truncated,
        total_bytes=fact_bytes + knowledge_bytes,
    )
