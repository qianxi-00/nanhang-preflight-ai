from __future__ import annotations

import hashlib

import pytest

from tools.sop_coverage.transcripts import (
    TranscriptError,
    discover_transcripts,
    load_transcript,
    parse_transcript_text,
)

TIMED = """# 会议：示例
[00:00:07.88-00:00:08.80 | 00:14:02.88-00:14:03.80] Speaker0: 好，我们开始今天的航前协作会。
[00:00:09.00-00:00:10.00 | 00:14:04.00-00:14:05.00] Speaker1: 好的，我先说一下职业形象。
这行是上一段的续行。
"""

UNTIMED = """0919--3会议原文
会议时长：1500
发言人1: 大家签到并完成酒测。
发言人2: 收到，没有异常。
"""


def test_parse_timed_format() -> None:
    segments = parse_transcript_text(TIMED)
    assert [segment.seq for segment in segments] == [1, 2]
    assert [segment.speaker for segment in segments] == ["Speaker0", "Speaker1"]
    assert segments[0].text == "好，我们开始今天的航前协作会。"
    assert segments[1].text.endswith("这行是上一段的续行。")


def test_parse_untimed_speaker_format() -> None:
    segments = parse_transcript_text(UNTIMED)
    assert [segment.speaker for segment in segments] == ["Speaker1", "Speaker2"]
    assert segments[0].text == "大家签到并完成酒测。"


def test_continuation_before_first_speaker_is_ignored() -> None:
    segments = parse_transcript_text("开场白没有发言人\n发言人1: 正式内容\n")
    assert len(segments) == 1
    assert segments[0].text == "正式内容"


def test_empty_transcript_raises() -> None:
    with pytest.raises(TranscriptError):
        parse_transcript_text("# 只有注释\n\n")


def test_load_transcript_from_utf8_sig(tmp_path) -> None:
    path = tmp_path / "9-19_sample.txt"
    path.write_bytes(b"\xef\xbb\xbf" + TIMED.encode("utf-8"))
    transcript = load_transcript(path)
    assert transcript.meeting_id == "9-19_sample"
    assert transcript.path == path
    assert len(transcript.sha256) == 64
    assert transcript.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert len(transcript.segments) == 2


def test_load_missing_file_raises(tmp_path) -> None:
    with pytest.raises(TranscriptError):
        load_transcript(tmp_path / "nope.txt")


def test_discover_transcripts(tmp_path) -> None:
    (tmp_path / "b.txt").write_text("发言人1: 乙\n", encoding="utf-8")
    (tmp_path / "a.txt").write_text("发言人1: 甲\n", encoding="utf-8")
    (tmp_path / "ignore.md").write_text("x", encoding="utf-8")
    files = discover_transcripts(tmp_path)
    assert [path.name for path in files] == ["a.txt", "b.txt"]

    with pytest.raises(TranscriptError):
        discover_transcripts(tmp_path / "missing")
