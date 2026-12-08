from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
import re

from preflight_ai.contracts.risk_interpretation import RiskInterpretRequest, RiskModelOutput
from preflight_ai.modules.risk_interpretation.budget import BudgetedContext


_TEMPLATE_PLACEHOLDER_RE = re.compile(r'\{\{.*?\}\}', re.S)
_RULE_JARGON_RE = re.compile(
    r'(?<!避免)(?<!防止)(?<!谨防)(?<!以免)(?<!预防)(?<!杜绝)'
    r'(?:命中[^\n，。；、：:]{0,24}(?:规则|风险|条件|因子)'
    r'|触发[^\n，。；、：:]{0,24}(?:规则|条件|因子|风险规则|风控))'
)
_MAX_BRIEFING_POINTS = 5
_MIN_TRACEABLE_REF_LEN = 4
_BOILERPLATE_LABELS = (
    '风险解读要求：',
    '风险解读要求:',
    '建议宣讲要点：',
    '建议宣讲要点:',
    '示例（模拟）',
    '示例(模拟)',
    'AI 提示词：',
    'AI提示词：',
)
_CLAUSE_NO_RE = re.compile(r'(?<![0-9A-Za-z.])\d+\.\d+\.\d+(?:\.\d+)*(?![0-9A-Za-z.])')
_CLAUSE_NO_TWO_LEVEL_CONTEXT_RE = re.compile(
    r'(?:第\s*(\d+\.\d+)\s*[条款章节]|(?:条款|章节|依据|参考|手册》?)\s*(\d+\.\d+)(?![0-9A-Za-z.]))'
)
_CLAUSE_NO_TWO_LEVEL_REF_RE = re.compile(r'(?<![0-9A-Za-z.])(\d+\.\d+)(?![0-9A-Za-z.])')
_DOTTED_DATE_RE = re.compile(r'^(?:19|20)\d{2}\.(?:0?[1-9]|1[0-2])\.(?:0?[1-9]|[12]\d|3[01])$')
_ISO_TIMESTAMP_OR_DATE_RE = re.compile(
    r'(?:19|20)\d{2}[-/.]\d{1,2}[-/.]\d{1,2}(?:[T\s]\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?'
    r'|\b\d{1,2}:\d{2}(?::\d{2})?\b'
)
_MANUAL_TITLE_RE = re.compile(r'《[^》]{2,40}手册》')
_BOOK_TITLE_RE = re.compile(r'《[^》]{1,60}》')
_SEAT_LETTERS = 'ABCDEFGHJK'
_SEAT_RE = re.compile(r'(?<![A-Za-z0-9])([1-9]\d?[A-HJ-K])(?![A-Za-z0-9])')
_SEAT_RANGE_FULL_RE = re.compile(
    r'(?<![A-Za-z0-9])([1-9]\d?)([A-HJ-K])\s*[-~—–至到]\s*\1([A-HJ-K])(?![A-Za-z0-9])'
)
_SEAT_RANGE_SHORT_RE = re.compile(
    r'(?<![A-Za-z0-9])([1-9]\d?)([A-HJ-K])\s*[-~—–至到]\s*([A-HJ-K])(?![A-Za-z0-9])'
)
_NON_SEAT_CODES = frozenset({'2D', '3D', '3C', '3G', '4C', '4D', '4E', '4F', '5G', '1F', '2F', '3F'})
_SEAT_AIRCRAFT_SUFFIX_RE = re.compile(r'^\s*(?:机型|飞机|构型|客机|级机场|级跑道|认证|充电宝)')
_SEAT_AMP_SUFFIX_RE = re.compile(r'^\s*(?:电流|级|类|景区)')
_SEAT_AMP_PREFIX_RE = re.compile(r'(?:电流|功率|充电|规格)\s*$')
_SEAT_HOUR_PREFIX_RE = re.compile(r'(?:提前|每|约|大约|前|后|达|满|近|超|超过)\s*$')
_SEAT_HOUR_SUFFIX_RE = re.compile(r'^\s*(?:内|前|后|左右|以上|以下)')
_SEAT_EXPLICIT_PREFIX_RE = re.compile(r'(?:座位号?|座|排)\s*$')
_DOOR_RE = re.compile(r'(?<![A-Za-z0-9])([LR][1-6]|[1-6][LR])(?![A-Za-z0-9])')
_DOOR_LITER_SUFFIX_RE = re.compile(r'^\s*(?:装|瓶|水|液|液体|饮料|饮用水|矿泉水|氧气)')
_POSITION_RE = re.compile(r'(?<![A-Za-z0-9])((?:AT|HA|PS)\d{1,2}|C\d{2})(?![A-Za-z0-9])')
_CN_POSITION_RE = re.compile(r'(?<![0-9A-Za-z])([1-9]|1[0-2])号位')
_UNIT_NUMBER_RE = re.compile(
    r'(?<![0-9.])(-?\d+(?:\.\d+)?)\s*(℃|°C|摄氏度|mm|毫米|kt|节|%|％|天|小时|分钟|米|(?<![A-Za-z])m(?![A-Za-z]))'
)
_ANY_NUMBER_RE = re.compile(r'(?<![A-Za-z0-9.])(-?\d+(?:\.\d+)?)(?![0-9.])')
_PROMPT_CLAUSE_SPLIT_RE = re.compile(r'[。；！？\n]+')

_WIND_CONTEXT_RE = re.compile(r'(?:风速|侧风|阵风|顺风|逆风|kt|节)')
_TEMP_CONTEXT_RE = re.compile(r'(?:℃|°C|摄氏度|气温|温度|温差)')
_JIE_NON_WIND_SUFFIX_RE = re.compile(r'^\s*(?:锂?电池|干电池|课|车厢|段|装)')
_OP_TIME_PREFIX_RE = re.compile(r'(?:提前|起飞前|落地前|着陆前|登机前|关门前|滑行前|下降前|每隔?|至少|约|大约|预计)\s*$')
_OP_DIST_PREFIX_RE = re.compile(r'(?:距|距离|离)[^\n，。；、]{0,6}$')
_RATE_METRIC_PREFIX_RE = re.compile(r'(?:订座率|客座率|上座率|湿度|电量|载荷|占比|概率)\s*(?:达|为|约|超过|高于|低于|不足|至)?\s*$')

_DIMENSION_INPUT_PATTERNS: dict[str, re.Pattern[str]] = {
    '分钟': re.compile(r'(?:分钟|min\b)', re.I),
    '小时': re.compile(r'(?:小时|\d+\s*h\b)', re.I),
    '天': re.compile(r'(?:天数|天|日)'),
    'm': re.compile(r'(?:能见度|米|(?<![A-Za-z])m(?![A-Za-z]))'),
}

_UNIT_CANONICAL = {
    '℃': '℃',
    '°C': '℃',
    '摄氏度': '℃',
    'mm': 'mm',
    '毫米': 'mm',
    'kt': 'kt',
    '节': 'kt',
    '%': '%',
    '％': '%',
    '天': '天',
    '小时': '小时',
    '分钟': '分钟',
    'm': 'm',
    '米': 'm',
}

_ALWAYS_STRICT_UNITS = frozenset({'℃', 'mm', 'kt'})


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    violations: tuple[str, ...]
    cleaned: RiskModelOutput | None


def _normalize_text(text: str) -> str:
    return (
        text.replace('（', '(')
        .replace('）', ')')
        .replace('—', '-')
        .replace('–', '-')
        .replace('－', '-')
        .replace('～', '~')
        .replace(' ', '')
        .replace('\u3000', '')
        .replace('\t', '')
        .replace('\r', '')
        .replace('\n', '')
    )


def _normalize_number(raw: str) -> str:
    try:
        dec = Decimal(raw).normalize()
    except InvalidOperation:
        return raw
    if dec == 0:
        return '0'
    text = format(dec, 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return text


def _dedupe_clean(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _extract_clause_numbers(text: str, *, include_two_level_bare: bool = False) -> set[str]:
    found = {m for m in _CLAUSE_NO_RE.findall(text) if not _DOTTED_DATE_RE.match(m)}
    for g1, g2 in _CLAUSE_NO_TWO_LEVEL_CONTEXT_RE.findall(text):
        token = g1 or g2
        if token:
            found.add(token)
    if include_two_level_bare:
        for token in _CLAUSE_NO_TWO_LEVEL_REF_RE.findall(text):
            found.add(token)
    return found


def _extract_knowledge_clauses(knowledge: str) -> set[str]:
    found = _extract_clause_numbers(knowledge, include_two_level_bare=True)
    return found


def _contains_code_token(corpus_upper: str, token: str) -> bool:
    return bool(re.search(rf'(?<![A-Za-z0-9]){re.escape(token.upper())}(?![A-Za-z0-9])', corpus_upper))


def _expand_seat_ranges(text_upper: str) -> set[str]:
    expanded: set[str] = set()
    for pattern in (_SEAT_RANGE_FULL_RE, _SEAT_RANGE_SHORT_RE):
        for row, start_ch, end_ch in pattern.findall(text_upper):
            i1 = _SEAT_LETTERS.find(start_ch)
            i2 = _SEAT_LETTERS.find(end_ch)
            if 0 <= i1 <= i2:
                for ch in _SEAT_LETTERS[i1 : i2 + 1]:
                    expanded.add(f'{row}{ch}')
    return expanded


def _is_false_positive_seat(
    token: str,
    prefix: str,
    suffix: str,
    *,
    flight_and_aircraft: str,
    fact_numbers: set[str],
    has_temp_context: bool,
) -> bool:
    upper = token.upper()
    if upper in _NON_SEAT_CODES or upper in flight_and_aircraft:
        return True
    if _SEAT_AIRCRAFT_SUFFIX_RE.match(suffix):
        return True
    if upper.endswith('A') and (_SEAT_AMP_PREFIX_RE.search(prefix) or _SEAT_AMP_SUFFIX_RE.match(suffix)):
        return True
    if upper.endswith('H') and (_SEAT_HOUR_PREFIX_RE.search(prefix) or _SEAT_HOUR_SUFFIX_RE.match(suffix)):
        return True
    if (
        upper.endswith('C')
        and has_temp_context
        and not _SEAT_EXPLICIT_PREFIX_RE.search(prefix)
        and (
            _normalize_number(upper[:-1]) in fact_numbers
            or (prefix.endswith('-') and _normalize_number('-' + upper[:-1]) in fact_numbers)
        )
    ):
        return True
    return False


def _fact_corpus(request: RiskInterpretRequest) -> str:
    payload = {
        'flight': request.flight.model_dump(mode='json', exclude_none=True),
        'factors': [factor.model_dump(mode='json', exclude_none=True) for factor in request.factors],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(',', ':'))


def _numeric_fact_corpus(request: RiskInterpretRequest) -> str:
    """Build fact corpus for dimensionless numeric anchoring, excluding flight_date/flight_no/timestamps."""
    flight_dump = request.flight.model_dump(mode='json', exclude_none=True)
    for meta_key in ('flight_no', 'flight_date', 'flight_id', 'data_as_of'):
        flight_dump.pop(meta_key, None)
    payload = {
        'flight': flight_dump,
        'factors': [factor.model_dump(mode='json', exclude_none=True) for factor in request.factors],
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    return _ISO_TIMESTAMP_OR_DATE_RE.sub(' ', raw)


def validate_risk_output(
    output: RiskModelOutput,
    request: RiskInterpretRequest,
    budgeted: BudgetedContext,
) -> ValidationResult:
    """Run 4-level anti-hallucination validation on raw model output."""
    violations: list[str] = []

    # Level 1: structure, non-empty, deduplication
    risk_summary = output.risk_summary.strip() if isinstance(output.risk_summary, str) else ''
    briefing_points = _dedupe_clean(output.briefing_points) if isinstance(output.briefing_points, list) else []
    references = _dedupe_clean(output.references) if isinstance(output.references, list) else []

    if not risk_summary:
        violations.append('结构错误：risk_summary 不能为空。')
    if not briefing_points:
        violations.append('结构错误：briefing_points 至少需要 1 条非空建议宣讲要点。')
    elif len(briefing_points) > _MAX_BRIEFING_POINTS:
        violations.append(
            f'结构错误：briefing_points 须控制在 1 至 {_MAX_BRIEFING_POINTS} 条精炼要点，'
            f'当前返回 {len(briefing_points)} 条，请合并重复或空泛条目。'
        )

    body_text = '\n'.join([risk_summary, *briefing_points])
    all_text = '\n'.join([body_text, *references])

    # Level 2: anti-template / placeholder / prompt echo / rule-engine jargon
    if _TEMPLATE_PLACEHOLDER_RE.search(all_text):
        violations.append('模板泄露：输出包含未渲染的 {{...}} 模板占位符。')

    jargon_match = _RULE_JARGON_RE.search(body_text)
    if jargon_match:
        violations.append(
            f'表述不自然：正文包含规则引擎术语「{jargon_match.group(0)}」，'
            '请去掉“命中/触发…规则/风险”等机器腔，直接陈述航班实际运行或服务风险。'
        )

    for label in _BOILERPLATE_LABELS:
        if label in body_text:
            violations.append(f'模板泄露：正文包含样板提示标签「{label}」。')
            break

    ai_prompt = request.rule.ai_prompt.strip()
    if len(ai_prompt) >= 12 and ai_prompt in body_text:
        violations.append('提示词回声：输出直接复述了 rule.ai_prompt 指令文本。')
    else:
        for clause in _PROMPT_CLAUSE_SPLIT_RE.split(ai_prompt):
            clause = clause.strip()
            if len(clause) >= 16 and clause in body_text:
                violations.append('提示词回声：输出照抄了 rule.ai_prompt 中的指令语句。')
                break

    # Build fact & knowledge reference corpora (exclude ai_prompt to prevent prompt-example anchor leakage)
    fact_text = _fact_corpus(request)
    numeric_fact_text = _numeric_fact_corpus(request)
    fact_clauses = _extract_clause_numbers(fact_text, include_two_level_bare=True)
    knowledge = budgeted.knowledge_content.strip()
    norm_knowledge = _normalize_text(knowledge)
    input_corpus = '\n'.join([fact_text, knowledge, request.rule.rule_name])
    input_corpus_upper = input_corpus.upper()
    norm_input_corpus = _normalize_text(input_corpus)

    # Level 3: knowledge / manual clause traceability
    if not knowledge:
        if references:
            violations.append('知识越界：请求未提供关联知识内容，references 必须为空数组 []。')
        for clause in sorted(_extract_clause_numbers(body_text)):
            if clause not in fact_clauses:
                violations.append(f'知识越界：未提供关联知识时禁止编造手册条款号「{clause}」。')
        for title in sorted(set(_MANUAL_TITLE_RE.findall(body_text))):
            if title not in fact_text:
                violations.append(f'知识越界：未提供关联知识时禁止引用未提供的手册「{title}」。')
    else:
        knowledge_clauses = _extract_knowledge_clauses(knowledge)
        for ref in references:
            ref_clauses = sorted(_extract_clause_numbers(ref, include_two_level_bare=True))
            ref_titles = _BOOK_TITLE_RE.findall(ref)
            if ref_clauses:
                missing_clauses = [c for c in ref_clauses if c not in knowledge_clauses]
                if missing_clauses:
                    violations.append(f'知识越界：references 中条款号 {", ".join(missing_clauses)} 未在关联知识中出现。')
                for title in ref_titles:
                    core_title = _normalize_text(title).strip('《》')
                    if core_title and core_title not in norm_knowledge:
                        violations.append(f'知识越界：references 中出处「{title}」未在关联知识中出现。')
            else:
                norm_ref = _normalize_text(ref).strip('《》')
                if len(norm_ref) < _MIN_TRACEABLE_REF_LEN or norm_ref not in norm_knowledge:
                    violations.append(f'知识越界：references 条目「{ref}」无法在关联知识原文中溯源。')

        for clause in sorted(_extract_clause_numbers(body_text)):
            if clause not in knowledge_clauses and clause not in fact_clauses:
                violations.append(f'知识越界：正文引用的条款号「{clause}」未在关联知识中出现。')

    # Level 4: fact anchor grounding (seats, doors, crew positions, unit numbers)
    flight_and_aircraft = f'{request.flight.flight_no} {request.flight.aircraft_type or ""}'.upper()
    fact_numbers = {_normalize_number(num) for num in _ANY_NUMBER_RE.findall(numeric_fact_text)}
    has_temp_context = bool(_TEMP_CONTEXT_RE.search(fact_text))
    has_wind_context = bool(_WIND_CONTEXT_RE.search(fact_text) or _WIND_CONTEXT_RE.search(knowledge))
    expanded_seats = _expand_seat_ranges(input_corpus_upper)

    seen_bad_seats: set[str] = set()
    for match in _SEAT_RE.finditer(body_text):
        seat = match.group(1)
        upper_seat = seat.upper()
        if upper_seat in seen_bad_seats or upper_seat in expanded_seats:
            continue
        prefix = body_text[max(0, match.start() - 12) : match.start()]
        suffix = body_text[match.end() : min(len(body_text), match.end() + 12)]
        if _is_false_positive_seat(
            seat,
            prefix,
            suffix,
            flight_and_aircraft=flight_and_aircraft,
            fact_numbers=fact_numbers,
            has_temp_context=has_temp_context,
        ):
            continue
        if not _contains_code_token(input_corpus_upper, seat):
            seen_bad_seats.add(upper_seat)
            violations.append(f'事实锚点越界：座位号「{seat}」未出现在航班或因子源数据中。')

    seen_bad_doors: set[str] = set()
    for match in _DOOR_RE.finditer(body_text):
        door = match.group(1)
        if door in seen_bad_doors:
            continue
        if door[0].isdigit() and door.endswith('L'):
            suffix = body_text[match.end() : min(len(body_text), match.end() + 8)]
            if _DOOR_LITER_SUFFIX_RE.match(suffix):
                continue
        if not _contains_code_token(input_corpus_upper, door):
            seen_bad_doors.add(door)
            violations.append(f'事实锚点越界：舱门编号「{door}」未出现在航班或因子源数据中。')

    for pos in sorted(set(_POSITION_RE.findall(body_text))):
        if not _contains_code_token(input_corpus_upper, pos):
            violations.append(f'事实锚点越界：号位代号「{pos}」未出现在航班或因子源数据中。')

    seen_bad_cn_pos: set[str] = set()
    for pos_num in _CN_POSITION_RE.findall(body_text):
        label = f'{pos_num}号位'
        if label in seen_bad_cn_pos:
            continue
        if label not in norm_input_corpus:
            seen_bad_cn_pos.add(label)
            violations.append(f'事实锚点越界：号位「{label}」未出现在航班或因子源数据中。')

    knowledge_unit_numbers = {
        (_normalize_number(num), _UNIT_CANONICAL[unit])
        for num, unit in _UNIT_NUMBER_RE.findall(knowledge)
    }
    fact_and_knowledge = f'{fact_text}\n{knowledge}'
    active_dimensions = {
        dim
        for dim, pattern in _DIMENSION_INPUT_PATTERNS.items()
        if pattern.search(fact_and_knowledge)
    }

    seen_bad_metrics: set[str] = set()
    for segment, is_briefing in [(risk_summary, False), *[(pt, True) for pt in briefing_points]]:
        for match in _UNIT_NUMBER_RE.finditer(segment):
            raw_num, raw_unit = match.group(1), match.group(2)
            norm_num = _normalize_number(raw_num)
            canon_unit = _UNIT_CANONICAL[raw_unit]
            prefix = segment[max(0, match.start() - 16) : match.start()]
            suffix = segment[match.end() : min(len(segment), match.end() + 12)]

            # Chinese counter "节" (e.g. "2节锂电池", "第1节") is only a wind-speed unit in wind context
            if raw_unit == '节':
                if not has_wind_context or prefix.endswith('第') or _JIE_NON_WIND_SUFFIX_RE.match(suffix):
                    continue

            # Rhetorical "100%落实/确认/执行" is exempt unless preceded by a quantitative rate noun
            if canon_unit == '%' and norm_num == '100' and not _RATE_METRIC_PREFIX_RE.search(prefix):
                continue

            # Dimension-scoped units (分钟/小时/天/m) only enforced when present in input,
            # and operational time/distance advice in briefing_points is exempted.
            if canon_unit not in _ALWAYS_STRICT_UNITS and canon_unit != '%':
                if canon_unit not in active_dimensions:
                    continue
                if is_briefing and canon_unit in ('分钟', '小时') and _OP_TIME_PREFIX_RE.search(prefix):
                    continue
                if is_briefing and canon_unit == 'm' and _OP_DIST_PREFIX_RE.search(prefix):
                    continue

            if norm_num in fact_numbers:
                continue
            if (norm_num, canon_unit) in knowledge_unit_numbers:
                continue
            label = f'{raw_num}{raw_unit}'
            if label not in seen_bad_metrics:
                seen_bad_metrics.add(label)
                violations.append(f'事实锚点越界：关键指标「{label}」未在源数据或关联知识中出现。')

    if violations:
        return ValidationResult(ok=False, violations=tuple(violations), cleaned=None)

    cleaned = RiskModelOutput(
        risk_summary=risk_summary,
        briefing_points=briefing_points,
        references=references,
    )
    return ValidationResult(ok=True, violations=(), cleaned=cleaned)
