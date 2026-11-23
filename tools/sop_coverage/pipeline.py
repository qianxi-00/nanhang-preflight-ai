"""批量评测流水线：Stage 0 / A / B / C / D，并发与断点续跑。"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import merge, prompts
from .config import ModelConfig, RunPaths
from .judge import CallOutcome, Judge
from .models import Rule
from .transcripts import Transcript

STAGES = ("stage0", "a", "b", "c", "d")
RISK_ORDER = {"高": 0, "中": 1, "低": 2}
D_POINT_LIMIT = 5


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _short_error(exc: BaseException, limit: int = 300) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text[:limit]


class Pipeline:
    def __init__(
        self,
        cfg: ModelConfig,
        rules: tuple[Rule, ...],
        hints: dict[str, dict[str, list[str]]],
        glossary: list[dict[str, Any]],
        judge: Judge,
        paths: RunPaths,
        resume: bool = True,
        log: Callable[[str], None] = print,
    ):
        self.cfg = cfg
        self.rules = rules
        self.hints = hints
        self.glossary = glossary
        self.judge = judge
        self.paths = paths
        self.resume = resume
        self.log = log
        self._lock = threading.Lock()
        self.failures: list[dict[str, Any]] = []
        self.stage_stats: dict[str, dict[str, Any]] = {
            stage: {
                "calls": 0,
                "cached": 0,
                "attempts": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "errors": 0,
                "latency_seconds": 0.0,
            }
            for stage in STAGES
        }

    # ------------------------------------------------------------------
    # 并发与记录
    # ------------------------------------------------------------------

    def _map(self, items: list[Any], fn: Callable[[int, Any], Any]) -> list[Any]:
        if not items:
            return []
        results: list[Any] = [None] * len(items)
        with ThreadPoolExecutor(max_workers=self.cfg.concurrency) as pool:
            futures = {
                pool.submit(fn, index, item): index for index, item in enumerate(items)
            }
            done = 0
            for future in as_completed(futures):
                index = futures[future]
                try:
                    results[index] = future.result()
                except BaseException as exc:  # pragma: no cover - 防御性兜底
                    results[index] = exc
                done += 1
                if done % 10 == 0 or done == len(items):
                    self.log(f"    {done}/{len(items)}")
        return results

    def _record_success(self, stage: str, outcome: CallOutcome, latency: float) -> None:
        with self._lock:
            stats = self.stage_stats[stage]
            stats["calls"] += 1
            stats["cached"] += 1 if outcome.cached else 0
            stats["attempts"] += outcome.attempts
            stats["prompt_tokens"] += int(outcome.usage.get("prompt_tokens", 0) or 0)
            stats["completion_tokens"] += int(
                outcome.usage.get("completion_tokens", 0) or 0
            )
            stats["latency_seconds"] += latency

    def _record_error(self, stage: str, latency: float) -> None:
        with self._lock:
            stats = self.stage_stats[stage]
            stats["calls"] += 1
            stats["errors"] += 1
            stats["latency_seconds"] += latency

    def _append_call(self, entry: dict[str, Any]) -> None:
        line = json.dumps(entry, ensure_ascii=False)
        with self._lock:
            with self.paths.calls_jsonl.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")

    def _timed(
        self,
        stage: str,
        fn: Callable[[], CallOutcome],
        meeting_id: str = "",
        rule_id: str = "",
    ) -> CallOutcome | Exception:
        started = time.time()
        try:
            outcome = fn()
        except Exception as exc:
            latency = time.time() - started
            self._record_error(stage, latency)
            error = _short_error(exc)
            with self._lock:
                self.failures.append(
                    {
                        "meeting_id": meeting_id,
                        "stage": stage,
                        "rule_id": rule_id,
                        "error": error,
                        "at": _now(),
                    }
                )
            self._append_call(
                {
                    "ts": _now(),
                    "meeting_id": meeting_id,
                    "stage": stage,
                    "rule_id": rule_id,
                    "ok": False,
                    "error": error,
                    "latency_seconds": round(latency, 2),
                }
            )
            return exc
        latency = time.time() - started
        self._record_success(stage, outcome, latency)
        self._append_call(
            {
                "ts": _now(),
                "meeting_id": meeting_id,
                "stage": stage,
                "rule_id": rule_id,
                "ok": True,
                "attempts": outcome.attempts,
                "cached": outcome.cached,
                "prompt_hash": outcome.prompt_hash,
                "usage": outcome.usage,
                "latency_seconds": round(latency, 2),
            }
        )
        return outcome

    # ------------------------------------------------------------------
    # 结果辅助
    # ------------------------------------------------------------------

    def _failed_rule_result(self, rule: Rule, message: str) -> dict[str, Any]:
        return {
            "rule_id": rule.id,
            "applicable": True,
            "not_applicable_reason": "",
            "points": [
                {
                    "name": point.name,
                    "hit": False,
                    "not_applicable": False,
                    "reason": message,
                    "confidence": 0.0,
                    "evidence": [],
                    "failed": True,
                }
                for point in rule.points
            ],
        }

    def _asr_notes(self, meeting_id: str, segments: tuple[Any, ...]) -> list[dict[str, Any]]:
        stage0 = self.stage0.get(meeting_id, {})
        return prompts.filter_asr_notes(stage0.get("notes", []), len(segments))

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------

    def run(
        self,
        transcripts: list[Transcript],
        model_info: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self.paths.ensure()
        started_at = _now()
        started = time.time()
        self.log(
            f"开始：{len(transcripts)} 场，{len(self.rules)} 条规则，"
            f"并发 {self.cfg.concurrency}"
        )

        # Stage 0：术语校订
        self.log("[stage0] ASR 术语校订")
        outcomes0 = self._map(
            transcripts,
            lambda index, transcript: self._timed(
                "stage0",
                lambda: self.judge.stage0(transcript.segments, self.glossary),
                transcript.meeting_id,
            ),
        )
        self.stage0: dict[str, dict[str, Any]] = {}
        for transcript, outcome in zip(transcripts, outcomes0):
            if isinstance(outcome, Exception):
                value = {"asr_quality": "unknown", "notes": []}
            else:
                value = outcome.value
                value["error"] = ""
            self.stage0[transcript.meeting_id] = value
            _write_json(
                self.paths.stage0 / f"{transcript.meeting_id}.json",
                {
                    "meeting_id": transcript.meeting_id,
                    **value,
                },
            )

        # Stage A：逐规则初审
        tasks = [(transcript, rule) for transcript in transcripts for rule in self.rules]
        self.log(f"[stage a] 逐规则初审 {len(tasks)} 次")
        outcomes_a = self._map(
            tasks,
            lambda index, pair: self._timed(
                "a",
                lambda: self.judge.judge_rule(
                    pair[1],
                    pair[0].segments,
                    self.hints.get(pair[1].id, {}),
                    self.glossary,
                    self._asr_notes(pair[0].meeting_id, pair[0].segments),
                ),
                pair[0].meeting_id,
                pair[1].id,
            ),
        )
        a_maps: dict[str, dict[str, dict[str, Any]]] = {
            transcript.meeting_id: {} for transcript in transcripts
        }
        for (transcript, rule), outcome in zip(tasks, outcomes_a):
            if isinstance(outcome, Exception):
                result = self._failed_rule_result(rule, f"初审失败：{_short_error(outcome)}")
                attempts = 0
            else:
                result = outcome.value
                attempts = outcome.attempts
            a_maps[transcript.meeting_id][rule.id] = result
            _write_json(
                self.paths.a / transcript.meeting_id / f"{rule.id}.json",
                {"rule_id": rule.id, "result": result, "attempts": attempts},
            )

        # Stage B：逐规则复核
        self.log(f"[stage b] 逐规则复核 {len(tasks)} 次")
        outcomes_b = self._map(
            tasks,
            lambda index, pair: self._timed(
                "b",
                lambda: self.judge.review_rule(
                    pair[1],
                    pair[0].segments,
                    self.hints.get(pair[1].id, {}),
                    self.glossary,
                    self._asr_notes(pair[0].meeting_id, pair[0].segments),
                    a_maps[pair[0].meeting_id][pair[1].id],
                ),
                pair[0].meeting_id,
                pair[1].id,
            ),
        )
        b_maps: dict[str, dict[str, dict[str, Any]]] = {
            transcript.meeting_id: {} for transcript in transcripts
        }
        for (transcript, rule), outcome in zip(tasks, outcomes_b):
            if isinstance(outcome, Exception):
                result = self._failed_rule_result(rule, f"复核失败：{_short_error(outcome)}")
                attempts = 0
            else:
                result = outcome.value
                attempts = outcome.attempts
            b_maps[transcript.meeting_id][rule.id] = result
            _write_json(
                self.paths.b / transcript.meeting_id / f"{rule.id}.json",
                {"rule_id": rule.id, "result": result, "attempts": attempts},
            )

        # Stage C：全场缺项二次召回
        self.log("[stage c] 缺项二次召回")
        c_maps: dict[str, dict[str, dict[str, dict[str, Any]]]] = {
            transcript.meeting_id: {} for transcript in transcripts
        }
        c_inputs = [self._missing_for(transcript, a_maps, b_maps) for transcript in transcripts]
        outcomes_c = self._map(
            list(zip(transcripts, c_inputs)),
            lambda index, pair: self._timed(
                "c",
                lambda: self.judge.find_missing(
                    pair[1],
                    pair[0].segments,
                    self._asr_notes(pair[0].meeting_id, pair[0].segments),
                ),
                pair[0].meeting_id,
            )
            if pair[1]
            else None,
        )
        for (transcript, missing), outcome in zip(zip(transcripts, c_inputs), outcomes_c):
            if not missing:
                _write_json(
                    self.paths.c / f"{transcript.meeting_id}.json",
                    {"meeting_id": transcript.meeting_id, "missing": [], "results": []},
                )
                continue
            if isinstance(outcome, Exception) or outcome is None:
                _write_json(
                    self.paths.c / f"{transcript.meeting_id}.json",
                    {
                        "meeting_id": transcript.meeting_id,
                        "missing": missing,
                        "results": [],
                        "error": _short_error(outcome) if isinstance(outcome, Exception) else "",
                    },
                )
                continue
            for item in outcome.value:
                c_maps[transcript.meeting_id].setdefault(item["rule_id"], {})[
                    item["name"]
                ] = item
            _write_json(
                self.paths.c / f"{transcript.meeting_id}.json",
                {
                    "meeting_id": transcript.meeting_id,
                    "missing": missing,
                    "results": outcome.value,
                },
            )

        # Stage D：争议终裁
        self.log("[stage d] 争议终裁")
        d_inputs = [
            self._disputes_for(transcript, a_maps, b_maps, c_maps)
            for transcript in transcripts
        ]
        outcomes_d = self._map(
            list(zip(transcripts, d_inputs)),
            lambda index, pair: self._timed(
                "d",
                lambda: self.judge.arbitrate(pair[1], pair[0].segments),
                pair[0].meeting_id,
            )
            if pair[1]
            else None,
        )
        d_maps: dict[str, dict[str, dict[str, dict[str, Any]]]] = {
            transcript.meeting_id: {} for transcript in transcripts
        }
        for (transcript, disputes), outcome in zip(zip(transcripts, d_inputs), outcomes_d):
            if not disputes:
                _write_json(
                    self.paths.d / f"{transcript.meeting_id}.json",
                    {"meeting_id": transcript.meeting_id, "disputes": [], "results": []},
                )
                continue
            if isinstance(outcome, Exception) or outcome is None:
                _write_json(
                    self.paths.d / f"{transcript.meeting_id}.json",
                    {
                        "meeting_id": transcript.meeting_id,
                        "disputes": disputes,
                        "results": [],
                        "error": _short_error(outcome) if isinstance(outcome, Exception) else "",
                    },
                )
                continue
            for item in outcome.value:
                d_maps[transcript.meeting_id].setdefault(item["rule_id"], {})[
                    item["name"]
                ] = item
            _write_json(
                self.paths.d / f"{transcript.meeting_id}.json",
                {
                    "meeting_id": transcript.meeting_id,
                    "disputes": disputes,
                    "results": outcome.value,
                },
            )

        # 合并与落盘
        merged_meetings: list[dict[str, Any]] = []
        for transcript in transcripts:
            merged = merge.merge_meeting(
                transcript.meeting_id,
                self.rules,
                a_maps[transcript.meeting_id],
                b_maps[transcript.meeting_id],
                c_maps[transcript.meeting_id],
                d_maps[transcript.meeting_id],
            )
            merged.update(
                {
                    "path": str(transcript.path),
                    "sha256": transcript.sha256,
                    "segment_count": len(transcript.segments),
                    "meta": dict(transcript.meta),
                    "asr_quality": self.stage0[transcript.meeting_id].get("asr_quality", "unknown"),
                    "asr_notes_count": len(self.stage0[transcript.meeting_id].get("notes", [])),
                }
            )
            _write_json(self.paths.merged / f"{transcript.meeting_id}.json", merged)
            merged_meetings.append(merged)

        finished_at = _now()
        run = {
            "run_id": self.paths.root.name,
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_seconds": round(time.time() - started, 2),
            "model": model_info or self.cfg.display(),
            "rules": [rule.to_prompt_dict() for rule in self.rules],
            "meetings": merged_meetings,
            "stage_stats": self.stage_stats,
            "failures": self.failures,
        }
        _write_json(self.paths.run_json, run)
        self.log(f"完成：{len(merged_meetings)} 场，用時 {run['duration_seconds']} 秒")
        return run

    # ------------------------------------------------------------------
    # C / D 输入
    # ------------------------------------------------------------------

    def _missing_for(
        self,
        transcript: Transcript,
        a_maps: dict[str, dict[str, dict[str, Any]]],
        b_maps: dict[str, dict[str, dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        missing: list[dict[str, Any]] = []
        for rule in self.rules:
            preliminary = merge.merge_rule(
                rule,
                a_maps[transcript.meeting_id].get(rule.id),
                b_maps[transcript.meeting_id].get(rule.id),
            )
            for point in preliminary["points"]:
                if point["hit"] or point["not_applicable"] or point["failed"]:
                    continue
                missing.append(
                    {
                        "rule_id": rule.id,
                        "rule_name": rule.name,
                        "point_name": point["name"],
                        "a_reason": self._point_reason(
                            a_maps[transcript.meeting_id].get(rule.id), point["name"]
                        ),
                        "b_reason": self._point_reason(
                            b_maps[transcript.meeting_id].get(rule.id), point["name"]
                        ),
                    }
                )
        return missing

    @staticmethod
    def _point_reason(result: dict[str, Any] | None, name: str) -> str:
        if not result:
            return ""
        for point in result.get("points", []):
            if point.get("name") == name:
                return str(point.get("reason", ""))[:200]
        return ""

    def _disputes_for(
        self,
        transcript: Transcript,
        a_maps: dict[str, dict[str, dict[str, Any]]],
        b_maps: dict[str, dict[str, dict[str, Any]]],
        c_maps: dict[str, dict[str, dict[str, dict[str, Any]]]],
    ) -> list[dict[str, Any]]:
        candidates: list[tuple[tuple[int, int, int, int], dict[str, Any]]] = []
        for rule_index, rule in enumerate(self.rules):
            result_a = a_maps[transcript.meeting_id].get(rule.id)
            result_b = b_maps[transcript.meeting_id].get(rule.id)
            for point_index, point in enumerate(rule.points):
                point_a = self._find_point(result_a, point.name)
                point_b = self._find_point(result_b, point.name)
                point_c = c_maps[transcript.meeting_id].get(rule.id, {}).get(point.name)
                issue = ""
                if point_a and point_b and not point_a.get("failed") and not point_b.get("failed"):
                    same = bool(point_a.get("hit")) == bool(point_b.get("hit")) and bool(
                        point_a.get("not_applicable")
                    ) == bool(point_b.get("not_applicable"))
                    if not same:
                        issue = "ab_disagree"
                if not issue and point_c and point_c.get("hit"):
                    a_miss = not point_a or not point_a.get("hit")
                    b_miss = not point_b or not point_b.get("hit")
                    if a_miss and b_miss:
                        issue = "c_candidate"
                if not issue:
                    continue
                key = (
                    RISK_ORDER.get(rule.risk_level, 9),
                    0 if rule.slot == "强制必讲" else 1,
                    rule_index,
                    point_index,
                )
                candidates.append(
                    (
                        key,
                        {
                            "rule_id": rule.id,
                            "rule_name": rule.name,
                            "point_name": point.name,
                            "issue": issue,
                            "a": self._trim(point_a),
                            "b": self._trim(point_b),
                            "c": self._trim(point_c),
                        },
                    )
                )
        candidates.sort(key=lambda item: item[0])
        return [item[1] for item in candidates[:D_POINT_LIMIT]]

    @staticmethod
    def _find_point(result: dict[str, Any] | None, name: str) -> dict[str, Any] | None:
        if not result:
            return None
        for point in result.get("points", []):
            if point.get("name") == name:
                return point
        return None

    @staticmethod
    def _trim(point: dict[str, Any] | None) -> dict[str, Any] | None:
        if not point:
            return None
        return {
            "hit": bool(point.get("hit")),
            "not_applicable": bool(point.get("not_applicable")),
            "reason": str(point.get("reason", ""))[:300],
            "confidence": point.get("confidence", 0.0),
            "evidence": [
                {"seq": item.get("seq"), "quote": item.get("quote")}
                for item in point.get("evidence", [])
            ],
            "found": point.get("found"),
            "seq": point.get("seq"),
            "quote": point.get("quote"),
        }
