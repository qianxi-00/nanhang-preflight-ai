from __future__ import annotations

import json
from pathlib import Path

from tools.sop_coverage import merge, prompts
from tools.sop_coverage.config import ModelConfig, RunPaths
from tools.sop_coverage.judge import ChatError, Completion, Judge
from tools.sop_coverage.models import Segment
from tools.sop_coverage.pipeline import Pipeline
from tools.sop_coverage.rules import load_rules
from tools.sop_coverage.transcripts import Transcript

ROOT = Path(__file__).resolve().parents[1]
RULES = load_rules(ROOT / "docs" / "静态SOP.json")
HINTS = prompts.load_hints(ROOT / "tools" / "sop_coverage" / "hints.json")
GLOSSARY = prompts.load_glossary(ROOT / "tools" / "sop_coverage" / "glossary.json")
SEGMENTS = (
    Segment(1, "Speaker0", "各位好，现在开始航前协作会，请确认职业形象和飞行装具。"),
    Segment(2, "Speaker1", "收到，已确认。"),
)
TRANSCRIPT = Transcript(
    meeting_id="m1",
    path=Path("m1.txt"),
    sha256="0" * 64,
    segments=SEGMENTS,
)
QUOTE = SEGMENTS[0].text
USAGE = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}


class FakeChatClient:
    def __init__(self, rules=RULES, fail_rule: str = ""):
        self.rules = {rule.id: rule for rule in rules}
        self.fail_rule = fail_rule
        self.calls: list[str] = []

    def complete(self, messages, json_mode=None, max_tokens=None) -> Completion:
        payload = json.loads(messages[-1]["content"])
        task = payload["task"]
        self.calls.append(task)
        if task == "asr_review":
            data = {"asr_quality": "high", "notes": []}
        elif task in {"judge_rule", "review_rule"}:
            rule = self.rules[payload["rule"]["id"]]
            if rule.id == self.fail_rule:
                raise ChatError("模拟模型失败")
            data = {
                "rule_id": rule.id,
                "applicable": True,
                "not_applicable_reason": "",
                "points": [
                    {
                        "name": point.name,
                        "hit": True,
                        "not_applicable": False,
                        "reason": "测试命中",
                        "confidence": 0.9,
                        "evidence": [{"seq": 1, "quote": QUOTE}],
                    }
                    for point in rule.points
                ],
            }
        elif task == "find_missing":
            data = {"results": []}
        else:  # pragma: no cover - 本测试不应触发
            raise AssertionError(f"unexpected task {task}")
        return Completion(text=json.dumps(data, ensure_ascii=False), usage=USAGE)


def build_pipeline(tmp_path: Path, client: FakeChatClient):
    cfg = ModelConfig(
        base_url="http://localhost:8000",
        model="fake-model",
        concurrency=2,
    )
    paths = RunPaths(root=tmp_path / "run")
    judge = Judge(client, cfg, cache_dir=paths.cache, resume=True)
    pipeline = Pipeline(
        cfg=cfg,
        rules=RULES,
        hints=HINTS,
        glossary=GLOSSARY,
        judge=judge,
        paths=paths,
        resume=True,
        log=lambda message: None,
    )
    return pipeline, paths, judge


def test_full_pipeline_all_covered(tmp_path) -> None:
    client = FakeChatClient()
    pipeline, paths, _ = build_pipeline(tmp_path, client)
    run = pipeline.run([TRANSCRIPT], model_info={"model": "fake-model"})

    meeting = run["meetings"][0]
    assert meeting["meeting_id"] == "m1"
    assert len(meeting["rules"]) == 13
    assert all(result["status"] == "covered" for result in meeting["rules"])
    assert sum(len(result["points"]) for result in meeting["rules"]) == 43

    metrics = merge.compute_metrics(run["meetings"], RULES)
    assert metrics["rules_covered"] == 13
    assert metrics["rule_rate_applicable"] == 1.0
    assert metrics["points_hit"] == 43
    assert metrics["point_rate_applicable"] == 1.0

    assert len(client.calls) == 27
    assert client.calls.count("asr_review") == 1
    assert (paths.run_json).exists()
    assert (paths.merged / "m1.json").exists()


def test_resume_reuses_cache_without_calls(tmp_path) -> None:
    first = FakeChatClient()
    pipeline, paths, _ = build_pipeline(tmp_path, first)
    pipeline.run([TRANSCRIPT], model_info={"model": "fake-model"})
    assert len(first.calls) == 27

    second = FakeChatClient()
    cfg = ModelConfig(base_url="http://localhost:8000", model="fake-model", concurrency=2)
    judge = Judge(second, cfg, cache_dir=paths.cache, resume=True)
    resumed = Pipeline(
        cfg=cfg,
        rules=RULES,
        hints=HINTS,
        glossary=GLOSSARY,
        judge=judge,
        paths=paths,
        resume=True,
        log=lambda message: None,
    )
    run = resumed.run([TRANSCRIPT], model_info={"model": "fake-model"})
    assert second.calls == []
    assert all(result["status"] == "covered" for result in run["meetings"][0]["rules"])


def test_rule_failure_is_isolated(tmp_path) -> None:
    fail_rule = RULES[6].id
    client = FakeChatClient(fail_rule=fail_rule)
    pipeline, _, _ = build_pipeline(tmp_path, client)
    run = pipeline.run([TRANSCRIPT], model_info={"model": "fake-model"})

    results = {result["rule_id"]: result for result in run["meetings"][0]["rules"]}
    assert results[fail_rule]["status"] == "judge_failed"
    assert all(
        point.get("failed") for point in results[fail_rule]["points"]
    )
    others = [result for rule_id, result in results.items() if rule_id != fail_rule]
    assert all(result["status"] == "covered" for result in others)

    assert len(run["failures"]) == 2
    assert {item["stage"] for item in run["failures"]} == {"a", "b"}
    assert {item["rule_id"] for item in run["failures"]} == {fail_rule}

    metrics = merge.compute_metrics(run["meetings"], RULES)
    assert metrics["rules_failed"] == 1
    assert metrics["rules_covered"] == 12
