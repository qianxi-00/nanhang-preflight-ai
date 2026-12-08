from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
import re
from typing import Any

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
# Only treat ai_prompt sub-clauses as prompt echo when they carry meta-instruction phrasing.
_META_INSTRUCTION_RE = re.compile(
    r'(?:请(?:结合|根据|基于|说明|分析|写明|给出|输出|总结|重点|围绕|严格|注意|按)'
    r'|写明|列出|生成|输出|不要输出|严禁输出|必须包含|不少于|不超过|字以内|格式要求|风险解读要求|建议宣讲要点|作为.{0,12}助手)'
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
_REF_PREFIX_RE = re.compile(r'^(?:依据|参考|详见|见|摘录|条款|章节|规定|手册)[：:\s\-—]*')
_REF_PART_SPLIT_RE = re.compile(r'[：:\-—]+')

_SEAT_LETTERS = 'ABCDEFGHJK'
_SEAT_RE = re.compile(r'(?<![A-Za-z0-9])([1-9]\d?[A-HJ-K])(?![A-Za-z0-9])', re.I)
_SEAT_RANGE_FULL_RE = re.compile(
    r'(?<![A-Za-z0-9])([1-9]\d?)([A-HJ-K])\s*[-~—–至到]\s*\1([A-HJ-K])(?![A-Za-z0-9])'
)
_SEAT_RANGE_SHORT_RE = re.compile(
    r'(?<![A-Za-z0-9])([1-9]\d?)([A-HJ-K])\s*[-~—–至到]\s*([A-HJ-K])(?![A-Za-z0-9])'
)
_NON_SEAT_CODES = frozenset({
    '1G', '2G', '3G', '4G', '5G',
    '2D', '3D', '3C', '4C', '4D', '4E', '4F',
    '1F', '2F', '3F', '2K', '4K', '8K',
})
_SEAT_AIRCRAFT_SUFFIX_RE = re.compile(r'^\s*(?:机型|飞机|构型|客机|级机场|级跑道|认证|充电宝)')
_SEAT_GATE_PREFIX_RE = re.compile(r'(?:登机口|机位|停机位|远机位|廊桥|候机厅|指廊|闸口|出口)\s*$')
_SEAT_GATE_SUFFIX_RE = re.compile(r'^\s*(?:号?登机口|登机|机位|停机位|廊桥|口|闸口|通道)')
_SEAT_AMP_SUFFIX_RE = re.compile(r'^\s*(?:电流|快充|充电|输出|输入|电源|插座|保险|限流|级|类|景区)')
_SEAT_AMP_PREFIX_RE = re.compile(r'(?:电流|功率|充电|快充|输出|输入|电源|电压|V/|V\s|充电宝|充电器|移动电源|插座|接口|限流|额定|规格)\s*$')
_SEAT_CLASS_SUFFIX_RE = re.compile(r'^\s*(?:类|级|型|区|组|批|档|等|阶段|版本|代|号位|号门|景区|认证|标准|规格|电池|分辨率|屏幕|过载)')
_SEAT_HOUR_PREFIX_RE = re.compile(r'(?:提前|每|约|大约|前|后|达|满|近|超|超过)\s*$')
_SEAT_HOUR_SUFFIX_RE = re.compile(r'^\s*(?:内|前|后|左右|以上|以下)')
_SEAT_EXPLICIT_PREFIX_RE = re.compile(r'(?:座位号?|座|排)\s*$')

_DOOR_RE = re.compile(r'(?<![A-Za-z0-9])([LR][1-6]|[1-6][LR])(?![A-Za-z0-9])', re.I)
_DOOR_LITER_SUFFIX_RE = re.compile(r'^\s*(?:装|瓶|水|液|液体|饮料|饮用水|矿泉水|氧气)')
_CN_DOOR_RE = re.compile(r'(左|右)\s*([1-6一二三四五六])\s*号?(?:舱门|门)|([1-6一二三四五六])\s*号(左|右)(?:舱门|门)')
_CN_DIGIT_MAP = {'一': '1', '二': '2', '三': '3', '四': '4', '五': '5', '六': '6',
                 '七': '7', '八': '8', '九': '9', '十': '10', '十一': '11', '十二': '12'}

_POSITION_RE = re.compile(r'(?<![A-Za-z0-9])((?:AT|HA|PS)\d{1,2}|C\d{2})(?![A-Za-z0-9])', re.I)
_CN_POSITION_RE = re.compile(r'(?<![0-9A-Za-z])(1[0-2]|[1-9]|十二|十一|[一二三四五六七八九十])号位')
_UNIT_NUMBER_RE = re.compile(
    r'(?<![0-9.])(-?\d+(?:\.\d+)?)\s*(℃|°C|摄氏度|mm|毫米|kt|节|m/s|米/秒|%|％|天|小时|分钟|km|公里|千米|米|(?<![A-Za-z])m(?![A-Za-z]))',
    re.I,
)
_ANY_NUMBER_RE = re.compile(r'(?<![A-Za-z0-9.])(-?\d+(?:\.\d+)?)(?![0-9.])')
_PROMPT_CLAUSE_SPLIT_RE = re.compile(r'[。；！？\n]+')

_WIND_CONTEXT_RE = re.compile(r'(?:风速|侧风|阵风|顺风|逆风|大风|kt|节|m/s|米/秒|wind|gust)', re.I)
_TEMP_CONTEXT_RE = re.compile(r'(?:℃|°C|摄氏度|气温|温度|温差|celsius|temp)', re.I)
_RAIN_CONTEXT_RE = re.compile(r'(?:降雨|降水|雨量|降雪|积水|mm|毫米|precip|rain)', re.I)
_JIE_NON_WIND_SUFFIX_RE = re.compile(r'^\s*(?:锂?电池|干电池|课|车厢|段|装)')
_OP_TIME_PREFIX_RE = re.compile(r'(?:提前|起飞前|落地前|着陆前|登机前|关门前|滑行前|下降前|每隔?|至少|约|大约|预计)\s*$')
_OP_DIST_PREFIX_RE = re.compile(r'(?:距|距离|离)[^\n，。；、]{0,6}$')
_RATE_METRIC_PREFIX_RE = re.compile(r'(?:订座率|客座率|上座率|湿度|电量|载荷|占比|概率)\s*(?:达|为|约|超过|高于|低于|不足|至)?\s*$')

_KEY_UNIT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('℃', re.compile(r'(?:温度|气温|温差|℃|°c|celsius|temp)', re.I)),
    ('mm', re.compile(r'(?:降雨|降水|雨量|降雪|积水|mm|毫米|precip|rain)', re.I)),
    ('kt', re.compile(r'(?:风速|侧风|阵风|顺风|逆风|大风|kt|节|wind|gust)', re.I)),
    ('m/s', re.compile(r'(?:m/s|米/秒|米每秒)', re.I)),
    ('%', re.compile(r'(?:率|占比|比例|百分比|湿度|电量|载荷|概率|%|％|rate|ratio|pct|percent|humidity)', re.I)),
    ('天', re.compile(r'(?:天数|天|日|间隔|days?)', re.I)),
    ('小时', re.compile(r'(?:小时|时长|hours?|hrs?|\bh\b)', re.I)),
    ('分钟', re.compile(r'(?:分钟|延误分|mins?|minutes?)', re.I)),
    ('km', re.compile(r'(?:km|公里|千米)', re.I)),
    ('m', re.compile(r'(?:能见度|距离|米|跑道|高度|vis|meters?|_m$)', re.I)),
)

_DIMENSION_INPUT_PATTERNS: dict[str, re.Pattern[str]] = {
    '分钟': re.compile(r'(?:分钟|小时|min\b|\d+\s*h\b)', re.I),
    '小时': re.compile(r'(?:小时|分钟|min\b|\d+\s*h\b)', re.I),
    '天': re.compile(r'(?:天数|天|日)'),
    'm': re.compile(r'(?:能见度|米|km|公里|千米|(?<![A-Za-z])m(?![A-Za-z]))', re.I),
    'km': re.compile(r'(?:能见度|米|km|公里|千米|(?<![A-Za-z])m(?![A-Za-z]))', re.I),
}

_UNIT_CANONICAL = {
    '℃': '℃',
    '°c': '℃',
    '摄氏度': '℃',
    'mm': 'mm',
    '毫米': 'mm',
    'kt': 'kt',
    '节': 'kt',
    'm/s': 'm/s',
    '米/秒': 'm/s',
    '%': '%',
    '％': '%',
    '天': '天',
    '小时': '小时',
    '分钟': '分钟',
    'm': 'm',
    '米': 'm',
    'km': 'km',
    '公里': 'km',
    '千米': 'km',
}

_ALWAYS_STRICT_UNITS = frozenset({'℃', 'mm', 'kt', 'm/s'})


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


def _to_decimal(raw: str) -> Decimal | None:
    try:
        return Decimal(raw)
    except InvalidOperation:
        return None


def _normalize_number(raw: str) -> str:
    dec = _to_decimal(raw)
    if dec is None:
        return raw
    dec = dec.normalize()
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
    return _extract_clause_numbers(knowledge, include_two_level_bare=True)


def _contains_code_token(corpus_upper: str, token: str) -> bool:
    return bool(re.search(rf'(?<![A-Za-z0-9]){re.escape(token.upper())}(?![A-Za-z0-9])', corpus_upper))


def _canonical_door(token: str) -> str:
    upper = token.upper()
    if len(upper) == 2 and upper[0].isdigit() and upper[1] in ('L', 'R'):
        return upper[1] + upper[0]
    return upper


def _extract_canonical_doors(text: str) -> set[str]:
    doors: set[str] = set()
    for match in _DOOR_RE.finditer(text):
        tok = match.group(1)
        if tok[0].isdigit() and tok.upper().endswith('L'):
            suffix = text[match.end() : min(len(text), match.end() + 8)]
            if _DOOR_LITER_SUFFIX_RE.match(suffix):
                continue
        doors.add(_canonical_door(tok))
    for side1, num1, num2, side2 in _CN_DOOR_RE.findall(text):
        side = side1 or side2
        raw_num = num1 or num2
        digit = _CN_DIGIT_MAP.get(raw_num, raw_num)
        prefix = 'L' if side == '左' else 'R'
        if digit in '123456':
            doors.add(f'{prefix}{digit}')
    return doors


def _position_slot(code: str) -> int:
    digits = ''.join(ch for ch in code if ch.isdigit())
    return int(digits) if digits else -1


def _extract_position_slots(text: str) -> tuple[set[str], set[int]]:
    """Extract ASCII crew position codes (AT2/PS1/HA3/C02) and numeric slot numbers (1..12) from both ASCII & Chinese."""
    codes = {c.upper() for c in _POSITION_RE.findall(text.upper())}
    slots: set[int] = set()
    for code in codes:
        slot = _position_slot(code)
        if slot >= 0:
            slots.add(slot)
    for raw_cn in _CN_POSITION_RE.findall(text):
        digit = _CN_DIGIT_MAP.get(raw_cn, raw_cn)
        if digit.isdigit():
            slots.add(int(digit))
    return codes, slots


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
    temp_numbers: set[str],
    has_temp_context: bool,
) -> bool:
    upper = token.upper()
    if upper in _NON_SEAT_CODES or upper in flight_and_aircraft:
        return True
    explicit_seat = bool(_SEAT_EXPLICIT_PREFIX_RE.search(prefix))
    if not explicit_seat:
        if _SEAT_AIRCRAFT_SUFFIX_RE.match(suffix):
            return True
        if _SEAT_GATE_PREFIX_RE.search(prefix) or _SEAT_GATE_SUFFIX_RE.match(suffix):
            return True
        if _SEAT_CLASS_SUFFIX_RE.match(suffix):
            return True
        if upper.endswith('A') and (_SEAT_AMP_PREFIX_RE.search(prefix) or _SEAT_AMP_SUFFIX_RE.match(suffix)):
            return True
        if upper.endswith('H') and (_SEAT_HOUR_PREFIX_RE.search(prefix) or _SEAT_HOUR_SUFFIX_RE.match(suffix)):
            return True
        if (
            upper.endswith('C')
            and has_temp_context
            and (
                _normalize_number(upper[:-1]) in temp_numbers
                or (prefix.endswith('-') and _normalize_number('-' + upper[:-1]) in temp_numbers)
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
    """Build fact corpus for numeric anchoring, excluding flight_date/flight_no/timestamps."""
    flight_dump = request.flight.model_dump(mode='json', exclude_none=True)
    for meta_key in ('flight_no', 'flight_date', 'flight_id', 'data_as_of'):
        flight_dump.pop(meta_key, None)
    payload = {
        'flight': flight_dump,
        'factors': [factor.model_dump(mode='json', exclude_none=True) for factor in request.factors],
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    return _ISO_TIMESTAMP_OR_DATE_RE.sub(' ', raw)


def _infer_key_units(key: str) -> set[str]:
    matched: set[str] = set()
    for unit, pattern in _KEY_UNIT_PATTERNS:
        if pattern.search(key):
            matched.add(unit)
    return matched


def _extract_scoped_fact_numbers(
    request: RiskInterpretRequest,
) -> tuple[dict[str, set[str]], set[str], list[list[Decimal]]]:
    """Extract unit-scoped fact numbers, untagged generic fact numbers, and per-object numeric groups for ratios."""
    by_unit: dict[str, set[str]] = {u: set() for u in set(_UNIT_CANONICAL.values())}
    untagged: set[str] = set()
    ratio_groups: list[list[Decimal]] = []

    def _add_unit(unit: str, raw_num: str) -> None:
        by_unit.setdefault(unit, set()).add(_normalize_number(raw_num))

    def _scan_text(text: str, key_units: set[str]) -> None:
        cleaned = _ISO_TIMESTAMP_OR_DATE_RE.sub(' ', text)
        found_explicit = False
        for num, raw_unit in _UNIT_NUMBER_RE.findall(cleaned):
            canon = _UNIT_CANONICAL[raw_unit.lower()]
            _add_unit(canon, num)
            found_explicit = True
        # Also extract fractional ratio pairs like "28/30" or "119/122" in string values.
        for a_str, b_str in re.findall(r'(?<![0-9.])(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)(?![0-9.])', cleaned):
            a_dec, b_dec = _to_decimal(a_str), _to_decimal(b_str)
            if a_dec is not None and b_dec is not None and b_dec > 0:
                ratio_groups.append([a_dec, b_dec])
        if key_units:
            for num in _ANY_NUMBER_RE.findall(cleaned):
                for unit in key_units:
                    _add_unit(unit, num)
        elif not found_explicit:
            # Check contextual dimension keywords inside free-text string (e.g. "今日侧风30").
            inferred = _infer_key_units(cleaned)
            for num in _ANY_NUMBER_RE.findall(cleaned):
                if inferred:
                    for unit in inferred:
                        _add_unit(unit, num)
                else:
                    untagged.add(_normalize_number(num))

    def _walk(obj: Any, parent_key: str = '') -> None:
        if isinstance(obj, dict):
            obj_nums: list[Decimal] = []
            for k, v in obj.items():
                key_str = str(k)
                if key_str in ('flight_no', 'flight_date', 'flight_id', 'data_as_of'):
                    continue
                k_units = _infer_key_units(key_str)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    raw_num = str(v)
                    norm = _normalize_number(raw_num)
                    dec = _to_decimal(raw_num)
                    if dec is not None and dec > 0:
                        obj_nums.append(dec)
                    if k_units:
                        for unit in k_units:
                            _add_unit(unit, raw_num)
                    else:
                        untagged.add(norm)
                elif isinstance(v, str):
                    _scan_text(v, k_units)
                else:
                    _walk(v, key_str)
            if len(obj_nums) >= 2:
                ratio_groups.append(obj_nums)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item, parent_key)
        elif isinstance(obj, str):
            _scan_text(obj, _infer_key_units(parent_key))
        elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
            k_units = _infer_key_units(parent_key)
            if k_units:
                for unit in k_units:
                    _add_unit(unit, str(obj))
            else:
                untagged.add(_normalize_number(str(obj)))

    flight_dump = request.flight.model_dump(mode='json', exclude_none=True)
    _walk(flight_dump)
    for factor in request.factors:
        for cond in factor.matched_conditions:
            _scan_text(cond, _infer_key_units(factor.factor_name))
        _walk(factor.source_data, factor.factor_name)
    return by_unit, untagged, ratio_groups


def _matches_converted_unit(
    val_dec: Decimal | None,
    canon_unit: str,
    fact_by_unit: dict[str, set[str]],
    ratio_groups: list[list[Decimal]],
) -> bool:
    """Allow mathematically sound unit conversions & derivations (min<->hr, m<->km, m/s<->kt, temp diff, ratios)."""
    if val_dec is None:
        return False

    def _dec_set(unit: str) -> list[Decimal]:
        out: list[Decimal] = []
        for s in fact_by_unit.get(unit, ()):
            d = _to_decimal(s)
            if d is not None:
                out.append(d)
        return out

    if canon_unit == '℃':
        temps = _dec_set('℃')
        for i in range(len(temps)):
            for j in range(i + 1, len(temps)):
                diff = abs(temps[i] - temps[j])
                if abs(diff - abs(val_dec)) <= Decimal('0.1'):
                    return True
        return False

    if canon_unit == '小时':
        for mins in _dec_set('分钟'):
            if abs((mins / Decimal('60')) - val_dec) <= Decimal('0.06'):
                return True
        return False

    if canon_unit == '分钟':
        for hrs in _dec_set('小时'):
            if abs((hrs * Decimal('60')) - val_dec) <= Decimal('0.5'):
                return True
        return False

    if canon_unit == 'm':
        for km in _dec_set('km'):
            if abs((km * Decimal('1000')) - val_dec) <= Decimal('1'):
                return True
        return False

    if canon_unit == 'km':
        for meters in _dec_set('m'):
            if abs((meters / Decimal('1000')) - val_dec) <= Decimal('0.05'):
                return True
        return False

    if canon_unit == 'kt':
        for ms in _dec_set('m/s'):
            if abs((ms * Decimal('1.94384')) - val_dec) <= Decimal('0.6'):
                return True
        return False

    if canon_unit == 'm/s':
        for kt in _dec_set('kt'):
            if abs((kt / Decimal('1.94384')) - val_dec) <= Decimal('0.3'):
                return True
        return False

    if canon_unit == '%':
        # Decimal fraction stored as 0.85 -> 85%
        for rate in _dec_set('%'):
            if Decimal('0') < rate < Decimal('1') and abs(rate * Decimal('100') - val_dec) <= Decimal('0.2'):
                return True
        # Derived percentage from paired counts inside the same object/ratio (e.g., 162/180 -> 90%).
        for group in ratio_groups:
            if len(group) > 12:
                continue
            for i in range(len(group)):
                for j in range(len(group)):
                    if i == j:
                        continue
                    a, b = group[i], group[j]
                    if Decimal('0') < a <= b:
                        pct = (a * Decimal('100')) / b
                        if abs(pct - val_dec) <= Decimal('0.6'):
                            return True
                        rem_pct = ((b - a) * Decimal('100')) / b
                        if abs(rem_pct - val_dec) <= Decimal('0.6'):
                            return True
        return False

    return False


def _is_traceable_plain_reference(ref: str, norm_knowledge: str) -> bool:
    """Allow plain-text clause excerpts in references without requiring 《》 book-title punctuation."""
    norm_ref = _normalize_text(ref).strip('《》')
    if len(norm_ref) >= _MIN_TRACEABLE_REF_LEN and norm_ref in norm_knowledge:
        return True
    stripped = _REF_PREFIX_RE.sub('', ref.strip())
    norm_stripped = _normalize_text(stripped).strip('《》')
    if len(norm_stripped) >= _MIN_TRACEABLE_REF_LEN and norm_stripped in norm_knowledge:
        return True
    # Allow "标题/标签：原文摘录" where the core excerpt (>= 6 chars) appears verbatim in knowledge.
    parts = [p.strip() for p in _REF_PART_SPLIT_RE.split(stripped) if p.strip()]
    if len(parts) >= 2:
        for part in parts:
            norm_part = _normalize_text(part).strip('《》')
            if len(norm_part) >= 6 and norm_part in norm_knowledge:
                return True
    return False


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
            if len(clause) >= 16 and clause in body_text and _META_INSTRUCTION_RE.search(clause):
                violations.append('提示词回声：输出照抄了 rule.ai_prompt 中的指令语句。')
                break

    # Build fact & knowledge reference corpora (exclude ai_prompt to prevent prompt-example anchor leakage)
    fact_text = _fact_corpus(request)
    fact_clauses = _extract_clause_numbers(fact_text, include_two_level_bare=True)
    knowledge = budgeted.knowledge_content.strip()
    norm_knowledge = _normalize_text(knowledge)
    input_corpus = '\n'.join([fact_text, knowledge, request.rule.rule_name])
    input_corpus_upper = input_corpus.upper()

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
        norm_fact = _normalize_text(fact_text)
        for ref in references:
            strong_ref_clauses = sorted(_extract_clause_numbers(ref, include_two_level_bare=False))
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
                # Bare two-level decimals without book titles (e.g. "编造规定 2.5") must still be traceable in text.
                if not strong_ref_clauses and not ref_titles and not _is_traceable_plain_reference(ref, norm_knowledge):
                    violations.append(f'知识越界：references 条目「{ref}」无法在关联知识原文中溯源。')
            else:
                if not _is_traceable_plain_reference(ref, norm_knowledge):
                    violations.append(f'知识越界：references 条目「{ref}」无法在关联知识原文中溯源。')

        for clause in sorted(_extract_clause_numbers(body_text)):
            if clause not in knowledge_clauses and clause not in fact_clauses:
                violations.append(f'知识越界：正文引用的条款号「{clause}」未在关联知识中出现。')
        for title in sorted(set(_MANUAL_TITLE_RE.findall(body_text))):
            core_title = _normalize_text(title).strip('《》')
            if core_title and core_title not in norm_knowledge and core_title not in norm_fact:
                violations.append(f'知识越界：正文引用的手册「{title}」未在关联知识或源数据中出现。')

    # Level 4: fact anchor grounding (seats, doors, crew positions, unit numbers)
    fact_by_unit, untagged_fact_numbers, ratio_groups = _extract_scoped_fact_numbers(request)
    flight_and_aircraft = f'{request.flight.flight_no} {request.flight.aircraft_type or ""}'.upper()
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
            temp_numbers=fact_by_unit.get('℃', set()),
            has_temp_context=has_temp_context,
        ):
            continue
        if not _contains_code_token(input_corpus_upper, seat):
            seen_bad_seats.add(upper_seat)
            violations.append(f'事实锚点越界：座位号「{seat}」未出现在航班或因子源数据中。')

    # Doors: bidirectional equivalence between ASCII L1/R4/1L/4R and Chinese 左1门/右四号门.
    input_doors = _extract_canonical_doors(input_corpus)
    seen_bad_doors: set[str] = set()
    for match in _DOOR_RE.finditer(body_text):
        door = match.group(1)
        if door[0].isdigit() and door.upper().endswith('L'):
            suffix = body_text[match.end() : min(len(body_text), match.end() + 8)]
            if _DOOR_LITER_SUFFIX_RE.match(suffix):
                continue
        canon = _canonical_door(door)
        if canon not in input_doors and canon not in seen_bad_doors:
            seen_bad_doors.add(canon)
            violations.append(f'事实锚点越界：舱门编号「{door}」未出现在航班或因子源数据中。')
    for match in _CN_DOOR_RE.finditer(body_text):
        side1, num1, num2, side2 = match.groups()
        side = side1 or side2
        raw_num = num1 or num2
        digit = _CN_DIGIT_MAP.get(raw_num, raw_num)
        canon = f'{"L" if side == "左" else "R"}{digit}'
        label = match.group(0)
        if canon not in input_doors and label not in seen_bad_doors:
            seen_bad_doors.add(label)
            violations.append(f'事实锚点越界：舱门编号「{label}」未出现在航班或因子源数据中。')

    # Crew positions: bidirectional equivalence between AT2/PS1/HA3/C02 and 2号位/二号位.
    input_pos_codes, input_pos_slots = _extract_position_slots(input_corpus)
    seen_bad_pos: set[str] = set()
    for pos in sorted(set(_POSITION_RE.findall(body_text))):
        upper_pos = pos.upper()
        slot = _position_slot(upper_pos)
        if upper_pos in input_pos_codes or upper_pos in seen_bad_pos:
            continue
        # Allow AT<n> when input explicitly mentions <n>号位 without a conflicting explicit prefix for that exact slot.
        if upper_pos.startswith('AT') and slot in input_pos_slots and not any(
            _position_slot(c) == slot and not c.startswith('AT') for c in input_pos_codes
        ):
            continue
        seen_bad_pos.add(upper_pos)
        violations.append(f'事实锚点越界：号位代号「{pos}」未出现在航班或因子源数据中。')

    seen_bad_cn_pos: set[str] = set()
    for raw_pos in _CN_POSITION_RE.findall(body_text):
        digit = _CN_DIGIT_MAP.get(raw_pos, raw_pos)
        slot = int(digit) if digit.isdigit() else -1
        label = f'{raw_pos}号位'
        if label in seen_bad_cn_pos:
            continue
        if slot not in input_pos_slots:
            seen_bad_cn_pos.add(label)
            violations.append(f'事实锚点越界：号位「{label}」未出现在航班或因子源数据中。')

    knowledge_unit_numbers = {
        (_normalize_number(num), _UNIT_CANONICAL[unit.lower()])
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
            canon_unit = _UNIT_CANONICAL[raw_unit.lower()]
            prefix = segment[max(0, match.start() - 16) : match.start()]
            suffix = segment[match.end() : min(len(segment), match.end() + 12)]

            # Chinese counter "节" (e.g. "2节锂电池", "第1节") is only a wind-speed unit in wind context
            if raw_unit == '节':
                if not has_wind_context or prefix.endswith('第') or _JIE_NON_WIND_SUFFIX_RE.match(suffix):
                    continue

            # Rhetorical "100%落实/确认/执行" is exempt unless preceded by a quantitative rate noun
            if canon_unit == '%' and norm_num == '100' and not _RATE_METRIC_PREFIX_RE.search(prefix):
                continue

            # Dimension-scoped units (分钟/小时/天/m/km) only enforced when present in input,
            # and operational time/distance advice in briefing_points is exempted.
            if canon_unit not in _ALWAYS_STRICT_UNITS and canon_unit != '%':
                if canon_unit not in active_dimensions:
                    continue
                if is_briefing and canon_unit in ('分钟', '小时') and _OP_TIME_PREFIX_RE.search(prefix):
                    continue
                if is_briefing and canon_unit in ('m', 'km') and _OP_DIST_PREFIX_RE.search(prefix):
                    continue

            # Tightened numeric grounding: require same-unit fact match, knowledge match, or legitimate conversion.
            # Dimensionless counts (e.g., 30 passengers) NEVER authorize strict physical units (30kt / 30℃ / 30mm).
            if norm_num in fact_by_unit.get(canon_unit, ()):
                continue
            if (norm_num, canon_unit) in knowledge_unit_numbers:
                continue
            if _matches_converted_unit(_to_decimal(raw_num), canon_unit, fact_by_unit, ratio_groups):
                continue
            # Only non-physical soft units (e.g., 天/分钟/小时 under generic key) may match untagged fact numbers.
            if canon_unit not in _ALWAYS_STRICT_UNITS and canon_unit != '%' and norm_num in untagged_fact_numbers:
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
