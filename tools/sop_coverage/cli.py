"""命令行入口：校验、预览、批量运行、重出报告、对照手工结论。"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from . import merge, prompts, report
from .config import ModelConfig, RunPaths, load_dotenv, repo_root
from .judge import HttpChatClient, Judge
from .pipeline import Pipeline
from .rules import load_rules, rules_summary
from .transcripts import TranscriptError, discover_transcripts, load_transcript

ROOT = repo_root()
DEFAULT_SOP = ROOT / "docs" / "静态SOP.json"
DEFAULT_HINTS = ROOT / "tools" / "sop_coverage" / "hints.json"
DEFAULT_GLOSSARY = ROOT / "tools" / "sop_coverage" / "glossary.json"
DEFAULT_MANUAL = ROOT / "tools" / "sop_coverage" / "fixtures" / "9-19_manual.json"
AUDIO_DIR = ROOT / "音频"


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _stdout_utf8() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass


def _load_rules(args: argparse.Namespace):
    return load_rules(Path(args.sop))


def _load_context(args: argparse.Namespace):
    rules = _load_rules(args)
    hints = prompts.load_hints(Path(args.hints))
    glossary = prompts.load_glossary(Path(args.glossary))
    missing = [rule.id for rule in rules if rule.id not in hints]
    if missing:
        raise ValueError(f"hints.json 缺少规则：{missing}")
    return rules, hints, glossary


def _empty_rule_result(rule: Any) -> dict[str, Any]:
    return {
        "rule_id": rule.id,
        "applicable": True,
        "not_applicable_reason": "",
        "points": [
            {
                "name": point.name,
                "hit": False,
                "not_applicable": False,
                "reason": "",
                "confidence": 0.0,
                "evidence": [],
            }
            for point in rule.points
        ],
    }


def cmd_validate_sop(args: argparse.Namespace) -> int:
    rules, hints, glossary = _load_context(args)
    print(rules_summary(rules))
    unknown = sorted(set(hints) - {rule.id for rule in rules})
    if unknown:
        raise ValueError(f"hints.json 有未知规则：{unknown}")
    print(f"hints：{len(hints)} 条规则；glossary：{len(glossary)} 个术语")
    return 0


def cmd_preview(args: argparse.Namespace) -> int:
    rules, hints, glossary = _load_context(args)
    transcript = load_transcript(Path(args.transcript))
    rule = next((item for item in rules if item.id == args.rule), None)
    if args.rule and rule is None:
        raise ValueError(f"未找到规则：{args.rule}")
    rule = rule or rules[0]
    stage = args.stage
    if stage == "stage0":
        system = prompts.SYSTEM_STAGE0
        payload = prompts.build_stage0_payload(transcript.segments, glossary)
    elif stage == "a":
        system = prompts.SYSTEM_A
        payload = prompts.build_a_payload(
            rule,
            transcript.segments,
            hints.get(rule.id, {}),
            glossary,
            [],
        )
    elif stage == "b":
        system = prompts.SYSTEM_B
        payload = prompts.build_b_payload(
            rule,
            transcript.segments,
            hints.get(rule.id, {}),
            glossary,
            [],
            _empty_rule_result(rule),
        )
    elif stage == "c":
        system = prompts.SYSTEM_C
        missing = [
            {
                "rule_id": rule.id,
                "rule_name": rule.name,
                "point_name": point.name,
                "a_reason": "",
                "b_reason": "",
            }
            for point in rule.points
        ]
        payload = prompts.build_c_payload(missing, transcript.segments, [])
    else:
        system = prompts.SYSTEM_D
        disputes = [
            {
                "rule_id": rule.id,
                "rule_name": rule.name,
                "point_name": rule.points[0].name,
                "issue": "ab_disagree",
                "a": {
                    "hit": True,
                    "not_applicable": False,
                    "reason": "初审示例",
                    "confidence": 0.7,
                    "evidence": [],
                },
                "b": {
                    "hit": False,
                    "not_applicable": False,
                    "reason": "复核示例",
                    "confidence": 0.7,
                    "evidence": [],
                },
                "c": None,
            }
        ]
        payload = prompts.build_d_payload(disputes, transcript.segments)
    print(f"### SYSTEM (stage={stage})")
    print(system)
    print("\n### USER (JSON)")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    env_path = load_dotenv(ROOT / ".env")
    if env_path:
        print(f"已加载环境变量：{env_path}")
    cfg = ModelConfig.from_env(json_mode=not args.no_json_mode)
    if args.concurrency:
        cfg = replace(cfg, concurrency=max(1, args.concurrency))
    rules, hints, glossary = _load_context(args)

    targets = [Path(item) for item in args.transcripts] if args.transcripts else []
    if not targets:
        if not AUDIO_DIR.exists():
            raise ValueError("未指定 --transcripts，且默认目录不存在：音频")
        targets = [AUDIO_DIR]
    files = discover_transcripts(targets)
    if args.limit:
        files = files[: args.limit]
    transcripts = []
    load_failures: list[dict[str, Any]] = []
    seen_ids: dict[str, Path] = {}
    for path in files:
        try:
            transcript = load_transcript(path)
        except TranscriptError as exc:
            load_failures.append(
                {
                    "meeting_id": path.parent.name or path.name,
                    "stage": "load",
                    "rule_id": "",
                    "error": str(exc),
                    "at": _now(),
                }
            )
            print(f"跳过无法解析的转写：{path}（{exc}）")
            continue
        previous = seen_ids.get(transcript.meeting_id)
        if previous is not None:
            raise ValueError(
                f"会议 ID 重复：{transcript.meeting_id}（{previous} 与 {path}）"
            )
        seen_ids[transcript.meeting_id] = path
        transcripts.append(transcript)
    exclude: set[str] = set()
    for item in args.exclude:
        exclude.update(part.strip() for part in item.split(",") if part.strip())
    if exclude:
        skipped = [item.meeting_id for item in transcripts if item.meeting_id in exclude]
        missing = exclude - set(skipped)
        print(f"按 --exclude 跳过 {len(skipped)} 场：{skipped}")
        if missing:
            print(f"警告：--exclude 中的场次未找到：{sorted(missing)}")
        transcripts = [item for item in transcripts if item.meeting_id not in exclude]
    if not transcripts:
        raise ValueError("没有可用的转写")

    out_dir = Path(args.out) if args.out else (
        ROOT / "runtime" / "sop_coverage" / datetime.now().strftime("%Y%m%d_%H%M%S")
    )
    paths = RunPaths(root=out_dir)
    paths.ensure()
    client = HttpChatClient(cfg)
    try:
        judge = Judge(client, cfg, cache_dir=paths.cache, resume=not args.no_resume)
        pipeline = Pipeline(
            cfg=cfg,
            rules=rules,
            hints=hints,
            glossary=glossary,
            judge=judge,
            paths=paths,
            resume=not args.no_resume,
        )
        run = pipeline.run(transcripts, model_info=cfg.display())
    finally:
        client.close()
    if load_failures:
        run["failures"].extend(load_failures)
        paths.run_json.write_text(
            json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    report_path, summary_path = report.write_report(run, paths.root)
    if not args.no_meeting_artifacts:
        report.write_meeting_artifacts(run)
    metrics = merge.compute_metrics(run["meetings"], rules)
    print(
        f"\n完成：{metrics['meetings']} 场；"
        f"规则覆盖 {metrics['rules_covered']}/{metrics['rules_total']}"
        f"（适用 {metrics['rules_covered']}/{metrics['rules_applicable']}）；"
        f"要点命中 {metrics['points_hit']}/{metrics['points_total']}"
        f"（适用 {metrics['points_hit']}/{metrics['points_applicable']}）"
    )
    print(f"报告：{report_path}")
    print(f"摘要：{summary_path}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    run_dir = Path(args.run)
    run_path = run_dir / "run.json"
    if not run_path.exists():
        raise ValueError(f"run.json 不存在：{run_path}")
    run = json.loads(run_path.read_text(encoding="utf-8"))
    report_path, summary_path = report.write_report(run, run_dir)
    if not args.no_meeting_artifacts:
        report.write_meeting_artifacts(run)
    print(f"报告：{report_path}")
    print(f"摘要：{summary_path}")
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    run_dir = Path(args.run)
    run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    manual = json.loads(Path(args.manual).read_text(encoding="utf-8"))
    meetings = run.get("meetings", [])
    meeting = None
    for item in meetings:
        if not args.meeting or item.get("meeting_id") == args.meeting:
            meeting = item
            break
    if meeting is None:
        raise ValueError(f"运行结果中没有会议：{args.meeting}")
    actual = {result["rule_id"]: result for result in meeting.get("rules", [])}

    status_map = {"hit": "hit", "miss": "miss", "na": "not_applicable"}
    rule_diffs: list[tuple[str, str, str]] = []
    for rule_id, expected in manual.get("rules", {}).items():
        got = actual.get(rule_id, {}).get("status", "missing")
        if got != expected:
            rule_diffs.append((rule_id, expected, got))

    point_diffs: list[tuple[str, str, str, str]] = []
    for rule_id, points in manual.get("points", {}).items():
        actual_points = {
            point["name"]: merge.point_status(point)
            for point in actual.get(rule_id, {}).get("points", [])
        }
        for name, expected in points.items():
            expected_status = status_map.get(expected, expected)
            got = actual_points.get(name, "missing")
            if got != expected_status:
                point_diffs.append((rule_id, name, expected_status, got))

    print(f"对照会议：{meeting.get('meeting_id')}")
    print(f"规则级差异：{len(rule_diffs)}")
    for rule_id, expected, got in rule_diffs:
        print(f"  {rule_id}: 手工={expected} 模型={got}")
    print(f"要点级差异：{len(point_diffs)}")
    for rule_id, name, expected, got in point_diffs:
        print(f"  {rule_id}/{name}: 手工={expected} 模型={got}")
    if len(rule_diffs) > args.max_rule_diffs:
        print(
            f"\n规则级差异超过阈值 {args.max_rule_diffs}，"
            "建议先调整 hints/提示词并重跑，再跑全量。"
        )
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.sop_coverage.cli",
        description="静态 SOP 覆盖率批量评测",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    validate = sub.add_parser("validate-sop", help="校验 SOP 与提示词文件")
    validate.add_argument("--sop", default=str(DEFAULT_SOP))
    validate.add_argument("--hints", default=str(DEFAULT_HINTS))
    validate.add_argument("--glossary", default=str(DEFAULT_GLOSSARY))
    validate.set_defaults(func=cmd_validate_sop)

    preview = sub.add_parser("preview", help="打印某场某规则的完整提示词，不调用模型")
    preview.add_argument("--transcript", required=True)
    preview.add_argument("--rule", default="")
    preview.add_argument("--stage", default="a", choices=["stage0", "a", "b", "c", "d"])
    preview.add_argument("--sop", default=str(DEFAULT_SOP))
    preview.add_argument("--hints", default=str(DEFAULT_HINTS))
    preview.add_argument("--glossary", default=str(DEFAULT_GLOSSARY))
    preview.set_defaults(func=cmd_preview)

    run = sub.add_parser("run", help="批量运行")
    run.add_argument(
        "--transcripts",
        nargs="+",
        default=None,
        help="转写文件或目录，可多个；默认递归扫描仓库下的 音频 目录",
    )
    run.add_argument("--out", default="", help="产物目录，默认 runtime/sop_coverage/<时间戳>")
    run.add_argument("--sop", default=str(DEFAULT_SOP))
    run.add_argument("--hints", default=str(DEFAULT_HINTS))
    run.add_argument("--glossary", default=str(DEFAULT_GLOSSARY))
    run.add_argument("--concurrency", type=int, default=0)
    run.add_argument("--limit", type=int, default=0)
    run.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="ID[,ID]",
        help="跳过指定场次（可重复，逗号分隔）",
    )
    run.add_argument("--no-meeting-artifacts", action="store_true")
    run.add_argument("--no-json-mode", action="store_true")
    run.add_argument("--no-resume", action="store_true")
    run.set_defaults(func=cmd_run)

    rebuild = sub.add_parser("report", help="从 run.json 重新生成报告")
    rebuild.add_argument("--run", required=True)
    rebuild.add_argument("--no-meeting-artifacts", action="store_true")
    rebuild.set_defaults(func=cmd_report)

    compare = sub.add_parser("compare", help="与手工结论对照")
    compare.add_argument("--run", required=True)
    compare.add_argument("--manual", default=str(DEFAULT_MANUAL))
    compare.add_argument("--meeting", default="")
    compare.add_argument("--max-rule-diffs", type=int, default=2)
    compare.set_defaults(func=cmd_compare)
    return parser


def main(argv: list[str] | None = None) -> int:
    _stdout_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (RuntimeError, ValueError, TranscriptError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
