from collections import Counter
from io import BytesIO
import json
import re
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

import grpc
from google.protobuf import descriptor_pb2 as pb
from google.protobuf import descriptor_pool, message_factory
import pymupdf

from preflight_ai.platform.qa_provider import TemporaryError


class ParseError(ValueError):
    pass


class ReaderUnavailable(ParseError, TemporaryError):
    """The parser service was unreachable, overloaded or too slow. The same request may succeed later."""


_TEMPORARY_CODES = frozenset({grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED,
                              grpc.StatusCode.RESOURCE_EXHAUSTED, grpc.StatusCode.ABORTED})


def _wire_types():
    # Wire subset of WeKnora v0.9.1 docreader/proto/docreader.proto.
    spec = pb.FileDescriptorProto(name='qa_docreader.proto', package='docreader', syntax='proto3')
    field = pb.FieldDescriptorProto
    for name, fields in {
        'ReadConfig': [('parser_engine', 1, field.TYPE_STRING)],
        'ReadRequest': [('file_content', 1, field.TYPE_BYTES), ('file_name', 2, field.TYPE_STRING),
                        ('file_type', 3, field.TYPE_STRING), ('config', 6, 'ReadConfig')],
        'SourceBlock': [('start', 1, field.TYPE_UINT32), ('end', 2, field.TYPE_UINT32),
                        ('locator_json', 3, field.TYPE_STRING)],
        'ReadResponse': [('markdown_content', 1, field.TYPE_STRING), ('error', 5, field.TYPE_STRING),
                         ('source_blocks', 6, 'SourceBlock')],
    }.items():
        message = spec.message_type.add(name=name)
        for field_name, number, kind in fields:
            descriptor = message.field.add(name=field_name, number=number)
            if isinstance(kind, str):
                descriptor.type = field.TYPE_MESSAGE
                descriptor.type_name = '.docreader.' + kind
            else:
                descriptor.type = kind
            if field_name == 'source_blocks':
                descriptor.label = field.LABEL_REPEATED
    pool = descriptor_pool.DescriptorPool()
    pool.Add(spec)
    return tuple(message_factory.GetMessageClass(pool.FindMessageTypeByName('docreader.' + name))
                 for name in ('ReadRequest', 'ReadResponse'))


ReadRequest, ReadResponse = _wire_types()
_HEADING = re.compile(r'^ {0,3}#{1,6}\s+(\S.*)')
_FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})([^\r\n]*)')
_BOUNDARY = re.compile(r'\n|(?:[。！？!?；;][”’"」』》）)\]]*)|\.(?=\s|$)')
_SENTENCE_SPLIT_RE = re.compile(r'(?:[。！？!?；;][”’"」』》）)\]]*|\.(?=\s|$)|\n)+')
_MD_TABLE_SEP = re.compile(r'^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$')
_DEFAULT_CHUNK_MAX_CHARS = 1000
_DEFAULT_CHUNK_OVERLAP_CHARS = 100
_MAX_CHARS = _DEFAULT_CHUNK_MAX_CHARS
_OVERLAP = _DEFAULT_CHUNK_OVERLAP_CHARS

# ElementTree DOM memory is ~10x XML byte size, so 128 MiB caps peak DOM memory around ~1.3 GB.
_DOCX_XML_MAX_BYTES = 128 * 1024 * 1024
_DOCX_XML_MAX_RATIO = 200
_DOCX_STREAM_CHUNK = 65536

# Local structured parser & semantic chunker parameters.
_SEMANTIC_MIN = 500
_SEMANTIC_TARGET = 780
_SEMANTIC_MAX = _DEFAULT_CHUNK_MAX_CHARS
_SEMANTIC_OVERLAP = _DEFAULT_CHUNK_OVERLAP_CHARS
_MIN_PDF_TEXT_CHARS = 20

_SCANNED_PDF_ERROR = '该 PDF 为扫描件或无可提取纯文本正文，请上传可复制文本版 PDF 或 DOCX 文档。'
_LEGACY_DOC_ERROR = '暂不支持无外部解析服务时的老式 .doc 格式，请转换为 .docx 后重新上传。'

_W_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
_MC_NS = 'http://schemas.openxmlformats.org/markup-compatibility/2006'
_W_TAG = f'{{{_W_NS}}}'
_MC_FALLBACK = f'{{{_MC_NS}}}Fallback'

_BARE_PAGE_NUM = re.compile(
    r'^(?:[-—–·•]\s*)?(?:\d{1,4}|第\s*\d{1,4}\s*页(?:\s*[/／]\s*共?\s*\d{1,4}\s*页)?|\d{1,4}\s*[/／]\s*\d{1,4})(?:\s*[-—–·•])?$'
)
_BARE_NUM_PREFIX = re.compile(r'^(?:\d{1,2}(?:\.\d{1,2}){0,4}|[（(]\d{1,2}[）)])$')
_CHAPTER_HEADING = re.compile(r'^(第\s*[0-9一二三四五六七八九十百千]+\s*[章节篇部])(?:\s+(.+))?$')
_NUMBERED_HEADING = re.compile(r'^(\d{1,2}(?:\.\d{1,2}){0,2})\s+(\S.*)$')
_CLAUSE_PREFIX = re.compile(r'^(\d{1,2}(?:\.\d{1,2}){1,4})(?:\s+|$)')
_CN_ARTICLE_CLAUSE = re.compile(r'^(第[一二三四五六七八九十百千0-9]+条)(?:\s|$|[：:、，,])')
_LIST_START = re.compile(
    r'^(?:[（(]\d{1,2}[）)]|\d{1,2}[、.)）]|[a-zA-Z][.)）]\s*|[•·▪●■◆\-]\s+|n\s+\S|第\s*[0-9一二三四五六七八九十百千]+\s*[章节条])'
)
_WORD_HEADING_STYLE = re.compile(r'^(?:heading\s*|标题\s*)([1-6])$', re.IGNORECASE)
_TERMINAL_PUNCT = set('。！？；：.!?;:')
_CLOSING_WRAP = set('”’"」』》）)]】')
_HEADING_FORBIDDEN_PUNCT = re.compile(r'[。！？；!?]|\.(?:\s|$)')
_CJK_RANGE_RE = re.compile(r'[\u3400-\u9fff\u3000-\u303f\uff00-\uffef]')


def _is_cjk_or_fullwidth(ch: str) -> bool:
    return bool(ch and _CJK_RANGE_RE.match(ch))


def _ends_terminal(text: str) -> bool:
    s = text.rstrip()
    if not s:
        return True
    if s[-1] in _TERMINAL_PUNCT:
        return True
    if len(s) >= 2 and s[-1] in _CLOSING_WRAP and s[-2] in _TERMINAL_PUNCT:
        return True
    return False


def _clean_line(line: str) -> str:
    line = line.replace('\0', '').replace('\u00a0', ' ').replace('\u200b', '')
    return re.sub(r'[ \t\u3000]+', ' ', line).strip()


def _join_wrapped(prev: str, nxt: str) -> str:
    if not prev:
        return nxt
    if not nxt:
        return prev
    last_ch, first_ch = prev[-1], nxt[0]
    if _is_cjk_or_fullwidth(last_ch) or _is_cjk_or_fullwidth(first_ch):
        return prev + nxt
    if last_ch == '-' and first_ch.isalpha():
        return prev[:-1] + nxt
    return prev + ' ' + nxt


def _should_merge_wrapped(prev: str, nxt: str, *, min_prev_len: int = 16) -> bool:
    if not prev or not nxt:
        return False
    if _ends_terminal(prev):
        return False
    if _is_heading_line(prev)[0] or _is_heading_line(nxt)[0]:
        return False
    if _CLAUSE_PREFIX.match(nxt) or _CN_ARTICLE_CLAUSE.match(nxt) or _LIST_START.match(nxt):
        return False
    if len(prev) < min_prev_len:
        # Short line ending with an open delimiter or comma/enumeration comma still continues.
        if prev[-1] not in '（(【《“‘、，,':
            return False
    return _is_cjk_or_fullwidth(prev[-1]) or _is_cjk_or_fullwidth(nxt[0]) or prev[-1] in ',，、(-—/／'


def _repair_inline_wraps(text: str) -> str:
    raw_lines = [_clean_line(line) for line in text.splitlines()]
    lines = [line for line in raw_lines if line]
    if len(lines) <= 1:
        return lines[0] if lines else ''
    merged = [lines[0]]
    for line in lines[1:]:
        if _should_merge_wrapped(merged[-1], line, min_prev_len=14):
            merged[-1] = _join_wrapped(merged[-1], line)
        else:
            merged.append(line)
    return '\n'.join(merged)


def _is_heading_line(line: str, *, style_level: int | None = None) -> tuple[bool, int | None, str | None, str | None]:
    """Return (is_heading, level, section_title, clause_id)."""
    s = line.strip()
    if not s or len(s) > 70:
        return False, None, None, None
    if _HEADING_FORBIDDEN_PUNCT.search(s):
        return False, None, None, None

    if m := _CHAPTER_HEADING.match(s):
        label = re.sub(r'\s+', '', m[1])
        title = f'{label} {m[2].strip()}' if m[2] and m[2].strip() else label
        level = 1 if '章' in label or '篇' in label or '部' in label else 2
        return True, level, title, None

    if m := _NUMBERED_HEADING.match(s):
        num, rest = m[1], m[2].strip()
        # Reject long prose sentences or items containing internal commas/colons that look like clause body.
        if len(rest) <= 45 and not re.search(r'[，,：:]', rest):
            level = num.count('.') + 1
            clause = num if '.' in num else None
            return True, level, f'{num} {rest}', clause

    if style_level is not None and len(s) <= 55:
        clause_m = _CLAUSE_PREFIX.match(s)
        return True, style_level, s, (clause_m[1] if clause_m else None)

    return False, None, None, None


def _detect_clause(line: str) -> str | None:
    s = line.strip()
    if m := _CLAUSE_PREFIX.match(s):
        return m[1]
    if m := _CN_ARTICLE_CLAUSE.match(s):
        return m[1]
    return None


def _pieces(text, *, max_chars=_DEFAULT_CHUNK_MAX_CHARS, overlap=_DEFAULT_CHUNK_OVERLAP_CHARS):
    eff_overlap = max(0, min(overlap, max_chars - 1))
    start = 0
    prev_end = 0
    length = len(text)
    while start < length:
        end = min(length, start + max_chars)
        if end < length:
            boundaries = [m for m in _BOUNDARY.finditer(text, start, end) if m.end() > prev_end]
            if not boundaries and start < prev_end:
                if prev_end + max_chars >= length or _BOUNDARY.search(text, prev_end, prev_end + max_chars):
                    start = prev_end
                    end = min(length, start + max_chars)
                    if end < length:
                        boundaries = [m for m in _BOUNDARY.finditer(text, start, end) if m.end() > prev_end]
            if end < length and boundaries:
                preferred = [m for m in boundaries if m.end() >= start + max_chars // 2]
                end = preferred[-1].end() if preferred else boundaries[-1].end()
        if text[start:end].strip():
            yield start, end
        prev_end = max(prev_end, end)
        if end >= length:
            break
        if eff_overlap == 0 or end - start <= eff_overlap:
            start = end
        else:
            raw_start = max(start + 1, end - eff_overlap)
            snap = [m.end() for m in _BOUNDARY.finditer(text, raw_start, end) if m.end() < end]
            start = snap[0] if snap else raw_start


def _emit_text_pieces(chunks, block, base_line, fmt, section, *, max_chars, overlap):
    prev_low = 0
    line_acc = base_line
    for low, high in _pieces(block, max_chars=max_chars, overlap=overlap):
        line_acc += block[prev_low:low].count('\n')
        prev_low = low
        quote = block[low:high].rstrip('\r\n')
        if not quote.strip():
            continue
        start = line_acc + 1
        locator = {'format': fmt, 'start_line': start, 'end_line': start + quote.count('\n')}
        if section:
            locator['section'] = section
        chunks.append({'quote': quote, 'locator': locator})


def _split_md_section_segments(section_lines: list[str]) -> list[tuple[int, int, bool]]:
    segments: list[tuple[int, int, bool]] = []
    fence = None
    prose_start = 0
    i = 0
    n = len(section_lines)
    while i < n:
        value = section_lines[i]
        marker = _FENCE.match(value)
        if fence is not None:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
            i += 1
            continue
        if marker and (marker[1][0] == '~' or '`' not in marker[2]):
            fence = marker[1]
            i += 1
            continue
        if i + 1 < n and '|' in value and _MD_TABLE_SEP.match(section_lines[i + 1]):
            if prose_start < i:
                segments.append((prose_start, i, False))
            j = i + 2
            while (j < n and section_lines[j].strip() and '|' in section_lines[j]
                   and not _FENCE.match(section_lines[j]) and not _HEADING.match(section_lines[j])):
                j += 1
            segments.append((i, j, True))
            i = j
            prose_start = j
            continue
        i += 1
    if prose_start < n:
        segments.append((prose_start, n, False))
    return segments


def _text_chunks(data, fmt, *, max_chars=_DEFAULT_CHUNK_MAX_CHARS, overlap=_DEFAULT_CHUNK_OVERLAP_CHARS):
    text = data.decode('utf-8-sig')
    if '\0' in text:
        raise ParseError('原件包含无效文本。')
    lines = text.splitlines(keepends=True)
    sections = [(0, None)]
    if fmt == 'md':
        fence = None
        for line, value in enumerate(lines):
            marker = _FENCE.match(value)
            if fence is not None:
                if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                    fence = None
                continue
            if marker and (marker[1][0] == '~' or '`' not in marker[2]):
                fence = marker[1]
                continue
            if match := _HEADING.match(value):
                if line == 0:
                    sections[0] = (line, match[1].strip())
                else:
                    sections.append((line, match[1].strip()))
    chunks = []
    for (line, section), (end_line, _) in zip(sections, sections[1:] + [(len(lines), None)]):
        section_lines = lines[line:end_line]
        block = ''.join(section_lines).rstrip('\r\n')
        if fmt != 'md' or len(block) <= max_chars:
            _emit_text_pieces(chunks, block, line, fmt, section, max_chars=max_chars, overlap=overlap)
            continue

        segments = _split_md_section_segments(section_lines)
        if not any(is_table for _, _, is_table in segments):
            _emit_text_pieces(chunks, block, line, fmt, section, max_chars=max_chars, overlap=overlap)
            continue

        idx = 0
        while idx < len(segments):
            seg_start, seg_end, is_table = segments[idx]
            if not is_table:
                prose_block = ''.join(section_lines[seg_start:seg_end]).rstrip('\r\n')
                prose_stripped = prose_block.strip()
                # Merge a leading section heading into the first table chunk when it fits max_chars.
                if (seg_start == 0 and section is not None and prose_stripped
                        and '\n' not in prose_stripped and _HEADING.match(prose_stripped)
                        and idx + 1 < len(segments) and segments[idx + 1][2]):
                    t_start, t_end, _ = segments[idx + 1]
                    t_block = ''.join(section_lines[t_start:t_end]).rstrip('\r\n')
                    t_spans = _split_markdown_table_spans(t_block, max_chars=max_chars, overlap=overlap)
                    if t_spans and len(prose_stripped) + 1 + len(t_spans[0][0]) <= max_chars:
                        for piece_idx, (piece, off_start, off_end) in enumerate(t_spans):
                            quote = f'{prose_stripped}\n{piece}' if piece_idx == 0 else piece
                            start = (line + seg_start + 1) if piece_idx == 0 else (line + t_start + off_start + 1)
                            end = line + t_start + off_end + 1
                            locator = {'format': fmt, 'start_line': start, 'end_line': max(start, end)}
                            if section:
                                locator['section'] = section
                            chunks.append({'quote': quote, 'locator': locator})
                        idx += 2
                        continue
                _emit_text_pieces(chunks, prose_block, line + seg_start, fmt, section,
                                  max_chars=max_chars, overlap=overlap)
                idx += 1
                continue

            t_block = ''.join(section_lines[seg_start:seg_end]).rstrip('\r\n')
            for piece, off_start, off_end in _split_markdown_table_spans(
                    t_block, max_chars=max_chars, overlap=overlap):
                start = line + seg_start + off_start + 1
                end = line + seg_start + off_end + 1
                locator = {'format': fmt, 'start_line': start, 'end_line': max(start, end)}
                if section:
                    locator['section'] = section
                chunks.append({'quote': piece, 'locator': locator})
            idx += 1
    return chunks


def _hard_split(text: str, max_chars: int, overlap: int) -> list[str]:
    """Last-resort character-boundary split when a single unbroken sentence exceeds max_chars."""
    eff_overlap = max(0, min(overlap, max_chars - 1))
    step = max(1, max_chars - eff_overlap)
    pieces: list[str] = []
    start = 0
    length = len(text)
    while start < length:
        end = min(length, start + max_chars)
        piece = text[start:end].strip()
        if piece:
            pieces.append(piece)
        if end >= length:
            break
        start += step
    return pieces


def _split_sentences(text: str) -> list[str]:
    """Segment text into contiguous sentence-boundary units without dropping characters."""
    units: list[str] = []
    pos = 0
    for match in _SENTENCE_SPLIT_RE.finditer(text):
        end = match.end()
        if end > pos:
            units.append(text[pos:end])
            pos = end
    if pos < len(text):
        units.append(text[pos:])
    return units


def _semantic_split(text: str, *, max_chars: int = _DEFAULT_CHUNK_MAX_CHARS,
                    overlap: int = _DEFAULT_CHUNK_OVERLAP_CHARS,
                    target: int | None = None,
                    hard_max: int | None = None) -> list[str]:
    """Split an overly long block on sentence boundaries with overlap; character-split only as last resort."""
    cap = hard_max if hard_max is not None else max_chars
    text = text.strip()
    if not text:
        return []
    if len(text) <= cap:
        return [text]

    eff_overlap = max(0, min(overlap, cap - 1))
    eff_target = min(cap, max(int(cap * 0.8), eff_overlap + 1)) if target is None else min(cap, max(1, target))
    units = _split_sentences(text)

    parts: list[str] = []
    buf: list[str] = []
    buf_has_new = False
    idx = 0

    while idx < len(units):
        unit = units[idx]
        unit_clean = unit.strip()
        if not unit_clean:
            if buf:
                buf.append(unit)
            idx += 1
            continue

        if len(unit_clean) > cap:
            if buf and buf_has_new:
                piece = ''.join(buf).strip()
                if piece:
                    parts.append(piece)
            buf = []
            buf_has_new = False
            parts.extend(_hard_split(unit_clean, cap, eff_overlap))
            idx += 1
            continue

        candidate = ''.join(buf + [unit]).strip()
        if not buf_has_new and len(candidate) <= cap:
            buf.append(unit)
            buf_has_new = True
            idx += 1
            continue
        if buf_has_new and len(candidate) <= eff_target:
            buf.append(unit)
            idx += 1
            continue

        piece = ''.join(buf).strip()
        if piece:
            parts.append(piece)

        ov: list[str] = []
        ov_len = 0
        if eff_overlap > 0:
            for prev_unit in reversed(buf):
                cand_ov = [prev_unit] + ov
                cand_ov_len = len(''.join(cand_ov).strip())
                if cand_ov_len > eff_overlap:
                    break
                if len(''.join(cand_ov + [unit]).strip()) > cap:
                    break
                ov = cand_ov
                ov_len = cand_ov_len
            if not ov and len(buf) > 1:
                last_unit = buf[-1]
                last_len = len(last_unit.strip())
                if last_len <= min(eff_overlap * 2, cap // 2) and len(''.join([last_unit, unit]).strip()) <= cap:
                    ov = [last_unit]
                    ov_len = last_len
        buf = ov
        buf_has_new = False

    if buf and buf_has_new:
        piece = ''.join(buf).strip()
        if piece:
            parts.append(piece)
    return parts


def _split_markdown_table_spans(table_text: str, *, max_chars: int = _DEFAULT_CHUNK_MAX_CHARS,
                                overlap: int = _DEFAULT_CHUNK_OVERLAP_CHARS,
                                target: int | None = None,
                                hard_max: int | None = None) -> list[tuple[str, int, int]]:
    cap = hard_max if hard_max is not None else max_chars
    numbered = [(idx, line) for idx, line in enumerate(table_text.splitlines()) if line.strip()]
    if not numbered:
        return []
    lines = [line for _, line in numbered]
    first_idx, last_idx = numbered[0][0], numbered[-1][0]
    normalized = '\n'.join(lines)
    if len(normalized) <= cap:
        return [(normalized, first_idx, last_idx)]

    has_header = len(lines) >= 2 and bool(_MD_TABLE_SEP.match(lines[1]))
    header = lines[:2] if has_header else []
    body = numbered[len(header):]
    if not body:
        return [(piece, first_idx, last_idx)
                for piece in _semantic_split(normalized, max_chars=cap, overlap=overlap, target=target)]

    header_text = '\n'.join(header)
    eff_target = min(cap, max(1, int(cap * 0.78))) if target is None else min(cap, max(1, target))
    min_flush_len = min(eff_target // 2, max(1, int(cap * 0.25)))
    if header_text and len(header_text) + 1 >= cap - 20:
        return [(piece, first_idx, last_idx)
                for piece in _semantic_split(normalized, max_chars=cap, overlap=overlap, target=eff_target)]

    chunks: list[tuple[str, int, int]] = []
    buf = list(header)
    buf_indices: list[int] = []
    buf_len = len(header_text)
    includes_header_span = has_header

    def flush_buf():
        nonlocal buf, buf_indices, buf_len, includes_header_span
        if len(buf) > len(header) or (not header and buf):
            start_off = first_idx if includes_header_span else buf_indices[0]
            end_off = buf_indices[-1]
            chunks.append(('\n'.join(buf), start_off, end_off))
            includes_header_span = False
        buf = list(header)
        buf_indices = []
        buf_len = len(header_text)

    for row_idx, row in body:
        if header_text and len(header_text) + 1 + len(row) > cap:
            if len(buf) > len(header):
                flush_buf()
            row_prefix = header_text + '\n'
            row_budget = cap - len(row_prefix)
            row_overlap = min(overlap, max(0, row_budget // 4))
            for sub in _semantic_split(row, max_chars=row_budget, overlap=row_overlap, target=row_budget):
                start_off = first_idx if includes_header_span else row_idx
                chunks.append((row_prefix + sub, start_off, row_idx))
                includes_header_span = False
            continue
        if not header_text and len(row) > cap:
            if buf:
                flush_buf()
            for sub in _semantic_split(row, max_chars=cap, overlap=overlap, target=eff_target):
                chunks.append((sub, row_idx, row_idx))
            continue

        needed = (1 if buf else 0) + len(row)
        if len(buf) > len(header):
            if buf_len + needed > cap or (buf_len + needed > eff_target and buf_len >= min_flush_len):
                flush_buf()
        buf.append(row)
        buf_indices.append(row_idx)
        buf_len = len('\n'.join(buf))
    flush_buf()
    return chunks


def _split_markdown_table(table_text: str, *, max_chars: int = _DEFAULT_CHUNK_MAX_CHARS,
                          overlap: int = _DEFAULT_CHUNK_OVERLAP_CHARS,
                          target: int | None = None,
                          hard_max: int | None = None) -> list[str]:
    return [
        piece for piece, _, _ in _split_markdown_table_spans(
            table_text, max_chars=max_chars, overlap=overlap, target=target, hard_max=hard_max,
        )
    ]


def _format_section(stack: dict[int, str], *, max_level: int | None = None) -> str | None:
    if not stack:
        return None
    ordered = [stack[lvl] for lvl in sorted(stack) if max_level is None or lvl <= max_level]
    if not ordered:
        ordered = [stack[lvl] for lvl in sorted(stack)]
    # Keep up to the 2 most specific levels for concise, informative citations.
    title = ' / '.join(ordered[-2:])
    if len(title) > 120:
        title = ordered[-1][:120]
    return title.strip() or None


def _format_clause_range(clauses: list[str]) -> str | None:
    unique = list(dict.fromkeys(c.strip() for c in clauses if c and c.strip()))
    if not unique:
        return None
    if len(unique) == 1:
        return unique[0]
    return f'{unique[0]}-{unique[-1]}'


def _chunk_blocks(blocks: list[dict], fmt: str, *,
                  max_chars: int = _DEFAULT_CHUNK_MAX_CHARS,
                  overlap: int = _DEFAULT_CHUNK_OVERLAP_CHARS) -> list[dict]:
    """Assemble parsed structural blocks into semantic chunks strictly bounded by max_chars."""
    target = min(max_chars, max(1, int(max_chars * 0.78)))
    min_len = min(target, max(1, int(max_chars * 0.50)))
    subsection_break_len = min(min_len, max(1, int(max_chars * 0.42)))

    chunks: list[dict] = []
    buf_texts: list[str] = []
    buf_len = 0
    buf_page: int | None = None
    buf_section: str | None = None
    buf_major_section: str | None = None
    buf_body_clauses: list[str] = []
    buf_heading_clauses: list[str] = []
    buf_has_body = False

    def append_chunk(quote: str, *, page: int | None, section: str | None, clause: str | None):
        quote = quote.strip()
        if not quote:
            return
        pieces = [quote] if len(quote) <= max_chars else _semantic_split(
            quote, max_chars=max_chars, overlap=overlap, target=target,
        )
        for piece in pieces:
            loc: dict = {'format': fmt}
            if fmt == 'pdf' and page is not None:
                loc['page'] = page
            if section:
                loc['section'] = section
            if clause:
                loc['clause'] = clause
            chunks.append({'quote': piece, 'locator': loc})

    def flush():
        nonlocal buf_texts, buf_len, buf_page, buf_section, buf_major_section, buf_body_clauses, buf_heading_clauses, buf_has_body
        if not buf_texts:
            return
        quote = '\n'.join(buf_texts).strip()
        if quote:
            clause_str = _format_clause_range(buf_body_clauses or buf_heading_clauses)
            append_chunk(quote, page=buf_page, section=buf_section, clause=clause_str)
        buf_texts = []
        buf_len = 0
        buf_page = None
        buf_section = None
        buf_major_section = None
        buf_body_clauses = []
        buf_heading_clauses = []
        buf_has_body = False

    def emit_oversized(text: str, *, page: int | None, section: str | None, clause: str | None, is_table: bool):
        pieces = (
            _split_markdown_table(text, max_chars=max_chars, overlap=overlap, target=target)
            if is_table
            else _semantic_split(text, max_chars=max_chars, overlap=overlap, target=target)
        )
        for piece in pieces:
            append_chunk(piece, page=page, section=section, clause=clause)

    for block in blocks:
        text = block['text'].strip()
        if not text:
            continue
        page = block.get('page')
        section = block.get('section')
        major_section = block.get('major_section') or section
        clause = block.get('clause')
        is_heading = bool(block.get('is_heading'))
        is_clause_start = bool(block.get('is_clause_start'))
        is_table = bool(block.get('is_table'))

        # Never merge across physical PDF pages.
        if buf_texts and fmt == 'pdf' and page != buf_page:
            flush()

        # Always break on major section (Level 1/2) changes once the buffer has body content.
        if buf_texts and major_section != buf_major_section and buf_has_body:
            flush()

        # Break on subsection (Level 3+) change only once the current chunk is already substantial.
        if buf_texts and section != buf_section and buf_has_body and buf_len >= subsection_break_len:
            flush()

        # Start a fresh chunk at a new heading once buffer already carries substantial body text.
        if buf_texts and is_heading and buf_has_body and buf_len >= subsection_break_len:
            flush()

        projected = buf_len + (1 if buf_texts else 0) + len(text)

        # If this single block (or heading + block) exceeds the hard cap, handle it cleanly without ever exceeding max_chars.
        if len(text) > max_chars or (buf_texts and not buf_has_body and projected > max_chars):
            if buf_texts and buf_has_body:
                flush()
            elif buf_texts and not buf_has_body:
                heading_prefix = '\n'.join(buf_texts)
                heading_clause = _format_clause_range(buf_heading_clauses)
                if not is_table:
                    buf_texts, buf_len, buf_page, buf_section, buf_major_section = [], 0, None, None, None
                    buf_body_clauses, buf_heading_clauses, buf_has_body = [], [], False
                    emit_oversized(heading_prefix + '\n' + text, page=page, section=section,
                                   clause=clause or heading_clause, is_table=False)
                    continue
                pieces = _split_markdown_table(text, max_chars=max_chars, overlap=overlap, target=target)
                if pieces and len(heading_prefix) + 1 + len(pieces[0]) <= max_chars:
                    buf_texts, buf_len, buf_page, buf_section, buf_major_section = [], 0, None, None, None
                    buf_body_clauses, buf_heading_clauses, buf_has_body = [], [], False
                    append_chunk(heading_prefix + '\n' + pieces[0], page=page, section=section,
                                 clause=clause or heading_clause)
                    for piece in pieces[1:]:
                        append_chunk(piece, page=page, section=section, clause=clause or heading_clause)
                    continue
                flush()
                for piece in pieces:
                    append_chunk(piece, page=page, section=section, clause=clause)
                continue
            emit_oversized(text, page=page, section=section, clause=clause, is_table=is_table)
            continue

        if buf_texts:
            if projected > max_chars:
                flush()
            elif buf_has_body:
                if buf_len >= min_len and (is_clause_start or is_table or projected > target):
                    flush()
                elif projected > target and not is_heading:
                    flush()

        if not buf_texts:
            buf_page = page
            buf_section = section
            buf_major_section = major_section
        elif not buf_has_body:
            if section:
                buf_section = section
            if major_section:
                buf_major_section = major_section
        elif section != buf_section and major_section:
            # Merged adjacent short Level-3 subsections under the same Level-2 parent: use shared parent section.
            buf_section = major_section
        buf_texts.append(text)
        buf_len = buf_len + (1 if len(buf_texts) > 1 else 0) + len(text)
        if clause:
            if is_heading:
                buf_heading_clauses.append(clause)
            else:
                buf_body_clauses.append(clause)
        if not is_heading:
            buf_has_body = True

    flush()
    return chunks


def _parse_pdf_local(data: bytes, *, max_chars: int = _DEFAULT_CHUNK_MAX_CHARS,
                     overlap: int = _DEFAULT_CHUNK_OVERLAP_CHARS) -> list[dict]:
    try:
        doc = pymupdf.open(stream=data, filetype='pdf')
    except Exception:
        raise ParseError('PDF 文件损坏或无法读取。') from None

    raw_pages: list[tuple[int, float, list[tuple[float, float, float, float, str]]]] = []
    total_non_ws = 0
    try:
        for idx, page in enumerate(doc):
            height = float(page.rect.height) if page.rect and page.rect.height else 1.0
            page_blocks = []
            for blk in page.get_text('blocks', sort=False):
                if len(blk) >= 7 and blk[6] != 0:
                    continue
                x0, y0, x1, y1, text = float(blk[0]), float(blk[1]), float(blk[2]), float(blk[3]), str(blk[4])
                cleaned = text.replace('\0', '')
                non_ws = sum(1 for ch in cleaned if not ch.isspace())
                if non_ws == 0:
                    continue
                total_non_ws += non_ws
                page_blocks.append((x0, y0, x1, y1, cleaned))
            raw_pages.append((idx + 1, height, page_blocks))
    finally:
        doc.close()

    if total_non_ws < _MIN_PDF_TEXT_CHARS:
        raise ParseError(_SCANNED_PDF_ERROR)

    num_pages = len(raw_pages)
    # Detect repeated running headers/footers across >= 3 pages in top/bottom margins.
    margin_line_pages: Counter[str] = Counter()
    if num_pages >= 3:
        for _, height, page_blocks in raw_pages:
            seen_on_page: set[str] = set()
            for _, y0, _, y1, text in page_blocks:
                in_margin = (y1 <= height * 0.12) or (y0 >= height * 0.88)
                if not in_margin:
                    continue
                for raw_line in text.splitlines():
                    line = _clean_line(raw_line)
                    if line and len(line) <= 60:
                        seen_on_page.add(line)
            for line in seen_on_page:
                margin_line_pages[line] += 1
    repeated_margin_lines = {
        line for line, count in margin_line_pages.items()
        if count >= max(3, int(num_pages * 0.5))
    }

    section_stack: dict[int, str] = {}
    current_clause: str | None = None
    structural_blocks: list[dict] = []
    remaining_non_ws = 0

    for page_num, height, page_blocks in raw_pages:
        # Filter margin headers/footers and bare page numbers, then normalize each block.
        cleaned_items: list[tuple[float, float, str]] = []
        for x0, y0, _, y1, text in page_blocks:
            in_top_margin = y1 <= height * 0.09
            in_bottom_margin = y0 >= height * 0.90
            in_margin = (y1 <= height * 0.12) or (y0 >= height * 0.88)
            lines = [_clean_line(ln) for ln in text.splitlines()]
            kept: list[str] = []
            for ln in lines:
                if not ln:
                    continue
                if in_margin and ln in repeated_margin_lines:
                    continue
                if (in_top_margin or in_bottom_margin) and _BARE_PAGE_NUM.match(ln):
                    continue
                kept.append(ln)
            if not kept:
                continue
            # Merge standalone clause/section number on line 1 with its title on line 2 (e.g. "3.2\n舱门风险").
            if len(kept) == 2 and _BARE_NUM_PREFIX.match(kept[0]) and len(kept[1]) <= 45:
                sep = '' if kept[0].startswith(('（', '(')) else ' '
                block_text = f'{kept[0]}{sep}{kept[1]}'
            else:
                block_text = _repair_inline_wraps('\n'.join(kept))
            if block_text:
                cleaned_items.append((x0, y0, block_text))

        # Drop isolated bare page numbers at the very start/end of a multi-page PDF page.
        if num_pages >= 2:
            while cleaned_items and _BARE_PAGE_NUM.match(cleaned_items[0][2]):
                cleaned_items.pop(0)
            while cleaned_items and _BARE_PAGE_NUM.match(cleaned_items[-1][2]):
                cleaned_items.pop()

        # Merge consecutive PDF blocks that represent wrapped lines of the same paragraph or table cell.
        merged_items: list[tuple[float, str]] = []
        for x0, _, text in cleaned_items:
            if merged_items:
                prev_x0, prev_text = merged_items[-1]
                # Only merge single-line wrapped prose sharing the same column margin (never glue table rows).
                if ('\n' not in prev_text and '\n' not in text and abs(x0 - prev_x0) <= 25.0
                        and _should_merge_wrapped(prev_text, text, min_prev_len=14)):
                    merged_items[-1] = (prev_x0, _join_wrapped(prev_text, text))
                    continue
            merged_items.append((x0, text))

        for _, text in merged_items:
            remaining_non_ws += sum(1 for ch in text if not ch.isspace())
            first_line = text.splitlines()[0]
            is_heading, level, sec_title, h_clause = _is_heading_line(first_line)
            if is_heading and level is not None and sec_title:
                for lvl in list(section_stack):
                    if lvl >= level:
                        del section_stack[lvl]
                section_stack[level] = sec_title
                current_clause = h_clause
                structural_blocks.append({
                    'text': text,
                    'page': page_num,
                    'section': _format_section(section_stack),
                    'major_section': _format_section(section_stack, max_level=2),
                    'clause': current_clause,
                    'is_heading': True,
                    'is_clause_start': bool(h_clause),
                    'is_table': False,
                })
                continue

            detected_clause = _detect_clause(first_line)
            is_clause_start = False
            if detected_clause:
                current_clause = detected_clause
                is_clause_start = True

            structural_blocks.append({
                'text': text,
                'page': page_num,
                'section': _format_section(section_stack),
                'major_section': _format_section(section_stack, max_level=2),
                'clause': current_clause,
                'is_heading': False,
                'is_clause_start': is_clause_start,
                'is_table': False,
            })

    if remaining_non_ws < _MIN_PDF_TEXT_CHARS or not structural_blocks:
        raise ParseError(_SCANNED_PDF_ERROR)

    chunks = _chunk_blocks(structural_blocks, 'pdf', max_chars=max_chars, overlap=overlap)
    if not chunks:
        raise ParseError(_SCANNED_PDF_ERROR)
    return chunks


def _extract_docx_paragraph(p_el: ET.Element) -> tuple[str, int | None]:
    """Extract cleaned text and optional heading level from a <w:p> element, skipping deletions & Fallbacks."""
    style_level: int | None = None
    ppr = p_el.find(f'{_W_TAG}pPr')
    if ppr is not None:
        pstyle = ppr.find(f'{_W_TAG}pStyle')
        if pstyle is not None:
            val = pstyle.attrib.get(f'{_W_TAG}val', '')
            if m := _WORD_HEADING_STYLE.match(val.strip()):
                style_level = int(m[1])
        if style_level is None:
            outline = ppr.find(f'{_W_TAG}outlineLvl')
            if outline is not None:
                raw_lvl = outline.attrib.get(f'{_W_TAG}val', '')
                if raw_lvl.isdigit() and 0 <= int(raw_lvl) <= 5:
                    style_level = int(raw_lvl) + 1

    parts: list[str] = []

    def walk(node: ET.Element):
        tag = node.tag
        if tag in (_MC_FALLBACK, f'{_W_TAG}del', f'{_W_TAG}drawing', f'{_W_TAG}pict', f'{_W_TAG}object', f'{_W_TAG}instrText'):
            return
        if tag == f'{_W_TAG}t':
            if node.text:
                parts.append(node.text)
            return
        if tag in (f'{_W_TAG}br', f'{_W_TAG}cr'):
            parts.append('\n')
            return
        if tag == f'{_W_TAG}tab':
            parts.append('\t')
            return
        for child in node:
            walk(child)

    walk(p_el)
    text = _repair_inline_wraps(''.join(parts))
    return text, style_level


def _escape_md_cell(text: str) -> str:
    return text.replace('|', '\\|').replace('\n', ' ').strip()


def _extract_docx_nested_table_lines(tbl_el: ET.Element) -> list[str]:
    lines: list[str] = []
    for tr in tbl_el.findall(f'{_W_TAG}tr'):
        nested_cells: list[str] = []
        for tc in tr.findall(f'{_W_TAG}tc'):
            cell_text = _extract_docx_cell_text(tc)
            if cell_text:
                nested_cells.append(cell_text.replace('\n', ' '))
        if nested_cells:
            lines.append(' | '.join(nested_cells))
    return lines


def _extract_docx_cell_text(tc_el: ET.Element) -> str:
    parts: list[str] = []
    for child in _iter_docx_body_children(tc_el):
        if child.tag == f'{_W_TAG}p':
            pt, _ = _extract_docx_paragraph(child)
            if pt:
                parts.append(pt)
        elif child.tag == f'{_W_TAG}tbl':
            parts.extend(_extract_docx_nested_table_lines(child))
    return '\n'.join(parts).strip()


def _extract_docx_table_items(tbl_el: ET.Element) -> list[tuple[str, bool]]:
    """Extract a <w:tbl> into clean prose (for 1-col layout boxes) and Markdown pipe tables (for >=2-col grids)."""
    rows: list[list[str]] = []
    for tr in tbl_el.findall(f'{_W_TAG}tr'):
        cells: list[str] = []
        for tc in tr.findall(f'{_W_TAG}tc'):
            cells.append(_extract_docx_cell_text(tc))
        if any(c for c in cells):
            rows.append(cells)

    if not rows:
        return []

    items: list[tuple[str, bool]] = []
    grid_rows: list[list[str]] = []

    def flush_grid():
        nonlocal grid_rows
        if not grid_rows:
            return
        cols = max(len(r) for r in grid_rows)
        if cols <= 1:
            for r in grid_rows:
                if r and r[0]:
                    items.append((r[0], False))
        else:
            normalized = [[_escape_md_cell(r[i]) if i < len(r) else '' for i in range(cols)] for r in grid_rows]
            md_lines = [
                '| ' + ' | '.join(normalized[0]) + ' |',
                '| ' + ' | '.join(['---'] * cols) + ' |',
            ]
            for r in normalized[1:]:
                md_lines.append('| ' + ' | '.join(r) + ' |')
            items.append(('\n'.join(md_lines), True))
        grid_rows = []

    for row in rows:
        # Single-cell full-width banner/prose rows inside layout tables should stay clean prose.
        if len(row) == 1:
            flush_grid()
            if row[0]:
                items.append((row[0], False))
        else:
            grid_rows.append(row)
    flush_grid()
    return items


def _iter_docx_body_children(container: ET.Element):
    for child in container:
        if child.tag in (f'{_W_TAG}p', f'{_W_TAG}tbl'):
            yield child
        elif child.tag == f'{_W_TAG}sdt':
            content = child.find(f'{_W_TAG}sdtContent')
            if content is not None:
                yield from _iter_docx_body_children(content)


def _parse_docx_local(data: bytes, *, max_chars: int = _DEFAULT_CHUNK_MAX_CHARS,
                      overlap: int = _DEFAULT_CHUNK_OVERLAP_CHARS) -> list[dict]:
    try:
        with ZipFile(BytesIO(data)) as zf:
            info = zf.getinfo('word/document.xml')
            if info.file_size > _DOCX_XML_MAX_BYTES or (
                    info.compress_size > 0 and info.file_size / info.compress_size > _DOCX_XML_MAX_RATIO):
                raise ParseError('DOCX 正文过大或压缩异常，请拆分后上传。')
            chunks_buf = bytearray()
            with zf.open(info) as stream:
                while True:
                    chunk = stream.read(_DOCX_STREAM_CHUNK)
                    if not chunk:
                        break
                    if len(chunks_buf) + len(chunk) > _DOCX_XML_MAX_BYTES:
                        raise ParseError('DOCX 正文过大或压缩异常，请拆分后上传。')
                    chunks_buf.extend(chunk)
            xml_bytes = bytes(chunks_buf)
    except ParseError:
        raise
    except (BadZipFile, KeyError, OSError):
        raise ParseError('DOCX 文件损坏或缺少正文内容。') from None

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        raise ParseError('DOCX 正文 XML 格式异常，无法解析。') from None

    body = root.find(f'{_W_TAG}body')
    if body is None:
        raise ParseError('未能从 DOCX 文件读取可用正文。')

    # Pass 1: Extract ordered raw elements (paragraphs + tables), repairing PDF-to-Word split paragraphs.
    raw_elements: list[dict] = []
    for child in _iter_docx_body_children(body):
        if child.tag == f'{_W_TAG}p':
            text, style_level = _extract_docx_paragraph(child)
            if not text:
                continue
            # Merge split paragraphs from PDF-to-Word conversion (e.g. "...涉及公" + "司及国家机密...").
            if (raw_elements and not raw_elements[-1]['is_table'] and style_level is None
                    and _should_merge_wrapped(raw_elements[-1]['text'], text, min_prev_len=18)):
                raw_elements[-1]['text'] = _join_wrapped(raw_elements[-1]['text'], text)
                continue
            raw_elements.append({'text': text, 'style_level': style_level, 'is_table': False})
        elif child.tag == f'{_W_TAG}tbl':
            for tbl_text, is_table in _extract_docx_table_items(child):
                if tbl_text:
                    raw_elements.append({'text': tbl_text, 'style_level': None, 'is_table': is_table})

    if not raw_elements:
        raise ParseError('未能从 DOCX 文件读取可用正文。')

    # Pass 2: Track heading hierarchy & clause numbers.
    section_stack: dict[int, str] = {}
    current_clause: str | None = None
    structural_blocks: list[dict] = []

    for elem in raw_elements:
        text = elem['text']
        is_table = elem['is_table']
        if is_table:
            structural_blocks.append({
                'text': text,
                'page': None,
                'section': _format_section(section_stack),
                'major_section': _format_section(section_stack, max_level=2),
                'clause': current_clause,
                'is_heading': False,
                'is_clause_start': False,
                'is_table': True,
            })
            continue

        first_line = text.splitlines()[0]
        is_heading, level, sec_title, h_clause = _is_heading_line(first_line, style_level=elem['style_level'])
        if is_heading and level is not None and sec_title:
            for lvl in list(section_stack):
                if lvl >= level:
                    del section_stack[lvl]
            section_stack[level] = sec_title
            current_clause = h_clause
            structural_blocks.append({
                'text': text,
                'page': None,
                'section': _format_section(section_stack),
                'major_section': _format_section(section_stack, max_level=2),
                'clause': current_clause,
                'is_heading': True,
                'is_clause_start': bool(h_clause),
                'is_table': False,
            })
            continue

        detected_clause = _detect_clause(first_line)
        is_clause_start = False
        if detected_clause:
            current_clause = detected_clause
            is_clause_start = True

        structural_blocks.append({
            'text': text,
            'page': None,
            'section': _format_section(section_stack),
            'major_section': _format_section(section_stack, max_level=2),
            'clause': current_clause,
            'is_heading': False,
            'is_clause_start': is_clause_start,
            'is_table': False,
        })

    chunks = _chunk_blocks(structural_blocks, 'docx', max_chars=max_chars, overlap=overlap)
    if not chunks:
        raise ParseError('未能从 DOCX 文件读取可用正文。')
    return chunks


class DocReader:
    def __init__(self, address='', *, engine='', timeout=45,
                 chunk_max_chars: int = _DEFAULT_CHUNK_MAX_CHARS,
                 chunk_overlap_chars: int = _DEFAULT_CHUNK_OVERLAP_CHARS):
        if type(chunk_max_chars) is not int or chunk_max_chars <= 0:
            raise ValueError('chunk_max_chars must be a positive integer')
        if type(chunk_overlap_chars) is not int or chunk_overlap_chars < 0 or chunk_overlap_chars >= chunk_max_chars:
            raise ValueError('chunk_overlap_chars must be a non-negative integer smaller than chunk_max_chars')
        self.engine = engine
        self.timeout = timeout
        self.chunk_max_chars = chunk_max_chars
        self.chunk_overlap_chars = chunk_overlap_chars
        # The service address is deployment-owned and stays on the private service network.
        self.channel = grpc.insecure_channel(address, options=[
            ('grpc.max_send_message_length', 101_000_000), ('grpc.max_receive_message_length', 32_000_000),
        ]) if address else None
        self.read = self.channel.unary_unary('/docreader.DocReader/Read',
                                           request_serializer=ReadRequest.SerializeToString,
                                           response_deserializer=ReadResponse.FromString) if self.channel else None

    def close(self):
        if self.channel:
            self.channel.close()

    def __call__(self, name, data):
        fmt = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
        if fmt in ('txt', 'md'):
            return _text_chunks(data, fmt, max_chars=self.chunk_max_chars, overlap=self.chunk_overlap_chars)
        signatures = {'pdf': b'%PDF-', 'docx': b'PK\x03\x04', 'doc': b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'}
        if fmt not in signatures:
            raise ParseError('原件格式不正确或文档解析服务不可用。')

        # Prefer optional external WeKnora gRPC service when configured.
        if self.read is not None:
            if not data.startswith(signatures[fmt]):
                raise ParseError('原件格式不正确或文档解析服务不可用。')
            return self._read_remote(name, data, fmt)

        # Local no-OCR parsing path (default when QA_DOCREADER_ADDRESS is unset).
        if fmt == 'doc':
            raise ParseError(_LEGACY_DOC_ERROR)
        if not data.startswith(signatures[fmt]):
            raise ParseError('原件格式不正确。')
        if fmt == 'pdf':
            return _parse_pdf_local(data, max_chars=self.chunk_max_chars, overlap=self.chunk_overlap_chars)
        return _parse_docx_local(data, max_chars=self.chunk_max_chars, overlap=self.chunk_overlap_chars)

    def _read_remote(self, name, data, fmt):
        request = ReadRequest(file_content=data, file_name=name, file_type=fmt)
        if self.engine:
            request.config.parser_engine = self.engine
        try:
            response = self.read(request, timeout=self.timeout)
        except grpc.RpcError as exc:
            code = exc.code() if isinstance(exc, grpc.Call) else None
            raise (ReaderUnavailable if code in _TEMPORARY_CODES else ParseError)('文档解析请求失败。') from None
        text = response.markdown_content
        if response.error or not text.strip():
            raise ParseError('未能从文件读取可用正文。')
        if fmt != 'pdf':
            return [{'quote': text[start:end], 'locator': {'format': fmt}}
                    for start, end in _pieces(text, max_chars=self.chunk_max_chars, overlap=self.chunk_overlap_chars)]
        chunks = []
        previous_end = 0
        for source in response.source_blocks:
            try:
                locator = json.loads(source.locator_json)
                page = locator['page']
                if not (previous_end <= source.start < source.end <= len(text) and locator['type'] == 'pdf'
                        and type(page) is int and page > 0):
                    raise ValueError
            except (TypeError, KeyError, ValueError):
                raise ParseError('文档解析服务未提供有效的物理页码。') from None
            previous_end = source.end
            part = text[source.start:source.end]
            chunks.extend({'quote': part[start:end], 'locator': {'format': 'pdf', 'page': page}}
                          for start, end in _pieces(part, max_chars=self.chunk_max_chars, overlap=self.chunk_overlap_chars))
        if not chunks:
            raise ParseError('文档解析服务未提供有效的物理页码。')
        return chunks
