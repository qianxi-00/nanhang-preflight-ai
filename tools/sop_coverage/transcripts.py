"""航前会转写解析：兼容带时间戳、无时间戳和批次导出的三种段落格式。"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from .models import Segment

# 批次导出文件（<会议>/transcript.txt）头部会带这些字段。
_META_KEYS = {
    "音频文件",
    "来源文件",
    "会议日期",
    "音频时长",
    "ASR TaskId",
    "识别状态",
    "分句数量",
    "转写字数",
    "说话人数",
    "生成时间",
}

# 通用文件名不参与会议 ID；此时用父目录名。
_GENERIC_STEMS = {"transcript", "text", "asr", "转写", "全文", "meeting", "会议"}


class TranscriptError(ValueError):
    pass


_SPEAKER_RE = re.compile(
    r"^(?:\[[^\]]*\]\s*)?(Speaker\s*\d+|发言人\s*\d+)\s*[:：]\s*(.*)$",
    re.IGNORECASE,
)
_META_PREFIXES = ("#", "===", "---", "【")


@dataclass(frozen=True)
class Transcript:
    meeting_id: str
    path: Path
    sha256: str
    segments: tuple[Segment, ...]
    meta: dict[str, str] = field(default_factory=dict)


def parse_meta(text: str) -> dict[str, str]:
    """读取批次导出文件开头的“键：值”元数据，遇到第一个 === 分节符停止。"""
    meta: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("==="):
            break
        if "：" in line:
            key, value = line.split("：", 1)
        elif ":" in line:
            key, value = line.split(":", 1)
        else:
            continue
        key, value = key.strip(), value.strip()
        if key in _META_KEYS:
            meta[key] = value
    return meta


def meeting_id_for(path: Path, meta: dict[str, str] | None = None) -> str:
    """由路径和元数据得到稳定、批次内唯一的会议 ID。

    - ``0910-1/transcript.txt`` -> ``0910-1``
    - ``0917/transcript.txt`` -> ``0917``
    - 数字开头目录 ``0919/1/transcript.txt`` -> ``0919-1``（用头部的会议日期补前缀）
    - 数字开头目录 ``0919/21（疑似无）/`` -> ``0919-21（疑似无）``
    - 普通文件 ``m1.txt`` -> ``m1``
    """
    path = Path(path)
    meta = meta or {}
    stem = path.stem.strip()
    parent = path.parent.name.strip()
    base = parent if stem.lower() in _GENERIC_STEMS else stem
    if not base:
        base = parent or "meeting"
    date = meta.get("会议日期", "").strip()
    # 数字开头的目录是场次（1..38、21（疑似无）等），用头部会议日期补前缀；
    # 已经以日期开头的目录（0910-1、0917）保持原样。
    has_date_prefix = bool(re.match(r"^\d{4}(-|$)", base))
    if base[:1].isdigit() and not has_date_prefix and date and not base.startswith(date):
        return f"{date}-{base}"
    return base


def parse_transcript_text(text: str) -> list[Segment]:
    """把转写文本解析成段落；无 speaker 的行并入上一段。"""
    raw: list[list[str]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(_META_PREFIXES):
            continue
        match = _SPEAKER_RE.match(line)
        if match:
            speaker = re.sub(r"\s+", "", match.group(1))
            speaker = speaker.replace("发言人", "Speaker")
            content = match.group(2).strip()
            if content:
                raw.append([speaker, content])
            continue
        if raw:
            raw[-1][1] = f"{raw[-1][1]} {line}".strip()

    segments = [
        Segment(seq=index, speaker=speaker, text=content)
        for index, (speaker, content) in enumerate(raw, start=1)
    ]
    if not segments:
        raise TranscriptError("没有解析到任何发言人段落")
    return segments


def load_transcript(path: Path) -> Transcript:
    path = Path(path)
    try:
        payload = path.read_bytes()
    except FileNotFoundError as exc:
        raise TranscriptError(f"转写文件不存在：{path}") from exc
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise TranscriptError(f"转写不是 UTF-8 文本：{path}") from exc
    meta = parse_meta(text)
    segments = parse_transcript_text(text)
    expected = meta.get("分句数量", "").strip()
    if expected.isdigit() and int(expected) != len(segments):
        raise TranscriptError(
            f"分句数量不一致：标注 {expected}，解析 {len(segments)}（{path}）"
        )
    return Transcript(
        meeting_id=meeting_id_for(path, meta),
        path=path,
        sha256=hashlib.sha256(payload).hexdigest(),
        segments=tuple(segments),
        meta=meta,
    )


def discover_transcripts(targets: Path | str | Iterable[Path | str]) -> list[Path]:
    """接受文件或目录（可多个），目录下递归查找 .txt；同一文件只保留一次。"""
    if isinstance(targets, (str, Path)):
        targets = [targets]
    files: list[Path] = []
    seen: set[Path] = set()
    for target in targets:
        target = Path(target)
        if target.is_file():
            candidates = [target]
        elif target.exists():
            candidates = sorted(path for path in target.rglob("*.txt") if path.is_file())
        else:
            raise TranscriptError(f"转写路径不存在：{target}")
        for path in candidates:
            if path.name.startswith("~$"):
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            files.append(path)
    if not files:
        raise TranscriptError("没有找到任何 .txt 转写")
    return files
