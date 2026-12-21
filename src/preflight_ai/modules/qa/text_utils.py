"""Zero-dependency stdlib QA text normalization, synonyms, and number+unit helpers.

Kept free of jieba/pymupdf/sqlalchemy so `qa_api` and `qa_services` stay lightweight on import.
"""

from __future__ import annotations

from functools import lru_cache
import re
from unicodedata import normalize


DEFAULT_QA_SYNONYMS: dict[str, tuple[str, ...]] = {
    '充电宝': ('移动电源', '备用锂电池', '锂电池'),
    '移动电源': ('充电宝', '备用锂电池'),
    '灭火瓶': ('灭火器', '手提式灭火瓶', '海伦灭火瓶'),
    '灭火器': ('灭火瓶', '手提式灭火瓶', '海伦灭火瓶'),
    '酒测': ('酒精测试', '酒精检测', '饮酒检测'),
    '酒精测试': ('酒测', '酒精检测'),
    '酒精检测': ('酒测', '酒精测试'),
    '氧气瓶': ('手提式氧气瓶', '便携式氧气瓶'),
    '手提式氧气瓶': ('氧气瓶', '便携式氧气瓶'),
    '便携式氧气瓶': ('氧气瓶', '手提式氧气瓶'),
    '应急门': ('应急出口', '紧急出口'),
    '应急出口': ('应急门', '紧急出口'),
    '滑梯': ('充气滑梯', '应急滑梯', '逃生滑梯'),
    '充气滑梯': ('滑梯', '应急滑梯'),
    '应急滑梯': ('滑梯', '充气滑梯'),
    '防烟面罩': ('防烟呼吸器', 'pbe'),
    '防烟呼吸器': ('防烟面罩', 'pbe'),
    'pbe': ('防烟面罩', '防烟呼吸器'),
    '除颤仪': ('aed', '自动体外除颤器'),
    'aed': ('除颤仪', '自动体外除颤器'),
    '无陪儿童': ('无人陪伴儿童', 'um'),
    '无人陪伴儿童': ('无陪儿童', 'um'),
    'um': ('无陪儿童', '无人陪伴儿童'),
    '登机证': ('空勤登机证',),
    '空勤登机证': ('登机证',),
    '体检证': ('体检合格证',),
    '体检合格证': ('体检证',),
    '训练证': ('训练合格证',),
    '训练合格证': ('训练证',),
    '重度颠簸': ('严重颠簸', '颠簸'),
    '严重颠簸': ('重度颠簸', '颠簸'),
    '释压': ('客舱释压', '座舱释压', '失压'),
    '失压': ('释压', '客舱释压', '座舱释压'),
    'ped': ('便携式电子设备', '电子设备'),
    '便携式电子设备': ('ped', '电子设备'),
    'mel': ('最低设备清单',),
    '最低设备清单': ('mel',),
    'elt': ('应急定位发射机',),
    '应急定位发射机': ('elt',),
    '预位': ('滑梯预位', '舱门预位'),
    '解除预位': ('滑梯解除预位', '撤除预位'),
    '撤除预位': ('解除预位', '滑梯解除预位'),
    '复诵': ('口述复诵', '交叉核对', '交叉检查'),
    '航前会': ('航前协作会', '航前准备会', '航前协作'),
    '急救箱': ('应急医疗箱', 'fak', 'emk'),
    '应急医疗箱': ('急救箱', 'emk'),
    'emk': ('应急医疗箱', '急救箱'),
    '卫生防疫包': ('upk', '防疫包'),
    '防疫包': ('卫生防疫包', 'upk'),
    'upk': ('卫生防疫包', '防疫包'),
    '离线': ('没网', '断网', '无网'),
    '没网': ('离线', '断网'),
    '断网': ('离线', '没网'),
    '无网': ('离线', '断网'),
    'asr': ('实时转写', '语音转写', '语音识别'),
    '实时转写': ('asr', '语音转写'),
    '语音转写': ('asr', '实时转写'),
    '补录': ('补充会议', '补充发言'),
    '补充会议': ('补录', '补充发言'),
    '补充发言': ('补录', '补充会议'),
    '声音': ('录音',),
    '录音': ('声音',),
}

_CN_SMALL_DIGIT_TO_NUM: dict[str, str] = {
    '一': '1', '二': '2', '两': '2', '三': '3', '四': '4',
    '五': '5', '六': '6', '七': '7', '八': '8', '九': '9', '十': '10',
}
_NUM_TO_CN_SMALL_DIGITS: dict[str, tuple[str, ...]] = {
    '1': ('一',),
    '2': ('二', '两'),
    '3': ('三',),
    '4': ('四',),
    '5': ('五',),
    '6': ('六',),
    '7': ('七',),
    '8': ('八',),
    '9': ('九',),
    '10': ('十',),
}
_CN_MULTI_CHAR_UNITS = frozenset({
    '小时', '分钟', '厘米', '毫米', '公里', '千克', '公斤', '毫升', '周岁', '英尺',
})
_CN_NUM_UNIT_EXPR = re.compile(
    r'(?<![\d.一二两三四五六七八九十百千零〇])([一二两三四五六七八九十])\s*(?:个)?\s*'
    r'(小时|分钟|厘米|毫米|公里|千克|公斤|毫升|周岁|英尺)',
)
_NUM_UNIT_EXPR = re.compile(
    r'(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*(?:个)?\s*'
    r'(ms|sec|min|hr|kwh|kw|kg|mg|ml|cm|mm|km|wh|psi|mah|mhz|kts|kt|ft|nm|°c|℃|%|％|'
    r'小时|分钟|厘米|毫米|公里|千克|公斤|毫升|周岁|英尺|分|秒|天|日|周|月|年|米|克|升|度|人|名|个|块|件|次|条|排|座)'
    r'(?![a-z0-9])',
    re.I,
)


def merge_qa_synonyms(custom: dict[str, list[str]] | None = None) -> dict[str, tuple[str, ...]]:
    """Merge built-in aviation synonyms with optional config-provided `qa.synonyms`."""
    merged: dict[str, list[str]] = {k: list(v) for k, v in DEFAULT_QA_SYNONYMS.items()}
    if isinstance(custom, dict):
        for raw_key, raw_vals in custom.items():
            if not isinstance(raw_key, str) or not raw_key.strip() or not isinstance(raw_vals, (list, tuple, set)):
                continue
            key = normalize('NFKC', raw_key).casefold().strip()
            vals = [
                normalize('NFKC', v).casefold().strip()
                for v in raw_vals
                if isinstance(v, str) and v.strip()
            ]
            if not key or not vals:
                continue
            bucket = merged.setdefault(key, [])
            for v in vals:
                if v != key and v not in bucket:
                    bucket.append(v)
                rev = merged.setdefault(v, [])
                if key != v and key not in rev:
                    rev.append(key)
    return {k: tuple(v) for k, v in merged.items()}


def extract_num_unit_pairs(text: str) -> tuple[tuple[str, str], ...]:
    """Extract deduplicated `(number, unit)` pairs like `('1', '小时')` or `('100', 'wh')` (Arabic + Chinese 1–10)."""
    if not text:
        return ()
    norm = normalize('NFKC', text).casefold()
    pairs: list[tuple[str, str]] = []
    for match in _NUM_UNIT_EXPR.finditer(norm):
        num_raw, unit_raw = match.group(1), match.group(2)
        if '.' in num_raw:
            whole, frac = num_raw.split('.', 1)
            frac_trim = frac.rstrip('0')
            num_norm = f'{int(whole)}.{frac_trim}' if frac_trim else str(int(whole))
        else:
            num_norm = str(int(num_raw))
        pair = (num_norm, unit_raw)
        if pair not in pairs:
            pairs.append(pair)
    for match in _CN_NUM_UNIT_EXPR.finditer(norm):
        num_norm = _CN_SMALL_DIGIT_TO_NUM[match.group(1)]
        pair = (num_norm, match.group(2))
        if pair not in pairs:
            pairs.append(pair)
    return tuple(pairs)


@lru_cache(maxsize=512)
def num_unit_match_pattern(num: str, unit: str) -> re.Pattern[str]:
    tail_guard = r'(?![a-z0-9])' if unit[-1].isascii() and unit[-1].isalnum() else ''
    num_pat = re.escape(num)
    if '.' not in num:
        num_pat = rf'0*{num_pat}(?!\.\d)'
    gap = r'\s*' if (unit[0].isascii() and unit[0].isalnum()) else r'\s*(?:个)?\s*'
    arabic = rf'(?<![\d.]){num_pat}'
    cn_alts = _NUM_TO_CN_SMALL_DIGITS.get(num) if unit in _CN_MULTI_CHAR_UNITS else None
    if cn_alts:
        cn_expr = rf'(?<![\d.一二两三四五六七八九十百千零〇])(?:{"|".join(cn_alts)})'
        num_expr = rf'(?:{arabic}|{cn_expr})'
    else:
        num_expr = arabic
    return re.compile(rf'{num_expr}{gap}{re.escape(unit)}{tail_guard}', re.I)


def is_pure_num_unit_query(text: str) -> bool:
    """True when the query consists solely of number+unit expression(s) plus punctuation/whitespace."""
    if not text:
        return False
    norm = normalize('NFKC', text).casefold()
    if not (_NUM_UNIT_EXPR.search(norm) or _CN_NUM_UNIT_EXPR.search(norm)):
        return False
    residual = _CN_NUM_UNIT_EXPR.sub('', _NUM_UNIT_EXPR.sub('', norm))
    return not bool(re.search(r'[\u3400-\u9fffa-z0-9]', residual))
