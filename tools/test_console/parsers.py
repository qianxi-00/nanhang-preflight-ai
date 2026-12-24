"""Transcript parsers normalized to SOP 0.8 TranscriptSegment contracts."""

from __future__ import annotations

import json
import re
from typing import Any

def _is_header_line(line: str) -> bool:
    """Linear-time check for banner lines like `=== 分句（共3句）===` (avoids regex backtracking)."""
    stripped = line.strip()
    return len(stripped) >= 4 and stripped.startswith('==') and stripped.endswith('==')


_TIMESTAMP_LINE_RE = re.compile(
    r'^\s*\[\s*'
    r'(?P<start>(?:\d{1,2}:)?\d{1,2}:\d{2}(?:[.,]\d{1,3})?)'
    r'\s*(?:-|–|—|~|to)\s*'
    r'(?P<end>(?:\d{1,2}:)?\d{1,2}:\d{2}(?:[.,]\d{1,3})?)'
    r'\s*\]\s*'
    r'(?P<body>.+?)\s*$'
)
_SPEAKER_PREFIX_RE = re.compile(
    r'^(?P<speaker>(?:Speaker\s*\d+|SPEAKER_\d+|spk_?\d+|S\d+|'
    r'乘务长|副乘务长|安全员|观察员|\d+号位|组员[A-Za-z0-9一二三四五六七八九十]?|'
    r'[A-Za-z][A-Za-z0-9_-]{0,23}))\s*[:：]\s*(?P<text>.+?)\s*$'
)
_GENERIC_TIMESTAMP_SPEAKER_RE = re.compile(
    r'^(?P<speaker>[^:：\r\n]{1,32}?)\s*[:：]\s*(?P<text>.+?)\s*$'
)
_JSON_LIST_KEYS = ('segments', 'sentences', 'utterances', 'items', 'results', 'transcripts', 'data')


def parse_timestamp_to_ms(raw: str) -> int:
    """Convert `HH:MM:SS.xx` or `MM:SS.xx` (with optional ms) to non-negative integer ms."""
    cleaned = raw.strip().replace(',', '.')
    parts = cleaned.split(':')
    if len(parts) == 2:
        hours = 0
        minutes_s, seconds_s = parts
    elif len(parts) == 3:
        hours_s, minutes_s, seconds_s = parts
        hours = int(hours_s)
    else:
        raise ValueError(f'unsupported timestamp: {raw!r}')
    minutes = int(minutes_s)
    if '.' in seconds_s:
        sec_part, frac_part = seconds_s.split('.', 1)
        seconds = int(sec_part)
        frac_ms = int((frac_part + '000')[:3])
    else:
        seconds = int(seconds_s)
        frac_ms = 0
    if hours < 0 or minutes < 0 or seconds < 0:
        raise ValueError(f'negative timestamp: {raw!r}')
    return ((hours * 3600) + (minutes * 60) + seconds) * 1000 + frac_ms


def format_ms_to_timestamp(ms: int) -> str:
    """Format milliseconds as `HH:MM:SS.xx`."""
    total_cs = max(0, int(round(ms / 10)))
    cs = total_cs % 100
    total_sec = total_cs // 100
    sec = total_sec % 60
    total_min = total_sec // 60
    minute = total_min % 60
    hour = total_min // 60
    return f'{hour:02d}:{minute:02d}:{sec:02d}.{cs:02d}'


def format_segments_as_text(segments: list[dict[str, Any]]) -> str:
    """Render normalized segments to standard timestamped transcript text."""
    lines: list[str] = []
    for seg in segments:
        speaker = seg.get('speaker_id')
        text = str(seg.get('text', '')).strip()
        prefix = f'{speaker}: ' if speaker else ''
        start_ms = seg.get('audio_start_ms')
        end_ms = seg.get('audio_end_ms')
        if isinstance(start_ms, int) and isinstance(end_ms, int):
            ts = f'[{format_ms_to_timestamp(start_ms)}-{format_ms_to_timestamp(end_ms)}] '
        else:
            ts = ''
        lines.append(f'{ts}{prefix}{text}')
    return '\n'.join(lines)


def _normalize_speaker(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return f'Speaker{value}'
    text = str(value).strip()
    return text if text else None


def _build_segment(
    seq: int,
    text: str,
    speaker_id: str | None,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> dict[str, Any]:
    segment: dict[str, Any] = {
        'segment_id': f'seg-{seq:04d}',
        'seq': seq,
        'text': text.strip(),
        'speaker_id': speaker_id,
    }
    if (
        isinstance(start_ms, int)
        and isinstance(end_ms, int)
        and not isinstance(start_ms, bool)
        and not isinstance(end_ms, bool)
        and start_ms >= 0
        and end_ms >= start_ms
    ):
        segment['audio_start_ms'] = start_ms
        segment['audio_end_ms'] = end_ms
    return segment


def _extract_json_items(decoded: Any) -> list[dict[str, Any]] | None:
    if isinstance(decoded, list):
        return [item for item in decoded if isinstance(item, dict)]
    if isinstance(decoded, dict):
        for key in _JSON_LIST_KEYS:
            candidate = decoded.get(key)
            if isinstance(candidate, list):
                return [item for item in candidate if isinstance(item, dict)]
            if isinstance(candidate, dict):
                nested = _extract_json_items(candidate)
                if nested is not None:
                    return nested
    return None


def _extract_raw_time(item: dict[str, Any], keys: tuple[str, ...]) -> tuple[str | None, Any]:
    for key in keys:
        if key in item and item[key] is not None:
            return key, item[key]
    return None, None


def _infer_seconds_mode(items: list[dict[str, Any]]) -> bool:
    """Decide whether ambiguous `start`/`end`/`start_time`/`end_time` numeric values are seconds."""
    numeric_values: list[int | float] = []
    has_float = False
    has_ambiguous_key = False
    for item in items:
        for key in ('start', 'end', 'start_time', 'end_time', 'begin_time'):
            val = item.get(key)
            if isinstance(val, bool) or val is None:
                continue
            if isinstance(val, (int, float)):
                has_ambiguous_key = True
                numeric_values.append(val)
                if isinstance(val, float) and not val.is_integer():
                    has_float = True
    if not has_ambiguous_key:
        return False
    if has_float:
        return True
    # Pure integer `start`/`end`: if any value looks like milliseconds (>= 1000 with large spans), use ms.
    diffs = []
    for item in items:
        s = item.get('start') if item.get('start') is not None else item.get('start_time')
        e = item.get('end') if item.get('end') is not None else item.get('end_time')
        if isinstance(s, int) and isinstance(e, int) and not isinstance(s, bool) and not isinstance(e, bool):
            diffs.append(e - s)
    if any(d >= 200 for d in diffs) or any(v >= 10000 for v in numeric_values):
        return False
    # If key is specifically `start`/`end` with small ints (e.g. 0..60), treat as seconds; `start_time` defaults to ms.
    uses_short_keys = any('start' in item or 'end' in item for item in items)
    return uses_short_keys and bool(numeric_values) and max(numeric_values) < 1000


def _convert_time_value(key: str | None, value: Any, *, ambiguous_is_seconds: bool) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        if ':' in stripped:
            try:
                return parse_timestamp_to_ms(stripped)
            except ValueError:
                return None
        try:
            num = float(stripped)
        except ValueError:
            return None
        value = int(num) if num.is_integer() and '.' not in stripped else num
    if not isinstance(value, (int, float)):
        return None
    if value < 0:
        return None
    if key in ('audio_start_ms', 'audio_end_ms', 'start_ms', 'end_ms', 'start_time_ms', 'end_time_ms', 'bg', 'ed', 'begin_ms'):
        return int(round(value))
    if key in ('start_sec', 'end_sec', 'start_seconds', 'end_seconds'):
        return int(round(value * 1000))
    if ambiguous_is_seconds:
        return int(round(value * 1000))
    return int(round(value))


def _resolve_yuyi_speaker(item: dict[str, Any]) -> str | None:
    match_status = item.get('SpeakerMatchStatus')
    speaker_name = item.get('SpeakerName')
    if (
        isinstance(match_status, str)
        and match_status.strip().lower() == 'matched'
        and isinstance(speaker_name, str)
        and speaker_name.strip()
    ):
        return speaker_name.strip()
    speaker_id = item.get('SpeakerId')
    if isinstance(speaker_id, str) and speaker_id.strip().isdigit():
        return f'Speaker{speaker_id.strip()}'
    return _normalize_speaker(speaker_id)


def parse_yuyi_asr_result_detail(
    result_detail: list[dict[str, Any]],
    *,
    start_seq: int = 1,
) -> dict[str, Any]:
    """Parse gz-yuyi-asr `ResultDetail` items into SOP 0.8 transcript segments."""
    if start_seq < 1:
        raise ValueError('start_seq must be >= 1')
    if not isinstance(result_detail, list):
        raise ValueError('result_detail must be a list')

    segments: list[dict[str, Any]] = []
    seq = start_seq
    for item in result_detail:
        if not isinstance(item, dict):
            continue
        raw_text = item.get('FinalSentence')
        if not isinstance(raw_text, str) or not raw_text.strip():
            continue
        speaker_id = _resolve_yuyi_speaker(item)
        start_ms = _convert_time_value('start_ms', item.get('StartMs'), ambiguous_is_seconds=False)
        end_ms = _convert_time_value('end_ms', item.get('EndMs'), ambiguous_is_seconds=False)
        segments.append(_build_segment(seq, raw_text, speaker_id, start_ms, end_ms))
        seq += 1

    return {
        'format': 'yuyi_asr',
        'count': len(segments),
        'segments': segments,
        'transcript_text': format_segments_as_text(segments),
    }


def _extract_yuyi_result_detail(decoded: Any) -> list[dict[str, Any]] | None:
    if isinstance(decoded, list):
        dicts = [item for item in decoded if isinstance(item, dict)]
        if dicts and any('FinalSentence' in item for item in dicts):
            return dicts
        return None
    if not isinstance(decoded, dict):
        return None
    response = decoded.get('Response')
    if isinstance(response, dict):
        data = response.get('Data')
        if isinstance(data, dict) and isinstance(data.get('ResultDetail'), list):
            return [item for item in data['ResultDetail'] if isinstance(item, dict)]
    data = decoded.get('Data')
    if isinstance(data, dict) and isinstance(data.get('ResultDetail'), list):
        return [item for item in data['ResultDetail'] if isinstance(item, dict)]
    if isinstance(decoded.get('ResultDetail'), list):
        return [item for item in decoded['ResultDetail'] if isinstance(item, dict)]
    return None


def _parse_json_transcript(text: str, start_seq: int) -> dict[str, Any] | None:
    stripped = text.strip()
    if not stripped or stripped[0] not in '[{':
        return None
    try:
        decoded = json.loads(stripped)
    except ValueError:
        return None
    yuyi_detail = _extract_yuyi_result_detail(decoded)
    if yuyi_detail is not None:
        return parse_yuyi_asr_result_detail(yuyi_detail, start_seq=start_seq)
    items = _extract_json_items(decoded)
    if items is None:
        return None

    ambiguous_is_seconds = _infer_seconds_mode(items)
    segments: list[dict[str, Any]] = []
    seq = start_seq
    for item in items:
        raw_text = (
            item.get('text')
            or item.get('content')
            or item.get('transcript')
            or item.get('sentence')
            or ''
        )
        if not isinstance(raw_text, str) or not raw_text.strip():
            continue
        speaker_raw = (
            item.get('speaker_id')
            if 'speaker_id' in item
            else item.get('speaker')
            if 'speaker' in item
            else item.get('spk_id')
            if 'spk_id' in item
            else item.get('speaker_name')
        )
        speaker_id = _normalize_speaker(speaker_raw)
        start_key, start_raw = _extract_raw_time(
            item, ('audio_start_ms', 'start_ms', 'start_time_ms', 'bg', 'begin_ms', 'start_sec', 'start_seconds', 'start_time', 'start', 'begin_time')
        )
        end_key, end_raw = _extract_raw_time(
            item, ('audio_end_ms', 'end_ms', 'end_time_ms', 'ed', 'end_sec', 'end_seconds', 'end_time', 'end')
        )
        start_ms = _convert_time_value(start_key, start_raw, ambiguous_is_seconds=ambiguous_is_seconds)
        end_ms = _convert_time_value(end_key, end_raw, ambiguous_is_seconds=ambiguous_is_seconds)
        segments.append(_build_segment(seq, raw_text, speaker_id, start_ms, end_ms))
        seq += 1
    return {'format': 'asr_json', 'count': len(segments), 'segments': segments}


def parse_transcript(text: str, *, start_seq: int = 1) -> dict[str, Any]:
    """Parse transcript text (timestamped .txt, ASR .json, or plain lines) into SOP segments."""
    if start_seq < 1:
        raise ValueError('start_seq must be >= 1')
    if not isinstance(text, str):
        raise ValueError('transcript text must be a string')
    cleaned = text.lstrip('\ufeff')

    json_result = _parse_json_transcript(cleaned, start_seq)
    if json_result is not None:
        return json_result

    lines = cleaned.splitlines()
    timestamped_matches: list[tuple[int, int, str]] = []
    for line in lines:
        if not line.strip() or _is_header_line(line):
            continue
        match = _TIMESTAMP_LINE_RE.match(line)
        if match:
            try:
                start_ms = parse_timestamp_to_ms(match.group('start'))
                end_ms = parse_timestamp_to_ms(match.group('end'))
            except ValueError:
                continue
            timestamped_matches.append((start_ms, end_ms, match.group('body').strip()))

    if timestamped_matches:
        segments: list[dict[str, Any]] = []
        seq = start_seq
        for start_ms, end_ms, body in timestamped_matches:
            speaker_id: str | None = None
            utterance = body
            sp_match = _SPEAKER_PREFIX_RE.match(body) or _GENERIC_TIMESTAMP_SPEAKER_RE.match(body)
            if sp_match:
                candidate_speaker = sp_match.group('speaker').strip()
                candidate_text = sp_match.group('text').strip()
                if candidate_speaker and candidate_text and ' ' not in candidate_speaker.replace('Speaker ', 'Speaker'):
                    speaker_id = candidate_speaker
                    utterance = candidate_text
            if not utterance.strip():
                continue
            segments.append(_build_segment(seq, utterance, speaker_id, start_ms, end_ms))
            seq += 1
        return {'format': 'timestamped_txt', 'count': len(segments), 'segments': segments}

    segments = []
    seq = start_seq
    for line in lines:
        stripped = line.strip()
        if not stripped or _is_header_line(stripped):
            continue
        speaker_id = None
        utterance = stripped
        sp_match = _SPEAKER_PREFIX_RE.match(stripped)
        if sp_match:
            speaker_id = sp_match.group('speaker').strip()
            utterance = sp_match.group('text').strip()
        if not utterance:
            continue
        segments.append(_build_segment(seq, utterance, speaker_id))
        seq += 1
    return {'format': 'plain_lines', 'count': len(segments), 'segments': segments}
