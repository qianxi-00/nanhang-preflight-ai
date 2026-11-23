"""加载并校验 docs/静态SOP.json 的启用规则。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .models import Point, Rule

EXPECTED_RULES = 13
EXPECTED_POINTS = 43
EXPECTED_ANY_RULES = 1


class RuleError(ValueError):
    pass


def load_rules(path: Path) -> tuple[Rule, ...]:
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise RuleError(f"SOP 文件不存在：{path}") from exc
    except json.JSONDecodeError as exc:
        raise RuleError(f"SOP JSON 解析失败：{exc}") from exc
    if not isinstance(data, list):
        raise RuleError("SOP 顶层必须是规则数组")

    rules: list[Rule] = []
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            raise RuleError(f"第 {index + 1} 条规则不是对象")
        if item.get("enabled", True) is False:
            continue
        try:
            rule_id = str(item["id"]).strip()
            name = str(item["name"]).strip()
            slot = str(item["slot"]).strip()
            risk_level = str(item["riskLevel"]).strip()
            coverage_mode = str(item["coverageMode"]).strip()
            recognition_prompt = str(item["recognitionPrompt"]).strip()
            raw_points = item["recognitionPoints"]
        except KeyError as exc:
            raise RuleError(f"规则 {item.get('id', index + 1)} 缺少字段 {exc}") from exc
        if not rule_id or not name:
            raise RuleError(f"第 {index + 1} 条规则 id/name 为空")
        if coverage_mode not in {"all", "any"}:
            raise RuleError(f"{rule_id} coverageMode 非法：{coverage_mode}")
        if not recognition_prompt:
            raise RuleError(f"{rule_id} recognitionPrompt 为空")
        if not isinstance(raw_points, list) or not raw_points:
            raise RuleError(f"{rule_id} recognitionPoints 为空")

        points: list[Point] = []
        for raw_point in raw_points:
            if not isinstance(raw_point, dict):
                raise RuleError(f"{rule_id} 的识别要点不是对象")
            point_name = str(raw_point.get("name", "")).strip()
            description = str(raw_point.get("description", "")).strip()
            if not point_name:
                raise RuleError(f"{rule_id} 存在空要点名")
            if not description:
                raise RuleError(f"{rule_id}/{point_name} 描述为空")
            points.append(Point(name=point_name, description=description))
        if len({point.name for point in points}) != len(points):
            raise RuleError(f"{rule_id} 要点名重复")

        rules.append(
            Rule(
                id=rule_id,
                name=name,
                slot=slot,
                risk_level=risk_level,
                coverage_mode=coverage_mode,
                recognition_prompt=recognition_prompt,
                points=tuple(points),
            )
        )

    validate_rule_set(rules)
    return tuple(rules)


def validate_rule_set(rules: tuple[Rule, ...] | list[Rule]) -> None:
    if len(rules) != EXPECTED_RULES:
        raise RuleError(f"启用规则应为 {EXPECTED_RULES} 条，实际 {len(rules)} 条")
    point_count = sum(len(rule.points) for rule in rules)
    if point_count != EXPECTED_POINTS:
        raise RuleError(f"识别要点应为 {EXPECTED_POINTS} 个，实际 {point_count} 个")
    any_count = sum(1 for rule in rules if rule.coverage_mode == "any")
    if any_count != EXPECTED_ANY_RULES:
        raise RuleError(f"any 规则应为 {EXPECTED_ANY_RULES} 条，实际 {any_count} 条")
    ids = [rule.id for rule in rules]
    if len(set(ids)) != len(ids):
        raise RuleError("规则 id 重复")
    names = [rule.name for rule in rules]
    if len(set(names)) != len(names):
        raise RuleError("规则名称重复")


def rules_hash(rules: tuple[Rule, ...]) -> str:
    payload = [rule.to_prompt_dict() for rule in rules]
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def rules_summary(rules: tuple[Rule, ...]) -> str:
    point_count = sum(len(rule.points) for rule in rules)
    any_count = sum(1 for rule in rules if rule.coverage_mode == "any")
    lines = [f"启用规则 {len(rules)} 条，识别要点 {point_count} 个（any {any_count} 条）"]
    for rule in rules:
        lines.append(
            f"- {rule.id} {rule.name} | {rule.coverage_mode} | "
            f"{rule.slot} | {rule.risk_level} | {len(rule.points)} 点"
        )
    return "\n".join(lines)
