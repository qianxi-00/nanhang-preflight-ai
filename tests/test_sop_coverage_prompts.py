from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.sop_coverage import prompts
from tools.sop_coverage.models import Segment
from tools.sop_coverage.rules import load_rules

ROOT = Path(__file__).resolve().parents[1]
SOP = ROOT / "docs" / "静态SOP.json"
HINTS = ROOT / "tools" / "sop_coverage" / "hints.json"
GLOSSARY = ROOT / "tools" / "sop_coverage" / "glossary.json"

SEGMENTS = (
    Segment(1, "Speaker0", "今天大家签到以后统一做酒测，有异常立即报告。"),
    Segment(2, "Speaker1", "好的，收到。"),
)


def test_hints_cover_all_rules() -> None:
    hints = prompts.load_hints(HINTS)
    rules = load_rules(SOP)
    assert set(hints) == {rule.id for rule in rules}
    for rule_id, hint in hints.items():
        assert isinstance(hint, dict), rule_id
        assert "anchors" in hint
        assert isinstance(hint["anchors"], list)


def test_glossary_has_terms() -> None:
    glossary = prompts.load_glossary(GLOSSARY)
    assert len(glossary) >= 30
    assert all(item.get("term") for item in glossary)


def test_build_a_payload() -> None:
    rule = load_rules(SOP)[1]
    hints = prompts.load_hints(HINTS)[rule.id]
    payload = prompts.build_a_payload(rule, SEGMENTS, hints, [{"term": "酒测"}], [])
    assert payload["task"] == "judge_rule"
    assert payload["rule"]["id"] == rule.id
    assert payload["hints"] == hints
    assert payload["segments"][0] == {"seq": 1, "speaker": "Speaker0", "text": SEGMENTS[0].text}
    assert payload["asr_notes"] == []


def test_build_b_payload_carries_previous() -> None:
    rule = load_rules(SOP)[0]
    previous = {"rule_id": rule.id, "applicable": True, "points": []}
    payload = prompts.build_b_payload(rule, SEGMENTS, {"anchors": []}, [], [], previous)
    assert payload["task"] == "review_rule"
    assert payload["previous"] == previous


def test_build_c_and_d_payload() -> None:
    missing = [{"rule_id": "sop-base-02", "rule_name": "签到、酒测及异常处置", "point_name": "异常处置"}]
    c_payload = prompts.build_c_payload(missing, SEGMENTS, [])
    assert c_payload["task"] == "find_missing"
    assert c_payload["missing_points"] == missing

    disputes = [{"rule_id": "sop-base-02", "point_name": "异常处置", "issue": "ab_disagree"}]
    d_payload = prompts.build_d_payload(disputes, SEGMENTS)
    assert d_payload["task"] == "arbitrate"
    assert d_payload["disputes"] == disputes


def test_as_messages_shape() -> None:
    messages = prompts.as_messages("SYS", {"task": "x"})
    assert [message["role"] for message in messages] == ["system", "user"]
    assert json.loads(messages[1]["content"]) == {"task": "x"}


def test_fingerprint_changes_with_inputs() -> None:
    payload = {"task": "judge_rule", "segments": []}
    base = prompts.fingerprint("a", "SYS", payload, "model-1")
    assert base == prompts.fingerprint("a", "SYS", payload, "model-1")
    assert base != prompts.fingerprint("b", "SYS", payload, "model-1")
    assert base != prompts.fingerprint("a", "SYS", payload, "model-2")
    assert base != prompts.fingerprint("a", "SYS", {"task": "review_rule"}, "model-1")


def test_filter_asr_notes() -> None:
    notes = [
        {"seq": 3, "confidence": 0.99},
        {"seq": 1, "confidence": 0.60},
        {"seq": 2, "confidence": 0.90},
    ]
    filtered = prompts.filter_asr_notes(notes, segment_count=2)
    assert [note["seq"] for note in filtered] == [2, 1]
    top = prompts.filter_asr_notes(notes, segment_count=2, limit=1)
    assert [note["seq"] for note in top] == [2]
    assert prompts.filter_asr_notes(None, segment_count=2) == []


@pytest.mark.parametrize("stage", ["stage0", "a", "b", "c", "d"])
def test_system_prompts_are_complete(stage: str) -> None:
    system = getattr(prompts, f"SYSTEM_{stage.upper()}")
    assert len(system) > 200
    assert "JSON" in system
