from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.sop_coverage.rules import load_rules, rules_hash, rules_summary

ROOT = Path(__file__).resolve().parents[1]
SOP = ROOT / "docs" / "静态SOP.json"


@pytest.fixture()
def raw_sop() -> list[dict]:
    return json.loads(SOP.read_text(encoding="utf-8"))


def test_real_sop_shape() -> None:
    rules = load_rules(SOP)
    assert len(rules) == 13
    assert sum(len(rule.points) for rule in rules) == 43
    enabled = [rule for rule in json.loads(SOP.read_text(encoding="utf-8")) if rule.get("enabled", True)]
    assert [rule.coverage_mode for rule in rules] == [rule["coverageMode"] for rule in enabled]
    assert [rule.id for rule in rules] == [f"sop-base-{index:02d}" for index in range(1, 14)]
    assert all(rule.recognition_prompt for rule in rules)
    assert all(rule.points for rule in rules)
    assert rules[5].id == "sop-base-06"


def test_to_prompt_dict_roundtrip() -> None:
    rule = load_rules(SOP)[0]
    payload = rule.to_prompt_dict()
    assert payload["id"] == rule.id
    assert payload["recognition_prompt"] == rule.recognition_prompt
    assert [item["name"] for item in payload["points"]] == list(rule.point_names)
    assert all(item["description"] for item in payload["points"])


def test_rules_hash_is_stable() -> None:
    assert rules_hash(load_rules(SOP)) == rules_hash(load_rules(SOP))


def test_accepts_mixed_coverage_modes(tmp_path, raw_sop) -> None:
    raw_sop[0]["coverageMode"] = "all"
    raw_sop[1]["coverageMode"] = "any"
    path = tmp_path / "sop.json"
    path.write_text(json.dumps(raw_sop, ensure_ascii=False), encoding="utf-8")
    assert [rule.coverage_mode for rule in load_rules(path)[:2]] == ["all", "any"]


def test_rejects_wrong_rule_count(tmp_path, raw_sop) -> None:
    path = tmp_path / "sop.json"
    path.write_text(json.dumps(raw_sop[:12], ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="13"):
        load_rules(path)


def test_rejects_empty_prompt(tmp_path, raw_sop) -> None:
    raw_sop[0]["recognitionPrompt"] = ""
    path = tmp_path / "sop.json"
    path.write_text(json.dumps(raw_sop, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="recognitionPrompt"):
        load_rules(path)


def test_rejects_duplicate_rule_id(tmp_path, raw_sop) -> None:
    raw_sop[1]["id"] = raw_sop[0]["id"]
    path = tmp_path / "sop.json"
    path.write_text(json.dumps(raw_sop, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="id 重复"):
        load_rules(path)


def test_rejects_duplicate_point_name(tmp_path, raw_sop) -> None:
    raw_sop[0]["recognitionPoints"][1]["name"] = raw_sop[0]["recognitionPoints"][0]["name"]
    path = tmp_path / "sop.json"
    path.write_text(json.dumps(raw_sop, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="要点名重复"):
        load_rules(path)


def test_summary_mentions_counts() -> None:
    summary = rules_summary(load_rules(SOP))
    assert "启用规则 13 条" in summary
    assert "识别要点 43 个" in summary
