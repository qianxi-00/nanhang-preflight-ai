from __future__ import annotations

from tools.sop_coverage.cli import main

TIMED = (
    "[00:00:07.88-00:00:08.80 | 00:14:02.88-00:14:03.80] "
    "Speaker0: 各位好，现在开始航前协作会。\n"
)


def test_validate_sop_command(capsys) -> None:
    assert main(["validate-sop"]) == 0
    out = capsys.readouterr().out
    assert "启用规则 13 条" in out
    assert "识别要点 43 个" in out


def test_preview_command(tmp_path, capsys) -> None:
    path = tmp_path / "m1.txt"
    path.write_text(TIMED, encoding="utf-8")
    assert main(["preview", "--transcript", str(path), "--stage", "a"]) == 0
    out = capsys.readouterr().out
    assert "### SYSTEM (stage=a)" in out
    assert '"task": "judge_rule"' in out
    assert "sop-base-01" in out


def test_preview_unknown_rule_is_error(tmp_path, capsys) -> None:
    path = tmp_path / "m1.txt"
    path.write_text(TIMED, encoding="utf-8")
    assert main(["preview", "--transcript", str(path), "--rule", "sop-base-99"]) == 2
    assert "未找到规则" in capsys.readouterr().err


def test_validate_bad_sop_returns_two(tmp_path, capsys) -> None:
    path = tmp_path / "sop.json"
    path.write_text("[]", encoding="utf-8")
    assert main(["validate-sop", "--sop", str(path)]) == 2
    assert "13" in capsys.readouterr().err
