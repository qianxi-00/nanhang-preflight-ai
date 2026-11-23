"""报告：9 张表的 xlsx 与 summary.md。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .merge import compute_metrics, point_status
from .models import Point, Rule

RULE_LABEL = {
    "covered": "覆盖",
    "uncovered": "未覆盖",
    "not_applicable": "不适用",
    "judge_failed": "失败",
}
POINT_LABEL = {
    "hit": "命中",
    "miss": "未命中",
    "not_applicable": "不适用",
    "failed": "失败",
}
RULE_FILL = {
    "covered": "C6EFCE",
    "uncovered": "FFC7CE",
    "not_applicable": "D9D9D9",
    "judge_failed": "FFEB9C",
}
POINT_FILL = {
    "hit": "C6EFCE",
    "miss": "FFC7CE",
    "not_applicable": "D9D9D9",
    "failed": "FFEB9C",
}


def rules_from_run(run: dict[str, Any]) -> tuple[Rule, ...]:
    rules: list[Rule] = []
    for item in run.get("rules", []):
        rules.append(
            Rule(
                id=item["id"],
                name=item["name"],
                slot=item.get("slot", ""),
                risk_level=item.get("risk_level", ""),
                coverage_mode=item.get("coverage_mode", "all"),
                recognition_prompt=item.get("recognition_prompt", ""),
                points=tuple(
                    Point(name=point["name"], description=point.get("description", ""))
                    for point in item.get("points", [])
                ),
            )
        )
    return tuple(rules)


def _sheet(
    workbook: Workbook,
    title: str,
    headers: list[str],
    rows: list[list[Any]],
    widths: list[int] | None = None,
) -> Any:
    sheet = workbook.create_sheet(title=title)
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="4472C4")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for row in rows:
        sheet.append(list(row))
    sheet.freeze_panes = "B2"
    sheet.auto_filter.ref = sheet.dimensions
    if widths:
        for index, width in enumerate(widths, start=1):
            sheet.column_dimensions[get_column_letter(index)].width = width
    return sheet


def _fill_column(sheet: Any, column: int, labels: dict[str, str], fills: dict[str, str]) -> None:
    for row in range(2, sheet.max_row + 1):
        cell = sheet.cell(row=row, column=column)
        status = str(cell.value)
        for key, label in labels.items():
            if status == label:
                color = fills.get(key)
                if color:
                    cell.fill = PatternFill("solid", fgColor=color)
                break


def _overview_rows(run: dict[str, Any], metrics: dict[str, Any]) -> list[list[Any]]:
    stage_stats = run.get("stage_stats", {})
    total_calls = sum(int(stats.get("calls", 0)) for stats in stage_stats.values())
    total_prompt = sum(
        int(stats.get("prompt_tokens", 0)) for stats in stage_stats.values()
    )
    total_completion = sum(
        int(stats.get("completion_tokens", 0)) for stats in stage_stats.values()
    )
    total_errors = sum(int(stats.get("errors", 0)) for stats in stage_stats.values())
    return [
        ["运行 ID", run.get("run_id", "")],
        ["开始时间", run.get("started_at", "")],
        ["结束时间", run.get("finished_at", "")],
        ["耗时（秒）", run.get("duration_seconds", "")],
        ["模型", (run.get("model") or {}).get("model", "")],
        ["端点", (run.get("model") or {}).get("base_url", "")],
        ["会议数", metrics["meetings"]],
        ["规则判定总数", metrics["rules_total"]],
        ["要点判定总数", metrics["points_total"]],
        [
            "规则覆盖（全量 13）",
            f"{metrics['rules_covered']}/{metrics['rules_total']} "
            f"({metrics['rule_rate_full']:.1%})",
        ],
        [
            "规则覆盖（适用分母）",
            f"{metrics['rules_covered']}/{metrics['rules_applicable']} "
            f"({metrics['rule_rate_applicable']:.1%})",
        ],
        ["规则未覆盖", metrics["rules_uncovered"]],
        ["规则不适用", metrics["rules_not_applicable"]],
        ["规则判定失败", metrics["rules_failed"]],
        [
            "要点命中（全量 43）",
            f"{metrics['points_hit']}/{metrics['points_total']} "
            f"({metrics['point_rate_full']:.1%})",
        ],
        [
            "要点命中（适用分母）",
            f"{metrics['points_hit']}/{metrics['points_applicable']} "
            f"({metrics['point_rate_applicable']:.1%})",
        ],
        ["要点未命中", metrics["points_miss"]],
        ["要点不适用", metrics["points_not_applicable"]],
        ["要点判定失败", metrics["points_failed"]],
        ["模型调用次数", total_calls],
        ["输入 tokens", total_prompt],
        ["输出 tokens", total_completion],
        ["阶段错误数", total_errors],
    ]


def _rule_matrix(run: dict[str, Any]) -> tuple[list[str], list[list[Any]]]:
    headers = ["会议"] + [
        f"{rule['id']} {rule['name']}" for rule in run.get("rules", [])
    ]
    rows: list[list[Any]] = []
    for meeting in run.get("meetings", []):
        by_rule = {result["rule_id"]: result for result in meeting.get("rules", [])}
        row: list[Any] = [meeting.get("meeting_id", "")]
        for rule in run.get("rules", []):
            result = by_rule.get(rule["id"])
            status = result.get("status", "judge_failed") if result else "judge_failed"
            row.append(RULE_LABEL.get(status, status))
        rows.append(row)
    return headers, rows


def _point_matrix(run: dict[str, Any]) -> tuple[list[str], list[list[Any]]]:
    headers = ["会议"]
    for rule in run.get("rules", []):
        for point in rule.get("points", []):
            headers.append(f"{rule['id']}-{point['name']}")
    rows: list[list[Any]] = []
    for meeting in run.get("meetings", []):
        by_rule = {result["rule_id"]: result for result in meeting.get("rules", [])}
        row: list[Any] = [meeting.get("meeting_id", "")]
        for rule in run.get("rules", []):
            result = by_rule.get(rule["id"], {})
            by_point = {
                point.get("name"): point for point in result.get("points", [])
            }
            for point in rule.get("points", []):
                item = by_point.get(point["name"])
                status = point_status(item) if item else "failed"
                row.append(POINT_LABEL.get(status, status))
        rows.append(row)
    return headers, rows


def _rule_stats(run: dict[str, Any], metrics: dict[str, Any]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for rule in run.get("rules", []):
        stats = metrics["per_rule"][rule["id"]]
        applicable = stats["covered"] + stats["uncovered"]
        rate = (stats["covered"] / applicable) if applicable else 0.0
        top_missing = "；".join(
            f"{name}({count})"
            for name, count in stats["missing_points"].most_common(3)
        )
        rows.append(
            [
                rule["id"],
                rule["name"],
                rule.get("slot", ""),
                rule.get("risk_level", ""),
                rule.get("coverage_mode", ""),
                stats["covered"],
                stats["uncovered"],
                stats["not_applicable"],
                stats["judge_failed"],
                f"{rate:.1%}",
                top_missing,
            ]
        )
    return rows


def _point_stats(run: dict[str, Any], metrics: dict[str, Any]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for rule in run.get("rules", []):
        for point in rule.get("points", []):
            stats = metrics["per_point"][(rule["id"], point["name"])]
            applicable = stats["hit"] + stats["miss"]
            rate = (stats["hit"] / applicable) if applicable else 0.0
            rows.append(
                [
                    rule["id"],
                    rule["name"],
                    point["name"],
                    stats["hit"],
                    stats["miss"],
                    stats["not_applicable"],
                    stats["failed"],
                    f"{rate:.1%}",
                ]
            )
    return rows


def _missing_details(run: dict[str, Any]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for meeting in run.get("meetings", []):
        for result in meeting.get("rules", []):
            for point in result.get("points", []):
                status = point_status(point)
                if status not in {"miss", "failed"}:
                    continue
                evidence = "；".join(
                    f"[{item.get('seq')}] {item.get('quote')}"
                    for item in point.get("evidence", [])
                )
                rows.append(
                    [
                        meeting.get("meeting_id", ""),
                        result.get("rule_id", ""),
                        point.get("name", ""),
                        POINT_LABEL.get(status, status),
                        point.get("stage", ""),
                        point.get("reason", ""),
                        evidence,
                    ]
                )
    return rows


def _evidence_rows(run: dict[str, Any]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for meeting in run.get("meetings", []):
        for result in meeting.get("rules", []):
            for point in result.get("points", []):
                if not point.get("hit"):
                    continue
                for item in point.get("evidence", []):
                    rows.append(
                        [
                            meeting.get("meeting_id", ""),
                            result.get("rule_id", ""),
                            point.get("name", ""),
                            item.get("seq", ""),
                            item.get("quote", ""),
                            point.get("stage", ""),
                            point.get("confidence", 0.0),
                        ]
                    )
    return rows


def _stage_rows(run: dict[str, Any]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for stage in ("stage0", "a", "b", "c", "d"):
        stats = (run.get("stage_stats") or {}).get(stage, {})
        rows.append(
            [
                stage,
                stats.get("calls", 0),
                stats.get("cached", 0),
                stats.get("attempts", 0),
                stats.get("prompt_tokens", 0),
                stats.get("completion_tokens", 0),
                stats.get("errors", 0),
                round(float(stats.get("latency_seconds", 0.0)), 2),
            ]
        )
    return rows


def _failure_rows(run: dict[str, Any]) -> list[list[Any]]:
    return [
        [
            failure.get("meeting_id", ""),
            failure.get("stage", ""),
            failure.get("rule_id", ""),
            failure.get("error", ""),
            failure.get("at", ""),
        ]
        for failure in run.get("failures", [])
    ]


def write_report(run: dict[str, Any], out_dir: Path) -> tuple[Path, Path]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    rules = rules_from_run(run)
    metrics = compute_metrics(run.get("meetings", []), rules)

    workbook = Workbook()
    workbook.remove(workbook.active)

    _sheet(workbook, "总览", ["指标", "值"], _overview_rows(run, metrics), [28, 40])

    rule_headers, rule_rows = _rule_matrix(run)
    sheet = _sheet(
        workbook,
        "规则矩阵",
        rule_headers,
        rule_rows,
        [24] + [18] * (len(rule_headers) - 1),
    )
    for column in range(2, len(rule_headers) + 1):
        _fill_column(sheet, column, RULE_LABEL, RULE_FILL)

    point_headers, point_rows = _point_matrix(run)
    sheet = _sheet(
        workbook,
        "要点矩阵",
        point_headers,
        point_rows,
        [24] + [14] * (len(point_headers) - 1),
    )
    for column in range(2, len(point_headers) + 1):
        _fill_column(sheet, column, POINT_LABEL, POINT_FILL)

    _sheet(
        workbook,
        "规则统计",
        [
            "规则 ID",
            "规则名称",
            "必讲类型",
            "风险等级",
            "覆盖方式",
            "覆盖场次",
            "未覆盖场次",
            "不适用场次",
            "失败场次",
            "覆盖率（适用）",
            "主要缺项",
        ],
        _rule_stats(run, metrics),
        [14, 26, 12, 10, 10, 10, 10, 10, 10, 12, 60],
    )
    _sheet(
        workbook,
        "要点统计",
        [
            "规则 ID",
            "规则名称",
            "识别要点",
            "命中",
            "未命中",
            "不适用",
            "失败",
            "命中率（适用）",
        ],
        _point_stats(run, metrics),
        [14, 24, 24, 8, 8, 8, 8, 14],
    )
    _sheet(
        workbook,
        "缺项明细",
        ["会议", "规则 ID", "识别要点", "状态", "阶段", "理由", "证据"],
        _missing_details(run),
        [24, 14, 22, 10, 10, 60, 60],
    )
    _sheet(
        workbook,
        "证据",
        ["会议", "规则 ID", "识别要点", "seq", "原文引文", "阶段", "置信度"],
        _evidence_rows(run),
        [24, 14, 22, 8, 70, 10, 10],
    )
    _sheet(
        workbook,
        "阶段统计",
        ["阶段", "调用", "缓存命中", "尝试次数", "输入 tokens", "输出 tokens", "错误", "耗时（秒）"],
        _stage_rows(run),
        [12, 8, 10, 10, 12, 12, 8, 12],
    )
    _sheet(
        workbook,
        "异常",
        ["会议", "阶段", "规则 ID", "错误", "时间"],
        _failure_rows(run),
        [24, 10, 14, 80, 24],
    )

    report_path = out_dir / "report.xlsx"
    workbook.save(report_path)

    summary_path = out_dir / "summary.md"
    summary_path.write_text(_summary_markdown(run, metrics), encoding="utf-8")
    return report_path, summary_path


def _summary_markdown(run: dict[str, Any], metrics: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("# 静态 SOP 覆盖率批量评测")
    lines.append("")
    lines.append(f"- 运行：`{run.get('run_id', '')}`")
    lines.append(f"- 模型：`{(run.get('model') or {}).get('model', '')}`")
    lines.append(f"- 会议数：{metrics['meetings']}")
    lines.append(
        f"- 规则覆盖（全量 13）：{metrics['rules_covered']}/{metrics['rules_total']}"
        f" = {metrics['rule_rate_full']:.1%}"
    )
    lines.append(
        f"- 规则覆盖（适用分母）：{metrics['rules_covered']}/{metrics['rules_applicable']}"
        f" = {metrics['rule_rate_applicable']:.1%}"
    )
    lines.append(
        f"- 要点命中（全量 43）：{metrics['points_hit']}/{metrics['points_total']}"
        f" = {metrics['point_rate_full']:.1%}"
    )
    lines.append(
        f"- 要点命中（适用分母）：{metrics['points_hit']}/{metrics['points_applicable']}"
        f" = {metrics['point_rate_applicable']:.1%}"
    )
    lines.append(
        f"- 不适用规则 / 失败规则：{metrics['rules_not_applicable']} / "
        f"{metrics['rules_failed']}"
    )
    lines.append("")
    lines.append("## 规则统计")
    lines.append("")
    lines.append("| 规则 | 覆盖 | 未覆盖 | 不适用 | 失败 | 覆盖率（适用） |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    for rule in run.get("rules", []):
        stats = metrics["per_rule"][rule["id"]]
        applicable = stats["covered"] + stats["uncovered"]
        rate = (stats["covered"] / applicable) if applicable else 0.0
        lines.append(
            f"| {rule['id']} {rule['name']} | {stats['covered']} | "
            f"{stats['uncovered']} | {stats['not_applicable']} | "
            f"{stats['judge_failed']} | {rate:.1%} |"
        )
    lines.append("")
    lines.append("## 主要缺项")
    lines.append("")
    rows = _missing_details(run)
    if not rows:
        lines.append("无。")
    else:
        lines.append("| 会议 | 规则 | 要点 | 理由 |")
        lines.append("|---|---|---|---|")
        for row in rows[:40]:
            reason = str(row[5]).replace("|", "／").replace("\n", " ")
            lines.append(f"| {row[0]} | {row[1]} | {row[2]} | {reason[:120]} |")
        if len(rows) > 40:
            lines.append(f"\n其余 {len(rows) - 40} 条见 report.xlsx 的“缺项明细”。")
    lines.append("")
    lines.append("## 异常")
    lines.append("")
    failures = run.get("failures", [])
    if not failures:
        lines.append("无。")
    else:
        for failure in failures[:20]:
            lines.append(
                f"- {failure.get('meeting_id')} / {failure.get('stage')} / "
                f"{failure.get('rule_id')}: {failure.get('error')}"
            )
        if len(failures) > 20:
            lines.append(f"- 其余 {len(failures) - 20} 条见 report.xlsx 的“异常”。")
    lines.append("")
    return "\n".join(lines)


def _meeting_markdown(
    run: dict[str, Any],
    meeting: dict[str, Any],
    rule_names: dict[str, str],
) -> str:
    meta = meeting.get("meta") or {}
    lines = [
        f"# 静态 SOP 覆盖率 — {meeting.get('meeting_id', '')}",
        "",
        f"- 模型：`{(run.get('model') or {}).get('model', '')}`",
        f"- 转写：`{meeting.get('path', '')}`",
        f"- 分句：{meeting.get('segment_count', 0)} 段；音频时长：{meta.get('音频时长', '?')}",
        f"- ASR 质量：{meeting.get('asr_quality', 'unknown')}；术语疑点：{meeting.get('asr_notes_count', 0)} 条",
        f"- 生成时间：{run.get('finished_at', '')}",
        "",
        "| 规则 | 状态 | 命中/适用要点 |",
        "| --- | --- | --- |",
    ]
    for rule in meeting.get("rules", []):
        points = rule.get("points", [])
        applicable = [point for point in points if not point.get("not_applicable")]
        hits = [point for point in applicable if point.get("hit")]
        lines.append(
            f"| {rule.get('rule_id', '')} {rule_names.get(rule.get('rule_id', ''), '')} "
            f"| {RULE_LABEL.get(rule.get('status', ''), rule.get('status', ''))} "
            f"| {len(hits)}/{len(applicable)} |"
        )
    lines.append("")
    for rule in meeting.get("rules", []):
        rule_id = rule.get("rule_id", "")
        lines.append(f"## {rule_id} {rule_names.get(rule_id, '')} — {RULE_LABEL.get(rule.get('status', ''), rule.get('status', ''))}")
        if not rule.get("applicable", True) and rule.get("not_applicable_reason"):
            lines.append("")
            lines.append(f"不适用依据：{rule['not_applicable_reason']}")
        for point in rule.get("points", []):
            mark = POINT_LABEL.get(point_status(point), point_status(point))
            lines.append(f"- **{mark}** {point.get('name', '')}：{point.get('reason', '')}")
            for evidence in point.get("evidence", []):
                lines.append(f"  - seq={evidence.get('seq')}「{evidence.get('quote', '')}」")
        lines.append("")
    return "\n".join(lines) + "\n"


def write_meeting_artifacts(
    run: dict[str, Any],
    log: Callable[[str], None] = print,
) -> list[Path]:
    """把每场会议的判定结果写回该场转写所在的会议目录。"""
    import json

    rule_names = {
        str(rule.get("id", "")): str(rule.get("name", ""))
        for rule in run.get("rules", [])
    }
    written: list[Path] = []
    for meeting in run.get("meetings", []):
        source = meeting.get("path")
        if not source:
            continue
        target = Path(source).parent
        payload = {
            "meeting_id": meeting.get("meeting_id", ""),
            "model": run.get("model"),
            "generated_at": run.get("finished_at", ""),
            "result": meeting,
        }
        (target / "sop_coverage.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (target / "sop_coverage.md").write_text(
            _meeting_markdown(run, meeting, rule_names),
            encoding="utf-8",
        )
        written.append(target / "sop_coverage.md")
    log(f"已写入 {len(written)} 场会议目录的 sop_coverage.json / .md")
    return written
