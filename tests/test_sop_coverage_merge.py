from __future__ import annotations

from tools.sop_coverage.merge import (
    compute_metrics,
    merge_meeting,
    merge_rule,
    point_status,
)
from tools.sop_coverage.models import Point, Rule

RULE = Rule(
    id="r1",
    name="测试规则",
    slot="协作确认",
    risk_level="高",
    coverage_mode="all",
    recognition_prompt="prompt",
    points=(Point("甲", "描述甲"), Point("乙", "描述乙")),
)


def point(name: str, hit: bool, **overrides):
    data = {
        "name": name,
        "hit": hit,
        "not_applicable": False,
        "reason": "",
        "confidence": 0.8,
        "evidence": [{"seq": 1, "quote": "原文"}] if hit else [],
        "failed": False,
    }
    data.update(overrides)
    return data


def result(applicable: bool = True, na_reason: str = "", points=None):
    return {
        "rule_id": RULE.id,
        "applicable": applicable,
        "not_applicable_reason": na_reason,
        "points": points or [point(name, True) for name in RULE.point_names],
    }


def test_agreeing_results_merge_to_hit() -> None:
    merged = merge_rule(RULE, result(), result())
    assert merged["status"] == "covered"
    assert [item["stage"] for item in merged["points"]] == ["ab", "ab"]
    assert all(point_status(item) == "hit" for item in merged["points"])


def test_disagreement_takes_b_and_marks_disputed() -> None:
    a = result(points=[point("甲", True), point("乙", True)])
    b = result(points=[point("甲", False), point("乙", True)])
    merged = merge_rule(RULE, a, b)
    assert merged["points"][0]["hit"] is False
    assert merged["points"][0]["disputed"] is True
    assert merged["points"][0]["stage"] == "b"
    assert merged["status"] == "uncovered"


def test_failed_side_falls_back_to_other() -> None:
    a = result(points=[point("甲", False, failed=True), point("乙", True)])
    b = result(points=[point("甲", True), point("乙", True)])
    merged = merge_rule(RULE, a, b)
    assert merged["points"][0]["hit"] is True
    assert merged["points"][0]["unverified"] is True
    assert merged["status"] == "covered"


def test_both_failed_is_judge_failed() -> None:
    a = result(points=[point("甲", False, failed=True), point("乙", False, failed=True)])
    b = result(points=[point("甲", False, failed=True), point("乙", False, failed=True)])
    merged = merge_rule(RULE, a, b)
    assert merged["status"] == "judge_failed"
    assert all(point_status(item) == "failed" for item in merged["points"])


def test_c_second_chance_rescues_miss() -> None:
    a = result(points=[point("甲", False), point("乙", True)])
    b = result(points=[point("甲", False), point("乙", True)])
    c = {"甲": {"rule_id": RULE.id, "name": "甲", "found": True, "hit": True, "seq": 1, "quote": "原文", "reason": ""}}
    merged = merge_rule(RULE, a, b, c_points=c)
    assert merged["points"][0]["hit"] is True
    assert merged["points"][0]["stage"] == "c"
    assert merged["points"][0]["second_chance"] is True
    assert merged["status"] == "covered"


def test_d_overrides_all() -> None:
    a = result(points=[point("甲", True), point("乙", True)])
    b = result(points=[point("甲", True), point("乙", True)])
    d = {"甲": point("甲", False, reason="终裁未命中")}
    merged = merge_rule(RULE, a, b, d_points=d)
    assert merged["points"][0]["hit"] is False
    assert merged["points"][0]["stage"] == "d"
    assert merged["status"] == "uncovered"


def test_rule_not_applicable_marks_all_points() -> None:
    a = result(applicable=False, na_reason="本航班无党员")
    b = result(applicable=False, na_reason="本航班无党员")
    merged = merge_rule(RULE, a, b)
    assert merged["applicable"] is False
    assert merged["status"] == "not_applicable"
    assert all(point_status(item) == "not_applicable" for item in merged["points"])


def test_na_dispute_prefers_applicable() -> None:
    a = result(applicable=False, na_reason="无党员")
    b = result()
    merged = merge_rule(RULE, a, b)
    assert merged["applicable"] is True
    assert merged["na_disputed"] is True
    assert merged["status"] == "covered"


def test_any_mode_needs_only_one_hit() -> None:
    any_rule = Rule(
        id="r2",
        name="任一规则",
        slot="服务必讲",
        risk_level="中",
        coverage_mode="any",
        recognition_prompt="prompt",
        points=(Point("甲", "描述甲"), Point("乙", "描述乙")),
    )
    a = result(points=[point("甲", True), point("乙", False)])
    b = result(points=[point("甲", True), point("乙", False)])
    merged = merge_rule(any_rule, a, b)
    assert merged["status"] == "covered"

    a = result(points=[point("甲", False), point("乙", False)])
    merged = merge_rule(any_rule, a, a)
    assert merged["status"] == "uncovered"


def test_metrics_two_denominators() -> None:
    covered = merge_meeting("m1", (RULE,), {RULE.id: result()}, {RULE.id: result()})
    missed = merge_meeting(
        "m2",
        (RULE,),
        {RULE.id: result(points=[point("甲", False), point("乙", False)])},
        {RULE.id: result(points=[point("甲", False), point("乙", False)])},
    )
    metrics = compute_metrics([covered, missed], (RULE,))
    assert metrics["rules_total"] == 2
    assert metrics["rules_covered"] == 1
    assert metrics["rules_uncovered"] == 1
    assert metrics["rules_applicable"] == 2
    assert metrics["rule_rate_applicable"] == 0.5
    assert metrics["points_total"] == 4
    assert metrics["points_hit"] == 2
    assert metrics["per_rule"][RULE.id]["missing_points"]["甲"] == 1
