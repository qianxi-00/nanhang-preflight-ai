from __future__ import annotations

import json
from pathlib import Path

from openpyxl import load_workbook

from tools.sop_coverage import merge, report
from tools.sop_coverage.rules import load_rules

ROOT = Path(__file__).resolve().parents[1]
RULES = load_rules(ROOT / "docs" / "静态SOP.json")
SHEETS = {
    "总览",
    "规则矩阵",
    "要点矩阵",
    "规则统计",
    "要点统计",
    "缺项明细",
    "证据",
    "阶段统计",
    "异常",
}


def all_hit(rule):
    return {
        "rule_id": rule.id,
        "applicable": True,
        "not_applicable_reason": "",
        "points": [
            {
                "name": point.name,
                "hit": True,
                "not_applicable": False,
                "reason": "已覆盖",
                "confidence": 0.9,
                "evidence": [{"seq": 1, "quote": "测试引文", "phase": "A"}],
                "failed": False,
            }
            for point in rule.points
        ],
    }


def build_run() -> dict:
    a_map = {rule.id: all_hit(rule) for rule in RULES}
    b_map = {rule.id: all_hit(rule) for rule in RULES}
    meeting = merge.merge_meeting("m1", RULES, a_map, b_map)
    meeting.update(
        {
            "path": "m1.txt",
            "sha256": "0" * 64,
            "segment_count": 5,
            "asr_quality": "high",
            "asr_notes_count": 0,
        }
    )
    stages = {
        stage: {
            "calls": 0,
            "cached": 0,
            "attempts": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "errors": 0,
            "latency_seconds": 0.0,
        }
        for stage in ("stage0", "a", "b", "c", "d")
    }
    return {
        "run_id": "test-run",
        "started_at": "2026-01-01T00:00:00+08:00",
        "finished_at": "2026-01-01T00:10:00+08:00",
        "duration_seconds": 600.0,
        "model": {"base_url": "http://localhost:8000", "model": "fake-model"},
        "rules": [rule.to_prompt_dict() for rule in RULES],
        "meetings": [meeting],
        "stage_stats": stages,
        "failures": [],
    }


def test_write_report_creates_nine_sheets_and_summary(tmp_path) -> None:
    run = build_run()
    xlsx, summary = report.write_report(run, tmp_path / "out")
    assert xlsx.exists() and xlsx.name == "report.xlsx"
    assert summary.exists() and summary.name == "summary.md"

    workbook = load_workbook(xlsx)
    assert set(workbook.sheetnames) == SHEETS
    assert len(workbook.sheetnames) == 9

    text = summary.read_text(encoding="utf-8")
    assert "覆盖率" in text
    assert "test-run" in text
    assert "fake-model" in text


def test_report_handles_failed_rule(tmp_path) -> None:
    run = build_run()
    failed_rule = run["meetings"][0]["rules"][0]
    failed_rule["status"] = "judge_failed"
    for point in failed_rule["points"]:
        point.update({"hit": False, "failed": True, "reason": "模拟失败", "evidence": []})
    run["failures"] = [
        {
            "meeting_id": "m1",
            "stage": "a",
            "rule_id": failed_rule["rule_id"],
            "error": "模拟失败",
            "at": "2026-01-01T00:01:00+08:00",
        }
    ]
    xlsx, summary = report.write_report(run, tmp_path / "out")
    assert xlsx.exists()
    text = summary.read_text(encoding="utf-8")
    assert "失败" in text
    assert "模拟失败" in text


def test_write_meeting_artifacts_beside_transcript(tmp_path) -> None:
    run = build_run()
    meeting_dir = tmp_path / "0919-1"
    meeting_dir.mkdir()
    (meeting_dir / "transcript.txt").write_text("占位", encoding="utf-8")
    run["meetings"][0]["path"] = str(meeting_dir / "transcript.txt")

    written = report.write_meeting_artifacts(run, log=lambda message: None)

    assert len(written) == 1
    md = (meeting_dir / "sop_coverage.md").read_text(encoding="utf-8")
    assert "静态 SOP 覆盖率" in md
    assert "sop-base-01" in md
    assert "命中" in md
    payload = json.loads((meeting_dir / "sop_coverage.json").read_text(encoding="utf-8"))
    assert payload["meeting_id"] == "m1"
    assert payload["result"]["path"] == str(meeting_dir / "transcript.txt")
