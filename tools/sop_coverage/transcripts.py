"""航前会转写解析：兼容带时间戳与无时间戳两种段落格式。"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from .models import Segment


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
    segments = parse_transcript_text(text)
    return Transcript(
        meeting_id=path.stem,
        path=path,
        sha256=hashlib.sha256(payload).hexdigest(),
        segments=tuple(segments),
    )


def discover_transcripts(target: Path) -> list[Path]:
    target = Path(target)
    if target.is_file():
        return [target]
    if not target.exists():
        raise TranscriptError(f"转写路径不存在：{target}")
    files = sorted(
        path for path in target.iterdir() if path.is_file() and path.suffix.lower() == ".txt"
    )
    if not files:
        raise TranscriptError(f"目录下没有 .txt 转写：{target}")
    return files
