from __future__ import annotations

import hashlib

import pytest

from tools.sop_coverage.transcripts import (
    TranscriptError,
    discover_transcripts,
    load_transcript,
    meeting_id_for,
    parse_meta,
    parse_transcript_text,
)

BATCH = """音频文件：1.MP3
来源文件：音频\\0919-剪辑版（按会议）\\1\\1.MP3
会议日期：0919
音频时长：00:16:20
ASR TaskId：2427
识别状态：succeeded
分句数量：2
转写字数：40
说话人数：2
生成时间：2026-11-23 13:55:58

=== 转写全文 ===
我们开始今天的航前协作会大家先确认职业形象。

=== 分句（音频内时间，即原音频绝对时间）===
[00:00:09.24-00:00:10.10] Speaker0: 长颈鹿。
[00:00:10.20-00:00:11.00] Speaker1: 收到。
"""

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


def test_parse_batch_export_format() -> None:
    meta = parse_meta(BATCH)
    assert meta["会议日期"] == "0919"
    assert meta["分句数量"] == "2"
    assert meta["音频文件"] == "1.MP3"
    segments = parse_transcript_text(BATCH)
    assert [segment.speaker for segment in segments] == ["Speaker0", "Speaker1"]
    assert segments[0].text == "长颈鹿。"


def test_meeting_id_for_batch_directories(tmp_path) -> None:
    meta = {"会议日期": "0919"}
    assert meeting_id_for(tmp_path / "0919" / "1" / "transcript.txt", meta) == "0919-1"
    assert meeting_id_for(tmp_path / "0917" / "transcript.txt", meta) == "0917"
    assert meeting_id_for(tmp_path / "0910-1" / "transcript.txt", meta) == "0910-1"
    assert meeting_id_for(tmp_path / "m1.txt", meta) == "m1"


def test_load_batch_transcript_uses_header_count(tmp_path) -> None:
    path = tmp_path / "0919" / "1" / "transcript.txt"
    path.parent.mkdir(parents=True)
    path.write_text(BATCH, encoding="utf-8")
    transcript = load_transcript(path)
    assert transcript.meeting_id == "0919-1"
    assert transcript.meta["ASR TaskId"] == "2427"
    assert len(transcript.segments) == 2

    path.write_text(BATCH.replace("分句数量：2", "分句数量：3"), encoding="utf-8")
    with pytest.raises(TranscriptError, match="分句数量不一致"):
        load_transcript(path)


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


def test_discover_multiple_roots_recursively(tmp_path) -> None:
    first = tmp_path / "0919" / "1" / "transcript.txt"
    first.parent.mkdir(parents=True)
    first.write_text(BATCH, encoding="utf-8")
    second = tmp_path / "0917" / "transcript.txt"
    second.parent.mkdir(parents=True)
    second.write_text(BATCH, encoding="utf-8")

    files = discover_transcripts([tmp_path / "0919", tmp_path / "0917"])
    assert sorted(path.name for path in files) == ["transcript.txt", "transcript.txt"]
    assert len(files) == 2

    # 同一文件既给父目录又给子目录时只保留一次。
    files = discover_transcripts([tmp_path, tmp_path / "0919"])
    assert len(files) == 2


def test_meeting_id_for_suspicious_directories(tmp_path) -> None:
    meta = {"会议日期": "0919"}
    assert meeting_id_for(tmp_path / "0919" / "21（疑似无）" / "transcript.txt", meta) == "0919-21（疑似无）"
    assert meeting_id_for(tmp_path / "0919" / "2-" / "transcript.txt", meta) == "0919-2-"
