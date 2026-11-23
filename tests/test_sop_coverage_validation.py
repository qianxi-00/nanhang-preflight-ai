from __future__ import annotations

from pathlib import Path

import pytest

from tools.sop_coverage.judge import (
    ValidationError,
    validate_c_result,
    validate_d_result,
    validate_rule_result,
    validate_stage0_result,
)
from tools.sop_coverage.models import Segment
from tools.sop_coverage.rules import load_rules

ROOT = Path(__file__).resolve().parents[1]
RULE = load_rules(ROOT / "docs" / "静态SOP.json")[1]  # sop-base-02，3 个要点
SEGMENTS = (
    Segment(1, "Speaker0", "今天大家签到以后统一做酒测，有异常立即报告。"),
    Segment(2, "Speaker1", "好的，收到。"),
)
QUOTE = "统一做酒测"


def point(name: str, hit: bool = True, **overrides):
    data = {
        "name": name,
        "hit": hit,
        "not_applicable": False,
        "reason": "",
        "confidence": 0.8,
        "evidence": [{"seq": 1, "quote": QUOTE}] if hit else [],
    }
    data.update(overrides)
    return data


def rule_result(**overrides):
    data = {
        "rule_id": RULE.id,
        "applicable": True,
        "not_applicable_reason": "",
        "points": [point(item.name) for item in RULE.points],
    }
    data.update(overrides)
    return data


def test_valid_rule_result() -> None:
    result = validate_rule_result(rule_result(), RULE, SEGMENTS)
    assert result["rule_id"] == RULE.id
    assert result["applicable"] is True
    assert [item["name"] for item in result["points"]] == list(RULE.point_names)
    assert result["points"][0]["evidence"][0] == {"seq": 1, "quote": QUOTE}


def test_wrong_rule_id_rejected() -> None:
    with pytest.raises(ValidationError, match="rule_id"):
        validate_rule_result(rule_result(rule_id="sop-base-99"), RULE, SEGMENTS)


def test_hit_without_evidence_rejected() -> None:
    data = rule_result(points=[point(item.name) for item in RULE.points])
    data["points"][0]["evidence"] = []
    with pytest.raises(ValidationError, match="没有有效引文"):
        validate_rule_result(data, RULE, SEGMENTS)


def test_quote_must_be_substring() -> None:
    data = rule_result()
    data["points"][0]["evidence"] = [{"seq": 1, "quote": "这句话原文里没有"}]
    with pytest.raises(ValidationError, match="原文中"):
        validate_rule_result(data, RULE, SEGMENTS)


def test_unknown_seq_rejected() -> None:
    data = rule_result()
    data["points"][0]["evidence"] = [{"seq": 99, "quote": QUOTE}]
    with pytest.raises(ValidationError, match="seq"):
        validate_rule_result(data, RULE, SEGMENTS)


def test_wrong_point_order_rejected() -> None:
    data = rule_result()
    data["points"] = list(reversed(data["points"]))
    with pytest.raises(ValidationError, match="要点名不匹配"):
        validate_rule_result(data, RULE, SEGMENTS)


def test_not_applicable_point_requires_reason() -> None:
    data = rule_result()
    data["points"][0] = point(RULE.points[0].name, hit=False, not_applicable=True)
    with pytest.raises(ValidationError, match="reason"):
        validate_rule_result(data, RULE, SEGMENTS)


def test_hit_and_not_applicable_conflict() -> None:
    data = rule_result()
    data["points"][0] = point(RULE.points[0].name, hit=True, not_applicable=True)
    with pytest.raises(ValidationError, match="不能同时"):
        validate_rule_result(data, RULE, SEGMENTS)


def test_rule_not_applicable_requires_reason() -> None:
    data = rule_result(applicable=False, not_applicable_reason="")
    with pytest.raises(ValidationError, match="not_applicable_reason"):
        validate_rule_result(data, RULE, SEGMENTS)


def test_rule_not_applicable_cannot_have_hits() -> None:
    data = rule_result(applicable=False, not_applicable_reason="本航班无党员")
    with pytest.raises(ValidationError, match="hit 必须为 false"):
        validate_rule_result(data, RULE, SEGMENTS)


def test_all_points_not_applicable_but_rule_applicable_rejected() -> None:
    points = [
        point(item.name, hit=False, not_applicable=True, reason="无触发对象")
        for item in RULE.points
    ]
    with pytest.raises(ValidationError, match="前后矛盾"):
        validate_rule_result(rule_result(points=points), RULE, SEGMENTS)


def test_stage0_filters_and_sorts() -> None:
    data = {
        "asr_quality": "unknown",
        "notes": [
            {"seq": 99, "original": "越界", "likely_meaning": "x", "confidence": 0.9},
            {"seq": 1, "original": " 登录数 ", "likely_meaning": "酒测", "confidence": 0.7},
            {"seq": 2, "original": "   ", "likely_meaning": "空白", "confidence": 0.8},
            {"seq": 2, "original": "起兵", "likely_meaning": "起飞", "confidence": 0.9},
        ],
    }
    result = validate_stage0_result(data, SEGMENTS)
    assert result["asr_quality"] == "medium"
    assert [item["seq"] for item in result["notes"]] == [2, 1]
    assert result["notes"][0]["original"] == "起兵"
    assert result["notes"][1]["original"] == "登录数"


def test_c_result_valid_and_errors() -> None:
    name = RULE.points[1].name
    expected = [(RULE.id, name)]
    valid = {
        "results": [
            {
                "rule_id": RULE.id,
                "points": [
                    {
                        "name": name,
                        "found": True,
                        "hit": True,
                        "seq": 1,
                        "quote": QUOTE,
                        "reason": "讲到了",
                    }
                ],
            }
        ]
    }
    result = validate_c_result(valid, expected, SEGMENTS)
    assert result[0]["hit"] is True
    assert result[0]["quote"] == QUOTE

    with pytest.raises(ValidationError, match="未请求"):
        bad = {
            "results": [
                {"rule_id": RULE.id, "points": [{"name": "其它", "found": False, "hit": False}]}
            ]
        }
        validate_c_result(bad, expected, SEGMENTS)

    with pytest.raises(ValidationError, match="hit=true"):
        bad = {
            "results": [
                {"rule_id": RULE.id, "points": [{"name": name, "found": False, "hit": True}]}
            ]
        }
        validate_c_result(bad, expected, SEGMENTS)

    with pytest.raises(ValidationError, match="漏掉"):
        validate_c_result({"results": []}, expected, SEGMENTS)


def test_d_result_valid_and_missing() -> None:
    name = RULE.points[2].name
    expected = [(RULE.id, name)]
    valid = {
        "results": [
            {"rule_id": RULE.id, "points": [point(name)]},
        ]
    }
    result = validate_d_result(valid, expected, SEGMENTS)
    assert result[0]["rule_id"] == RULE.id
    assert result[0]["name"] == name

    with pytest.raises(ValidationError, match="漏掉"):
        validate_d_result({"results": []}, expected, SEGMENTS)


def test_result_blocks_accept_nested_rule_shapes() -> None:
    name = RULE.points[2].name
    expected = [(RULE.id, name)]
    nested_dict = {"results": [{RULE.id: {"points": [point(name)]}}]}
    nested_list = {"results": [{RULE.id: [point(name)]}]}
    for data in (nested_dict, nested_list):
        result = validate_d_result(data, expected, SEGMENTS)
        assert result[0]["rule_id"] == RULE.id
        assert result[0]["name"] == name


def test_result_blocks_accept_unwrapped_rule_mappings() -> None:
    name = RULE.points[2].name
    expected = [(RULE.id, name)]
    shapes = [
        {"results": [{"rule_id": RULE.id, "points": [point(name)]}]},
        {RULE.id: {"points": [point(name)]}},
        {"rule_id": RULE.id, "points": [point(name)]},
    ]
    for data in shapes:
        result = validate_d_result(data, expected, SEGMENTS)
        assert result[0]["name"] == name
