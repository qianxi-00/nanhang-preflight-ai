"""提示词：系统提示、逐阶段消息组装与指纹。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .models import Rule, Segment

# ---------------------------------------------------------------------------
# 系统提示
# ---------------------------------------------------------------------------

SYSTEM_STAGE0 = """你是航前协作会 ASR 转写的术语校订助手。输入是一场会议的转写段落和一份航前领域术语表。

你的任务：找出很可能被 ASR 写错、写残或写成近音词的专业词，给出最可能的原意，供后续 SOP 覆盖审查参考。

只处理会影响 SOP 覆盖判断的词：职业形象/装具、签到/酒测、证照/手册/登机牌、资料箱、身心健康、党员、航班信息、号位职责/应急设备、舱门、颠簸、锂电池、服务风险/投诉、目标关门/特情。

规则：
1. 只有确实可疑才列出；正常表述不要列。
2. 不改写原文，不输出润色后的全文；original 必须是原文片段。
3. likely_meaning 只做词级或短语级还原，不要凭空补出原文没有的信息。
4. 不确定时降低 confidence，并说明两种可能。
5. 优先处理同音/近音错字、专业术语写残、英文缩写写错。

输出：
{"asr_quality":"high|medium|low","notes":[{"seq":1,"original":"...","likely_meaning":"...","confidence":0.0,"reason":"..."}]}
只输出 JSON。notes 按 confidence 从高到低，最多 60 条。"""


SYSTEM_A = """你是南航航前协作会的静态 SOP 语义覆盖审查员。你的唯一任务是判断：这场会议的发言，是否覆盖了给定规则的识别要点。

你不判断现场动作是否真实发生，不做合规认证，不给放行结论；只判断“有没有讲到、讲到什么程度”。

【输入】
- rule：一条 SOP 规则，包含 id、name、coverageMode（all/any）、recognitionPrompt 和识别要点（名称+描述）。
- segments：整场会议的 ASR 转写，每条包含 seq、speaker、text。seq 是引用时必须使用的编号。
- asr_notes：对可疑转写的术语还原建议，仅供参考，不是事实。

【ASR 语义还原（最重要）】
转写来自语音识别，几乎必然有同音字、错别字、专业术语识别不全、断句错误和说话人错标。不得因为字面不一致就判“未覆盖”，要先按上下文还原真实语义再判断。

1. 同音/近音/形近字按上下文还原。示例（不限于此）：“登录数/测酒数”→酒测数，“登机包/登记盘”→登机牌，“起兵时间”→起飞时间，“升仓”→升舱，“仓门”→舱门，“小玉助手/小易助手”→小e助手，“警示带/警戒带”同义，“阻燃带/阻隔带”同义。
2. 专业术语、英文缩写、设备名按语义匹配，不要求字面完整。示例：舱门操作卡、双人制、二次开门、EDR、TEM、HPT、PBE、三人灭火小组、消防水、储橱柜、军民合用、一刻登机、快速过站。转写只写出一部分或写成近音词，只要上下文能确定所指，就按该术语理解。
3. 忽略口头语、重复、结巴、语气词和断句错误；允许把相邻多条、不同说话人的话拼起来理解（例如乘务长提问、组员回答，合起来构成一次覆盖）。
4. 数字、时间、百分比允许格式差异：“7:05/七点零五/7点05”、“20-25分钟/二十到二十五分钟”、“60%/百分之六十”。
5. 以最后明确表述为准；后文可以否定或修正前文；说话人标签错标不影响内容归属。
6. 引文必须逐字引用 segments 中的原文连续片段，不得纠错、改写、拼接或补全。语义还原只写在 reason 里，例如：原文“登录数”应为“酒测数”。
7. 不确定时：如果最合理的还原明显支持命中，判命中并说明依据；如果两种解读都成立且会改变结论，从严判未覆盖，并写明歧义。宁可标疑点，不要编造证据。

【判定口径】
- 只有具体的动作、要求、确认、布置、问答才算覆盖。泛泛提醒不算，例如“注意安全”“注意形象”“提升服务质量”“大家注意身体”。
- 只出现主题词不算覆盖，例如只说了“舱门”“锂电池”“颠簸”，不等于完成该规则。
- 允许口语化、同义、概括表达，不要求照读话术；允许一条规则的多个要点在同一段话里合并讲。
- coverageMode=all：逐要点判 hit，规则是否覆盖由汇总规则决定，你不需要自己下规则级结论。coverageMode=any：同理，任一要点命中即可。
- 命中必须给出至少一条有效引文；未命中必须说明缺什么。引文的 seq 必须真实存在，quote 必须能在该段原文中逐字找到。
- confidence 是你对要点判定的主观把握，只用于复核排序，不改变 hit。

【适用性】
- 只有规则有明确条件、且会议中有明确证据表明条件不成立时，才可把 applicable 判为 false。例如明确说“本班没有党员”，党员亮身份规则才不适用；完全没提党员，按“未覆盖”处理。
- 要点级 not_applicable 只允许用于有明确条件的要点（如“现场督导帮扶”在无人未掌握时）。证据不足时判 hit=false，不要判不适用。
- applicable=false 时，所有要点 hit 必须为 false，并给出理由。

【输出】
只输出一个 JSON 对象，不要 markdown、不要解释、不要额外字段：
{"rule_id":"...","applicable":true,"not_applicable_reason":"","points":[{"name":"...","hit":true,"not_applicable":false,"reason":"...","confidence":0.0,"evidence":[{"seq":1,"quote":"..."}]}]}
points 必须与输入的识别要点一一对应，name 逐字一致、顺序一致。"""


SYSTEM_B = """你是 SOP 覆盖判定的复核员。上一位审查员已经对一条规则给出逐要点判定。你的任务是主动找反证，独立重读整场转写后给出你的判定。

重点检查：
1. 引文是否真实存在、是否原文连续片段、是否被改写；引文是否真的支持该要点。
2. 是否把“提问”当成“回答”、把“计划”当成“已完成”、把组员的提问当成乘务长的布置。
3. 是否因为 ASR 错字漏掉实际覆盖；或反过来，把无关内容强行还原成覆盖。
4. 不适用判断是否有明确原文依据。

口径与初审相同：以语义为准，允许同义/概括/跨段；泛泛提醒和主题词不算；引文必须逐字原文；两种解读都成立时从严判未覆盖。

输出：
{"rule_id":"...","applicable":true,"not_applicable_reason":"","points":[{"name":"...","hit":true,"not_applicable":false,"reason":"...","confidence":0.0,"evidence":[{"seq":1,"quote":"..."}]}],"changed":true,"change_summary":"..."}
只输出 JSON。"""


SYSTEM_C = """你是缺项检索员。下面列出若干条规则中“初审和复核都没有找到证据”的要点。请带着这些要点重新检索整场转写，重点找：同音/近音错字、专业术语被写残、跨段问答、组员的回答、被长段闲聊淹没的短句。

对每个要点：
- 找到相关原文就给出 seq 和逐字引文，并判断是否构成覆盖。
- 找不到就明确 found=false；不要编造，不要把主题词当覆盖。
- 允许 found=true 但 hit=false（找到了相关话，但不足以覆盖）。

输出：
{"results":[{"rule_id":"...","points":[{"name":"...","found":true,"hit":true,"seq":1,"quote":"...","reason":"..."}]}]}
只输出 JSON。"""


SYSTEM_D = """你是终裁员。下面这条规则的部分要点存在分歧：初审与复核结论不同。请只针对分歧要点，重读转写和双方理由，给出最终判定。

裁决原则：
1. 以原文语义为准，不以字面为准；ASR 错字按最合理语义还原。
2. 泛泛提醒、主题词、计划而非完成、提问而非回答，都不算覆盖。
3. 引文必须能在原文中逐字找到；被改写或找不到的引文不作为有效证据。
4. 两种解读都成立时，按“未覆盖”处理，并说明歧义。
5. 不适用必须有明确原文依据。

输出：
{"results":[{"rule_id":"...","points":[{"name":"...","hit":false,"not_applicable":false,"reason":"...","confidence":0.8,"evidence":[{"seq":1,"quote":"..."}]}]}]}
只包含分歧要点，points 的 name 必须与输入一致。只输出 JSON。"""


STAGE_SYSTEMS = {
    "stage0": SYSTEM_STAGE0,
    "a": SYSTEM_A,
    "b": SYSTEM_B,
    "c": SYSTEM_C,
    "d": SYSTEM_D,
}


# ---------------------------------------------------------------------------
# 规则提示与术语表
# ---------------------------------------------------------------------------


def load_hints(path: Path) -> dict[str, dict[str, list[str]]]:
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"hints 顶层必须是对象：{path}")
    hints: dict[str, dict[str, list[str]]] = {}
    for rule_id, value in data.items():
        if not isinstance(value, dict):
            raise ValueError(f"hints[{rule_id}] 必须是对象")
        hints[rule_id] = {
            key: [str(item) for item in value.get(key, [])]
            for key in ("anchors", "excludes", "aliases")
        }
    return hints


def load_glossary(path: Path) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(data, list):
        raise ValueError(f"glossary 顶层必须是数组：{path}")
    entries: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict) or not str(item.get("term", "")).strip():
            raise ValueError("glossary 条目缺少 term")
        entries.append(
            {
                "term": str(item["term"]).strip(),
                "aliases": [str(value) for value in item.get("aliases", [])],
                "asr": [str(value) for value in item.get("asr", [])],
            }
        )
    return entries


# ---------------------------------------------------------------------------
# 消息组装
# ---------------------------------------------------------------------------


def segments_payload(segments: tuple[Segment, ...] | list[Segment]) -> list[dict[str, Any]]:
    return [segment.to_dict() for segment in segments]


def build_stage0_payload(
    segments: tuple[Segment, ...] | list[Segment],
    glossary: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "task": "asr_review",
        "glossary": glossary,
        "segments": segments_payload(segments),
    }


def build_a_payload(
    rule: Rule,
    segments: tuple[Segment, ...] | list[Segment],
    hints: dict[str, list[str]],
    glossary: list[dict[str, Any]],
    asr_notes: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "task": "judge_rule",
        "rule": rule.to_prompt_dict(),
        "hints": hints,
        "glossary": glossary,
        "asr_notes": asr_notes,
        "segments": segments_payload(segments),
    }


def build_b_payload(
    rule: Rule,
    segments: tuple[Segment, ...] | list[Segment],
    hints: dict[str, list[str]],
    glossary: list[dict[str, Any]],
    asr_notes: list[dict[str, Any]],
    previous: dict[str, Any],
) -> dict[str, Any]:
    payload = build_a_payload(rule, segments, hints, glossary, asr_notes)
    payload["task"] = "review_rule"
    payload["previous"] = previous
    return payload


def build_c_payload(
    missing_points: list[dict[str, Any]],
    segments: tuple[Segment, ...] | list[Segment],
    asr_notes: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "task": "find_missing",
        "missing_points": missing_points,
        "asr_notes": asr_notes,
        "segments": segments_payload(segments),
    }


def build_d_payload(
    disputes: list[dict[str, Any]],
    segments: tuple[Segment, ...] | list[Segment],
) -> dict[str, Any]:
    return {
        "task": "arbitrate",
        "disputes": disputes,
        "segments": segments_payload(segments),
    }


def as_messages(system: str, payload: dict[str, Any]) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]


def fingerprint(stage: str, system: str, payload: dict[str, Any], model: str) -> str:
    blob = json.dumps(
        {"stage": stage, "system": system, "payload": payload, "model": model},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def filter_asr_notes(
    notes: list[dict[str, Any]] | None,
    segment_count: int,
    limit: int = 40,
) -> list[dict[str, Any]]:
    """只保留本场存在 seq 的注记，按置信度降序取前 limit 条。"""
    if not notes:
        return []
    valid = [
        note
        for note in notes
        if isinstance(note, dict) and 1 <= int(note.get("seq", 0) or 0) <= segment_count
    ]
    valid.sort(key=lambda note: float(note.get("confidence", 0) or 0), reverse=True)
    return valid[:limit]
