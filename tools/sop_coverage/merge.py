"""确定性合并：初审、复核、缺项检索、终裁与规则状态。"""

from __future__ import annotations

from collections import Counter
from typing import Any

from .models import Rule


def _copy_point(point: dict[str, Any], stage: str) -> dict[str, Any]:
    return {
        "name": point["name"],
        "hit": bool(point.get("hit")),
        "not_applicable": bool(point.get("not_applicable")),
        "reason": str(point.get("reason", "")),
        "confidence": float(point.get("confidence", 0.0) or 0.0),
        "evidence": [dict(item) for item in point.get("evidence", [])],
        "stage": stage,
        "failed": False,
        "disputed": False,
        "unverified": False,
        "second_chance": False,
    }


def _failed_point(name: str, message: str) -> dict[str, Any]:
    return {
        "name": name,
        "hit": False,
        "not_applicable": False,
        "reason": message,
        "confidence": 0.0,
        "evidence": [],
        "stage": "none",
        "failed": True,
        "disputed": False,
        "unverified": False,
        "second_chance": False,
    }


def _from_c(point: dict[str, Any], name: str) -> dict[str, Any]:
    evidence = []
    if point.get("hit") and point.get("seq") is not None and point.get("quote"):
        evidence.append({"seq": point["seq"], "quote": point["quote"]})
    return {
        "name": name,
        "hit": bool(point.get("hit")),
        "not_applicable": False,
        "reason": str(point.get("reason", "")),
        "confidence": 0.6 if point.get("hit") else 0.0,
        "evidence": evidence,
        "stage": "c",
        "failed": False,
        "disputed": False,
        "unverified": False,
        "second_chance": True,
    }


def _same(point_a: dict[str, Any], point_b: dict[str, Any]) -> bool:
    return bool(point_a.get("hit")) == bool(point_b.get("hit")) and bool(
        point_a.get("not_applicable")
    ) == bool(point_b.get("not_applicable"))


def _point_by_name(result: dict[str, Any] | None, name: str) -> dict[str, Any] | None:
    if not result:
        return None
    for point in result.get("points", []):
        if point.get("name") == name:
            return point
    return None


def merge_rule(
    rule: Rule,
    result_a: dict[str, Any] | None,
    result_b: dict[str, Any] | None,
    c_points: dict[str, dict[str, Any]] | None = None,
    d_points: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    c_points = c_points or {}
    d_points = d_points or {}

    applicable = True
    na_reason = ""
    na_disputed = False
    if result_a and result_b:
        if bool(result_a.get("applicable")) != bool(result_b.get("applicable")):
            na_disputed = True
            # 只有两边都判不适用才降级为不适用；一边认为适用时按适用处理。
            applicable = bool(result_a.get("applicable")) or bool(result_b.get("applicable"))
            na_reason = str(
                result_a.get("not_applicable_reason")
                or result_b.get("not_applicable_reason")
                or ""
            )
        else:
            applicable = bool(result_a.get("applicable"))
            na_reason = str(
                result_a.get("not_applicable_reason")
                or result_b.get("not_applicable_reason")
                or ""
            )
    elif result_a:
        applicable = bool(result_a.get("applicable"))
        na_reason = str(result_a.get("not_applicable_reason") or "")
    elif result_b:
        applicable = bool(result_b.get("applicable"))
        na_reason = str(result_b.get("not_applicable_reason") or "")

    merged_points: list[dict[str, Any]] = []
    for point in rule.points:
        name = point.name
        point_a = _point_by_name(result_a, name)
        point_b = _point_by_name(result_b, name)
        point_c = c_points.get(name)
        point_d = d_points.get(name)

        if not applicable:
            merged_points.append(
                {
                    "name": name,
                    "hit": False,
                    "not_applicable": True,
                    "reason": na_reason or "规则不适用",
                    "confidence": 0.0,
                    "evidence": [],
                    "stage": "rule_na",
                    "failed": False,
                    "disputed": False,
                    "unverified": False,
                    "second_chance": False,
                }
            )
            continue

        if point_d is not None:
            merged = _copy_point({**point_d, "name": name}, "d")
        elif point_a is not None and point_b is not None:
            if point_a.get("failed") and point_b.get("failed"):
                merged = _failed_point(name, "初审与复核均失败")
            elif point_a.get("failed"):
                merged = _copy_point(point_b, "b")
                merged["unverified"] = True
            elif point_b.get("failed"):
                merged = _copy_point(point_a, "a")
                merged["unverified"] = True
            elif _same(point_a, point_b):
                merged = _copy_point(point_b, "ab")
                merged["confidence"] = max(
                    float(point_a.get("confidence", 0.0) or 0.0),
                    float(point_b.get("confidence", 0.0) or 0.0),
                )
            else:
                merged = _copy_point(point_b, "b")
                merged["disputed"] = True
        elif point_a is not None:
            if point_a.get("failed"):
                merged = _failed_point(name, "初审失败且复核缺失")
            else:
                merged = _copy_point(point_a, "a")
                merged["unverified"] = True
        elif point_b is not None:
            if point_b.get("failed"):
                merged = _failed_point(name, "复核失败且初审缺失")
            else:
                merged = _copy_point(point_b, "b")
                merged["unverified"] = True
        elif point_c is not None and point_c.get("hit"):
            merged = _from_c(point_c, name)
        else:
            merged = _failed_point(name, "初审与复核均未返回该要点")

        if (
            merged.get("hit") is False
            and not merged.get("failed")
            and not merged.get("not_applicable")
            and point_c is not None
            and point_c.get("hit")
            and point_d is None
        ):
            merged = _from_c(point_c, name)

        merged_points.append(merged)

    result = {
        "rule_id": rule.id,
        "applicable": applicable,
        "not_applicable_reason": na_reason,
        "na_disputed": na_disputed,
        "points": merged_points,
    }
    result["status"] = rule_status(rule, result)
    return result


def rule_status(rule: Rule, result: dict[str, Any]) -> str:
    if not result.get("applicable"):
        return "not_applicable"
    points = result.get("points", [])
    if any(point.get("failed") for point in points):
        return "judge_failed"
    applicable_points = [point for point in points if not point.get("not_applicable")]
    if not applicable_points:
        return "judge_failed"
    if rule.coverage_mode == "any":
        return "covered" if any(point.get("hit") for point in applicable_points) else "uncovered"
    return "covered" if all(point.get("hit") for point in applicable_points) else "uncovered"


def point_status(point: dict[str, Any]) -> str:
    if point.get("failed"):
        return "failed"
    if point.get("not_applicable"):
        return "not_applicable"
    return "hit" if point.get("hit") else "miss"


def merge_meeting(
    meeting_id: str,
    rules: tuple[Rule, ...],
    a_map: dict[str, dict[str, Any]],
    b_map: dict[str, dict[str, Any]],
    c_map: dict[str, dict[str, dict[str, Any]]] | None = None,
    d_map: dict[str, dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    c_map = c_map or {}
    d_map = d_map or {}
    rule_results = [
        merge_rule(
            rule,
            a_map.get(rule.id),
            b_map.get(rule.id),
            c_map.get(rule.id, {}),
            d_map.get(rule.id, {}),
        )
        for rule in rules
    ]
    return {"meeting_id": meeting_id, "rules": rule_results}


def compute_metrics(
    meetings: list[dict[str, Any]],
    rules: tuple[Rule, ...],
) -> dict[str, Any]:
    rule_counts: Counter[str] = Counter()
    point_counts: Counter[str] = Counter()
    per_rule = {
        rule.id: {
            "rule_id": rule.id,
            "name": rule.name,
            "slot": rule.slot,
            "risk_level": rule.risk_level,
            "coverage_mode": rule.coverage_mode,
            "covered": 0,
            "uncovered": 0,
            "not_applicable": 0,
            "judge_failed": 0,
            "missing_points": Counter(),
        }
        for rule in rules
    }
    per_point: dict[tuple[str, str], dict[str, Any]] = {}
    for rule in rules:
        for point in rule.points:
            per_point[(rule.id, point.name)] = {
                "rule_id": rule.id,
                "rule_name": rule.name,
                "point_name": point.name,
                "hit": 0,
                "miss": 0,
                "not_applicable": 0,
                "failed": 0,
            }

    for meeting in meetings:
        for result in meeting.get("rules", []):
            status = result.get("status", "judge_failed")
            rule_counts[status] += 1
            rule_id = result.get("rule_id")
            if rule_id in per_rule:
                per_rule[rule_id][status] += 1
            for point in result.get("points", []):
                pstatus = point_status(point)
                point_counts[pstatus] += 1
                key = (rule_id, point.get("name"))
                if key in per_point:
                    per_point[key][pstatus] += 1
                if pstatus == "miss" and rule_id in per_rule:
                    per_rule[rule_id]["missing_points"][point.get("name")] += 1

    rules_total = len(meetings) * len(rules)
    points_total = sum(len(rule.points) for rule in rules) * len(meetings)
    rules_na = rule_counts["not_applicable"]
    rules_failed = rule_counts["judge_failed"]
    rules_covered = rule_counts["covered"]
    rules_applicable = rules_total - rules_na - rules_failed
    points_na = point_counts["not_applicable"]
    points_failed = point_counts["failed"]
    points_hit = point_counts["hit"]
    points_applicable = points_total - points_na - points_failed

    return {
        "meetings": len(meetings),
        "rules_total": rules_total,
        "rules_covered": rules_covered,
        "rules_uncovered": rule_counts["uncovered"],
        "rules_not_applicable": rules_na,
        "rules_failed": rules_failed,
        "rules_applicable": rules_applicable,
        "rule_rate_full": (rules_covered / rules_total) if rules_total else 0.0,
        "rule_rate_applicable": (rules_covered / rules_applicable) if rules_applicable else 0.0,
        "points_total": points_total,
        "points_hit": points_hit,
        "points_miss": point_counts["miss"],
        "points_not_applicable": points_na,
        "points_failed": points_failed,
        "points_applicable": points_applicable,
        "point_rate_full": (points_hit / points_total) if points_total else 0.0,
        "point_rate_applicable": (points_hit / points_applicable) if points_applicable else 0.0,
        "per_rule": per_rule,
        "per_point": per_point,
    }
