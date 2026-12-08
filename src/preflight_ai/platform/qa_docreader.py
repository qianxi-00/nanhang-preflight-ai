from collections import Counter
from io import BytesIO
import json
import re
from time import monotonic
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

# Streaming XML parsing keeps peak memory <20 MB even for large documents; enforce strict zip-bomb & depth bounds.
_DOCX_XML_MAX_BYTES = 128 * 1024 * 1024
_DOCX_TOTAL_MAX_BYTES = 256 * 1024 * 1024
_DOCX_MAX_ENTRIES = 10_000
_DOCX_XML_MAX_RATIO = 200
_DOCX_STREAM_CHUNK = 65536
_DOCX_MAX_XML_DEPTH = 128
_PDF_MAX_PAGES = 2000
_PDF_DEFAULT_TIMEOUT = 120.0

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
_NUMBERED_HEADING = re.compile(r'^(\d{1,2}(?:\.\d{1,2}){0,3})\s+(\S.*)$')
_CLAUSE_PREFIX = re.compile(r'^(\d{1,2}(?:\.\d{1,2}){1,4})(?:\s+|$)')
_CN_ARTICLE_CLAUSE = re.compile(r'^(第[一二三四五六七八九十百千0-9]+条)(?:\s|$|[：:、，,])')
_LIST_START = re.compile(
    r'^(?:[（(]\d{1,2}[）)]|\d{1,2}(?:[、）)]|[.)](?!\d))|[a-zA-Z][.)）]\s*|[•·▪●■◆\-]\s+|n\s+\S|第\s*[0-9一二三四五六七八九十百千]+\s*[章节条])'
)
_SUBITEM_BOUNDARY_RE = re.compile(r'^(?:[（(]\d{1,2}[）)]|\d{1,2}(?:[、）)]|[.)](?!\d))|[a-zA-Z][.)）])\s*')
_FIGURE_CALLOUT_RE = re.compile(r'(?:按键|开关|指示灯|灯|手柄|喇叭|话筒|面板|按钮|TEST|RESET|SWITCH|PTT|HORN|---)', re.IGNORECASE)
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


def _is_heading_line(
    line: str,
    *,
    style_level: int | None = None,
    current_top_chapter: int | None = None,
) -> tuple[bool, int | None, str | None, str | None]:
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
        has_trailing_colon = rest.endswith(('：', ':'))
        rest_body = rest.rstrip(':：')
        # Allow an optional trailing colon (e.g. "3.4.5.4 危险品的分类（OM9.7.5）："),
        # but reject prose sentences containing internal commas/colons or mid-sentence wrapped clauses.
        if len(rest_body) <= 50 and rest_body and not re.search(r'[，,：:]', rest_body):
            dot_depth = num.count('.')
            # 4-level numbered items without explicit Word heading style are usually body clauses unless short/colon-ended.
            if dot_depth >= 3 and style_level is None and not has_trailing_colon:
                if len(rest_body) > 22 or re.search(r'(?:须|应|应当|必须|严禁|不得|可以|按|经|进行)', rest_body):
                    return False, None, None, None
            if '.' not in num and style_level is None:
                top_num = int(num)
                if _FIGURE_CALLOUT_RE.search(rest_body):
                    return False, None, None, None
                # Do not let an out-of-order panel/callout index (e.g. "1 ... / 2 ...") wipe out chapter 7.
                if current_top_chapter is not None and top_num < current_top_chapter:
                    return False, None, None, None
            level = dot_depth + 1
            clause = num if '.' in num else None
            return True, level, f'{num} {rest}', clause

    if style_level is not None and len(s) <= 55:
        clause_m = _CLAUSE_PREFIX.match(s)
        return True, style_level, s, (clause_m[1] if clause_m else None)

    return False, None, None, None


def _leading_top_chapter(title: str | None) -> int | None:
    if not title:
        return None
    m = re.match(r'^(\d{1,2})(?:\b|\.)', title.strip())
    return int(m[1]) if m else None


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


def _parent_clause_heading(stack: dict[int, str]) -> str | None:
    """Return the deepest section heading above subitem bullets, for context-preserving continuation headers."""
    for lvl in sorted(stack, reverse=True):
        title = (stack[lvl] or '').strip()
        if title and not _SUBITEM_BOUNDARY_RE.match(title) and len(title) <= 60:
            return title
    return None


def _format_clause_range(clauses: list[str]) -> str | None:
    unique = list(dict.fromkeys(c.strip() for c in clauses if c and c.strip()))
    if not unique:
        return None
    if len(unique) == 1:
        return unique[0]
    return f'{unique[0]}-{unique[-1]}'


_SHORT_FRAGMENT_CHARS = 80
_ANCHOR_TITLE_MAX_LEN = 75


def _unit_text(unit: dict) -> str:
    parts = [b['text'] for b in unit.get('leading_blocks', [])] + [b['text'] for b in unit['blocks']]
    return '\n'.join(p for p in parts if p).strip()


def _unit_clause(unit: dict) -> str | None:
    clauses = (
        unit.get('body_clauses')
        or unit.get('heading_clauses')
        or [b['clause'] for b in unit.get('leading_blocks', []) if b.get('clause')]
    )
    return _format_clause_range(clauses)


def _merge_two_units(target_unit: dict, extra_unit: dict, *, prepend: bool) -> dict:
    """Merge an adjacent short/heading unit into target_unit without altering section semantics."""
    if target_unit['is_table']:
        combined_leading = (
            extra_unit.get('leading_blocks', []) + extra_unit['blocks'] + target_unit.get('leading_blocks', [])
            if prepend
            else target_unit.get('leading_blocks', [])
        )
        trailing = (
            target_unit.get('trailing_blocks', [])
            if prepend
            else target_unit.get('trailing_blocks', []) + extra_unit.get('leading_blocks', []) + extra_unit['blocks']
        )
        merged = {
            **target_unit,
            'leading_blocks': combined_leading,
            'trailing_blocks': trailing,
            'body_clauses': (
                extra_unit['body_clauses'] + target_unit['body_clauses']
                if prepend else target_unit['body_clauses'] + extra_unit['body_clauses']
            ),
            'heading_clauses': (
                extra_unit['heading_clauses'] + target_unit['heading_clauses']
                if prepend else target_unit['heading_clauses'] + extra_unit['heading_clauses']
            ),
            'has_body': target_unit['has_body'] or extra_unit['has_body'],
        }
        return merged

    extra_all = extra_unit.get('leading_blocks', []) + extra_unit['blocks'] + extra_unit.get('trailing_blocks', [])
    target_all = target_unit.get('leading_blocks', []) + target_unit['blocks'] + target_unit.get('trailing_blocks', [])
    merged_blocks = (extra_all + target_all) if prepend else (target_all + extra_all)
    # Keep the substantive unit's section unless it lacks one.
    section = target_unit['section'] or extra_unit['section']
    major = target_unit['major_section'] or extra_unit['major_section']
    return {
        'blocks': merged_blocks,
        'leading_blocks': [],
        'trailing_blocks': [],
        'page': target_unit['page'],
        'section': section,
        'major_section': major,
        'body_clauses': (
            extra_unit['body_clauses'] + target_unit['body_clauses']
            if prepend else target_unit['body_clauses'] + extra_unit['body_clauses']
        ),
        'heading_clauses': (
            extra_unit['heading_clauses'] + target_unit['heading_clauses']
            if prepend else target_unit['heading_clauses'] + extra_unit['heading_clauses']
        ),
        'is_table': False,
        'has_body': target_unit['has_body'] or extra_unit['has_body'],
    }


def _make_unit(block: dict) -> dict:
    clause = block.get('clause')
    is_heading = bool(block.get('is_heading'))
    return {
        'blocks': [block],
        'leading_blocks': [],
        'trailing_blocks': [],
        'page': block.get('page'),
        'section': block.get('section'),
        'major_section': block.get('major_section') or block.get('section'),
        'body_clauses': [clause] if (clause and not is_heading) else [],
        'heading_clauses': [clause] if (clause and is_heading) else [],
        'is_table': bool(block.get('is_table')),
        'has_body': not is_heading,
    }


def _append_block_to_unit(unit: dict, block: dict) -> None:
    unit['blocks'].append(block)
    clause = block.get('clause')
    is_heading = bool(block.get('is_heading'))
    if clause:
        if is_heading:
            unit['heading_clauses'].append(clause)
        else:
            unit['body_clauses'].append(clause)
    if not unit['has_body']:
        if block.get('section'):
            unit['section'] = block['section']
        if block.get('major_section'):
            unit['major_section'] = block['major_section']
    elif block.get('section') != unit['section'] and unit['major_section']:
        unit['section'] = unit['major_section']
    if not is_heading:
        unit['has_body'] = True


def _build_semantic_units(blocks: list[dict], fmt: str) -> list[dict]:
    """Group sequential structural blocks into atomic clause/section/table semantic units."""
    units: list[dict] = []
    cur: dict | None = None

    for raw in blocks:
        text = raw['text'].strip()
        if not text:
            continue
        block = {**raw, 'text': text}
        page = block.get('page')
        section = block.get('section')
        major = block.get('major_section') or section
        is_heading = bool(block.get('is_heading'))
        is_clause_start = bool(block.get('is_clause_start'))
        is_table = bool(block.get('is_table'))

        if cur is None:
            cur = _make_unit(block)
            continue

        page_changed = (fmt == 'pdf' and page != cur['page'])
        major_changed = (major != cur['major_section'] and cur['has_body'])
        if page_changed or major_changed or cur['is_table']:
            units.append(cur)
            cur = _make_unit(block)
            continue

        if is_table:
            if not cur['has_body']:
                # Keep leading section/clause headers bound to the table that immediately follows.
                tbl_unit = _make_unit(block)
                tbl_unit['leading_blocks'] = list(cur['blocks'])
                tbl_unit['heading_clauses'] = list(cur['heading_clauses'])
                if not tbl_unit['section']:
                    tbl_unit['section'] = cur['section']
                if not tbl_unit['major_section']:
                    tbl_unit['major_section'] = cur['major_section']
                units.append(tbl_unit)
                cur = None
                continue
            units.append(cur)
            cur = _make_unit(block)
            continue

        if not cur['has_body']:
            # Previous blocks are only headings/leads; bind body (or nested subheading) cleanly to them.
            if section != cur['section'] and major != cur['major_section'] and is_heading:
                units.append(cur)
                cur = _make_unit(block)
            else:
                _append_block_to_unit(cur, block)
            continue

        # cur already has body text: break cleanly before any new heading, clause start, or subsection switch.
        if is_heading or is_clause_start or section != cur['section']:
            units.append(cur)
            cur = _make_unit(block)
            continue

        _append_block_to_unit(cur, block)

    if cur is not None:
        units.append(cur)
    return units


def _same_absorption_scope(a: dict, b: dict, fmt: str, *, require_same_major: bool = True) -> bool:
    if fmt == 'pdf' and a['page'] != b['page']:
        return False
    if require_same_major and a['major_section'] and b['major_section'] and a['major_section'] != b['major_section']:
        return False
    return True


def _unit_contains_line(unit: dict, fragment: str) -> bool:
    needle = fragment.strip()
    if not needle:
        return False
    return needle in _unit_text(unit)


def _absorb_short_units(units: list[dict], fmt: str, *, max_chars: int, short_limit: int = _SHORT_FRAGMENT_CHARS) -> list[dict]:
    """Absorb orphan headings and <short_limit prose fragments into adjacent same-section units in O(N)."""
    if len(units) <= 1:
        return units

    def wrap(unit: dict) -> tuple[dict, str, int]:
        text = _unit_text(unit)
        return (unit, text, len(text))

    def is_orphan(entry: tuple[dict, str, int]) -> bool:
        unit, _, length = entry
        return (not unit['has_body']) or (not unit['is_table'] and length < short_limit)

    left: list[tuple[dict, str, int]] = []
    right: list[tuple[dict, str, int]] = [wrap(u) for u in reversed(units)]

    while right:
        cur_entry = right.pop()
        if not is_orphan(cur_entry):
            left.append(cur_entry)
            continue

        cur, cur_text, cur_len = cur_entry
        cur_needle = cur_text.strip()
        prv_entry = left[-1] if left else None
        nxt_entry = right[-1] if right else None

        # Drop duplicate banner lines repeated verbatim inside an adjacent unit (e.g. table cross-page banners).
        if cur_len < short_limit and cur_needle and (
            (prv_entry is not None
             and _same_absorption_scope(cur, prv_entry[0], fmt, require_same_major=False)
             and cur_needle in prv_entry[1])
            or (nxt_entry is not None
                and _same_absorption_scope(cur, nxt_entry[0], fmt, require_same_major=False)
                and cur_needle in nxt_entry[1])
        ):
            if left and is_orphan(left[-1]):
                right.append(left.pop())
            continue

        # Prefer merging a heading-only or lead-in fragment forward into the following unit.
        if nxt_entry is not None and _same_absorption_scope(cur, nxt_entry[0], fmt, require_same_major=cur['has_body']):
            nxt, _, nxt_len = nxt_entry
            can_prepend_to_table = nxt['is_table'] and cur_len <= max(120, max_chars // 3)
            can_prepend_to_prose = (not nxt['is_table']) and (
                not cur['has_body'] or (cur_len + 1 + nxt_len <= max_chars) or cur_len < short_limit
            )
            if can_prepend_to_table or can_prepend_to_prose:
                right[-1] = wrap(_merge_two_units(nxt, cur, prepend=True))
                if left and is_orphan(left[-1]):
                    right.append(left.pop())
                continue

        # Otherwise attach backward to the previous same-page/same-section unit if it fits.
        if prv_entry is not None and _same_absorption_scope(cur, prv_entry[0], fmt, require_same_major=True):
            prv, _, prv_len = prv_entry
            if (not prv['is_table'] and prv_len + 1 + cur_len <= max_chars) or (
                prv['is_table'] and cur_len < short_limit
            ):
                merged = wrap(_merge_two_units(prv, cur, prepend=False))
                left[-1] = merged
                if is_orphan(merged):
                    right.append(left.pop())
                continue

        left.append(cur_entry)

    return [entry[0] for entry in left]


def _group_subitem_lines(lines: list[str]) -> list[str]:
    """Group raw lines so numbered subitems ((1), a., 1、) stick together with their continuation lines."""
    groups: list[str] = []
    cur: list[str] = []
    for raw in lines:
        ln = raw.strip()
        if not ln:
            continue
        if _SUBITEM_BOUNDARY_RE.match(ln) and cur:
            groups.append('\n'.join(cur))
            cur = [ln]
        else:
            cur.append(ln)
    if cur:
        groups.append('\n'.join(cur))
    return groups


def _looks_like_anchor_title(line: str, unit: dict) -> bool:
    s = line.strip()
    if not s or len(s) > _ANCHOR_TITLE_MAX_LEN or len(s) < 3:
        return False
    first_block = unit['blocks'][0] if unit['blocks'] else {}
    if first_block.get('is_heading') and s == first_block.get('text', '').splitlines()[0].strip():
        return True
    if _is_heading_line(s, style_level=first_block.get('style_level'))[0]:
        return True
    if _CLAUSE_PREFIX.match(s) and len(s) <= 45 and not _ends_terminal(s.rstrip(':：')):
        return True
    if s.endswith(('：', ':')) and len(s) <= 55:
        return True
    return False


def _split_oversized_prose_unit(unit: dict, *, max_chars: int, overlap: int, target: int) -> list[str]:
    """Split an oversized prose clause on subitem boundaries while keeping its original title on continuations."""
    full_text = _unit_text(unit)
    if len(full_text) <= max_chars:
        return [full_text]

    all_blocks = unit.get('leading_blocks', []) + unit['blocks'] + unit.get('trailing_blocks', [])
    leading_headings: list[str] = []
    body_start_idx = 0
    for idx, blk in enumerate(all_blocks):
        if blk.get('is_heading') and '\n' not in blk.get('text', '').strip():
            leading_headings.append(blk['text'].strip())
            body_start_idx = idx + 1
        else:
            break

    body_blocks = all_blocks[body_start_idx:]
    body_text = '\n'.join(b['text'].strip() for b in body_blocks if b.get('text', '').strip()).strip()
    if not body_blocks:
        return _semantic_split(full_text, max_chars=max_chars, overlap=overlap, target=target)

    # Single unbroken body paragraph (optionally preceded by pure heading lines): preserve exact sentence-window overlap.
    if len(body_blocks) == 1 and '\n' not in body_text:
        return _semantic_split(full_text, max_chars=max_chars, overlap=overlap, target=target)

    lines = [ln.strip() for ln in body_text.splitlines() if ln.strip()]
    if not lines:
        return _semantic_split(full_text, max_chars=max_chars, overlap=overlap, target=target)

    anchor_title: str | None = None
    content_lines = lines
    if not leading_headings and _looks_like_anchor_title(lines[0], unit) and len(lines[0]) <= max_chars // 4:
        anchor_title = lines[0]
        content_lines = lines[1:]
    elif leading_headings and len(leading_headings[-1]) <= max_chars // 4:
        anchor_title = leading_headings[-1]

    groups = _group_subitem_lines(content_lines)
    if len(groups) <= 1 and not anchor_title:
        return _semantic_split(full_text, max_chars=max_chars, overlap=overlap, target=target)

    first_prefix_lines = list(leading_headings) if leading_headings else ([anchor_title] if anchor_title else [])
    if first_prefix_lines and len('\n'.join(first_prefix_lines)) > int(max_chars * 0.4):
        # Trim very tall leading heading stack via semantic split rather than leaving zero room for body.
        return _semantic_split(full_text, max_chars=max_chars, overlap=overlap, target=target)

    pieces: list[str] = []
    buf: list[str] = list(first_prefix_lines)
    buf_has_body = False
    is_first_piece = True

    def flush_piece():
        nonlocal buf, buf_has_body, is_first_piece
        if not buf or not buf_has_body:
            return
        text = '\n'.join(buf).strip()
        if text:
            pieces.append(text)
        buf = [anchor_title] if anchor_title else []
        buf_has_body = False
        is_first_piece = False

    for grp in groups:
        cur_text = '\n'.join(buf)
        projected = len(cur_text) + (1 if cur_text else 0) + len(grp)
        if buf_has_body and (projected > max_chars or (projected > target and len(cur_text) >= int(max_chars * 0.45))):
            flush_piece()

        prefix_str = '\n'.join(buf)
        avail = max_chars - (len(prefix_str) + 1 if prefix_str else 0)
        if len(grp) <= avail:
            buf.append(grp)
            buf_has_body = True
            continue

        # If leading heading lines still haven't acquired any body text, bind them into Piece 0 of the split group.
        if not buf_has_body and buf:
            combined_first = prefix_str + '\n' + grp
            sub_target = min(max_chars, target)
            sub_pieces = _semantic_split(combined_first, max_chars=max_chars, overlap=overlap, target=sub_target)
            for s_idx, sub in enumerate(sub_pieces):
                if s_idx > 0 and anchor_title and not sub.startswith(anchor_title) and len(anchor_title) + 1 + len(sub) <= max_chars:
                    # Prefer keeping whole-sentence starts if no subitems; prepend anchor when subitem chunked.
                    if _SUBITEM_BOUNDARY_RE.match(sub):
                        sub = f'{anchor_title}\n{sub}'
                pieces.append(sub)
            buf = [anchor_title] if anchor_title else []
            buf_has_body = False
            is_first_piece = False
            continue

        if buf_has_body:
            flush_piece()
            prefix_str = '\n'.join(buf)
            avail = max_chars - (len(prefix_str) + 1 if prefix_str else 0)

        sub_budget = max(80, avail)
        sub_target = min(sub_budget, max(60, int(sub_budget * 0.85)))
        sub_overlap = min(overlap, max(0, sub_budget // 4))
        for sub in _semantic_split(grp, max_chars=sub_budget, overlap=sub_overlap, target=sub_target):
            piece_head = anchor_title if (anchor_title and not sub.startswith(anchor_title)) else ''
            combined = f'{piece_head}\n{sub}' if (piece_head and len(piece_head) + 1 + len(sub) <= max_chars) else sub
            pieces.append(combined)
            is_first_piece = False
        buf = [anchor_title] if anchor_title else []
        buf_has_body = False

    if buf_has_body:
        flush_piece()

    return pieces or _semantic_split(full_text, max_chars=max_chars, overlap=overlap, target=target)


def _split_table_unit_into_pieces(unit: dict, *, max_chars: int, overlap: int, target: int) -> list[str]:
    table_text = unit['blocks'][0]['text'].strip()
    leading = '\n'.join(b['text'].strip() for b in unit.get('leading_blocks', []) if b.get('text', '').strip()).strip()
    trailing = '\n'.join(b['text'].strip() for b in unit.get('trailing_blocks', []) if b.get('text', '').strip()).strip()

    first_cap = max_chars
    raw_pieces = _split_markdown_table(table_text, max_chars=max_chars, overlap=overlap, target=target)
    if leading and raw_pieces:
        if len(leading) + 1 + len(raw_pieces[0]) <= max_chars:
            raw_pieces[0] = f'{leading}\n{raw_pieces[0]}'
        else:
            # Re-split with first piece leaving room for the heading/lead-in, or emit lead-in chunks if huge.
            budget = max_chars - len(leading) - 1
            if budget >= 160:
                lines = [ln for ln in table_text.splitlines() if ln.strip()]
                has_hdr = len(lines) >= 2 and bool(_MD_TABLE_SEP.match(lines[1]))
                hdr = '\n'.join(lines[:2]) if has_hdr else ''
                body_rows = lines[2:] if has_hdr else lines
                first_buf = [hdr] if hdr else []
                first_len = len(hdr)
                taken = 0
                for r in body_rows:
                    need = (1 if first_buf else 0) + len(r)
                    if first_len + need > budget:
                        break
                    first_buf.append(r)
                    first_len += need
                    taken += 1
                if taken >= 1:
                    head_piece = f'{leading}\n' + '\n'.join(first_buf)
                    rest_rows = body_rows[taken:]
                    rest_pieces: list[str] = []
                    if rest_rows:
                        rest_tbl = (f'{hdr}\n' if hdr else '') + '\n'.join(rest_rows)
                        rest_pieces = _split_markdown_table(rest_tbl, max_chars=max_chars, overlap=overlap, target=target)
                    raw_pieces = [head_piece, *rest_pieces]
                else:
                    raw_pieces = _semantic_split(leading, max_chars=first_cap, overlap=overlap, target=target) + raw_pieces
            else:
                raw_pieces = _semantic_split(leading, max_chars=first_cap, overlap=overlap, target=target) + raw_pieces

    if trailing and raw_pieces:
        if len(raw_pieces[-1]) + 1 + len(trailing) <= max_chars:
            raw_pieces[-1] = f'{raw_pieces[-1]}\n{trailing}'
        else:
            raw_pieces.extend(_semantic_split(trailing, max_chars=max_chars, overlap=overlap, target=target))

    return [p for p in raw_pieces if p.strip()]


def _chunk_blocks(blocks: list[dict], fmt: str, *,
                  max_chars: int = _DEFAULT_CHUNK_MAX_CHARS,
                  overlap: int = _DEFAULT_CHUNK_OVERLAP_CHARS) -> list[dict]:
    """Assemble parsed structural blocks into clause-coherent semantic chunks bounded by max_chars."""
    target = min(max_chars, max(1, int(max_chars * 0.85)))
    short_merge_floor = min(target, max(1, int(max_chars * 0.35)))

    units = _build_semantic_units(blocks, fmt)
    units = _absorb_short_units(units, fmt, max_chars=max_chars)

    chunks: list[dict] = []

    def emit_chunk_record(quote: str, *, page: int | None, section: str | None,
                          clause: str | None, anchor_heading: str | None = None) -> None:
        cleaned = quote.strip()
        if not cleaned:
            return
        first_line = cleaned.splitlines()[0].strip()
        if (anchor_heading and _SUBITEM_BOUNDARY_RE.match(first_line)
                and anchor_heading not in cleaned
                and len(anchor_heading) + 1 + len(cleaned) <= max_chars):
            cleaned = f'{anchor_heading}\n{cleaned}'
        if len(cleaned) > max_chars:
            for sub in _semantic_split(cleaned, max_chars=max_chars, overlap=overlap, target=target):
                emit_chunk_record(sub, page=page, section=section, clause=clause, anchor_heading=anchor_heading)
            return
        loc: dict = {'format': fmt}
        if fmt == 'pdf' and page is not None:
            loc['page'] = page
        if section:
            loc['section'] = section
        if clause:
            loc['clause'] = clause
        chunks.append({'quote': cleaned, 'locator': loc})

    buf_units: list[dict] = []
    buf_len = 0
    buf_page: int | None = None
    buf_section: str | None = None
    buf_major_section: str | None = None
    buf_anchor_heading: str | None = None
    buf_has_body = False

    def unit_anchor(u: dict) -> str | None:
        for b in u.get('blocks', []):
            if b.get('leaf_heading'):
                return b['leaf_heading']
        for b in u.get('leading_blocks', []):
            if b.get('leaf_heading'):
                return b['leaf_heading']
        return None

    def flush_buf() -> None:
        nonlocal buf_units, buf_len, buf_page, buf_section, buf_major_section, buf_anchor_heading, buf_has_body
        if not buf_units:
            return
        joined = '\n'.join(_unit_text(u) for u in buf_units if _unit_text(u)).strip()
        body_clauses: list[str] = []
        heading_clauses: list[str] = []
        for u in buf_units:
            body_clauses.extend(u.get('body_clauses', []))
            heading_clauses.extend(u.get('heading_clauses', []))
        clause_str = _format_clause_range(body_clauses or heading_clauses)
        emit_chunk_record(joined, page=buf_page, section=buf_section, clause=clause_str, anchor_heading=buf_anchor_heading)
        buf_units = []
        buf_len = 0
        buf_page = None
        buf_section = None
        buf_major_section = None
        buf_anchor_heading = None
        buf_has_body = False

    for unit in units:
        u_text = _unit_text(unit)
        if not u_text:
            continue
        u_page = unit['page']
        u_section = unit['section']
        u_major = unit['major_section'] or u_section
        u_anchor = unit_anchor(unit)
        u_len = len(u_text)

        # Oversized single unit (table or long clause) always gets its own coherent emission after flushing prior prose.
        if u_len > max_chars:
            if unit['is_table'] and buf_units and not buf_has_body:
                for bu in buf_units:
                    unit = _merge_two_units(unit, bu, prepend=True)
                buf_units, buf_len, buf_page, buf_section, buf_major_section, buf_anchor_heading, buf_has_body = (
                    [], 0, None, None, None, None, False
                )
            else:
                flush_buf()

            clause_str = _unit_clause(unit)
            pieces = (
                _split_table_unit_into_pieces(unit, max_chars=max_chars, overlap=overlap, target=target)
                if unit['is_table']
                else _split_oversized_prose_unit(unit, max_chars=max_chars, overlap=overlap, target=target)
            )
            for piece in pieces:
                emit_chunk_record(
                    piece, page=u_page, section=u_section, clause=clause_str,
                    anchor_heading=(None if unit['is_table'] else u_anchor),
                )
            continue

        # Tables that exceed target or cross section/page flush prior prose; compact same-section tables can stay with lead text.
        if buf_units:
            page_changed = (fmt == 'pdf' and u_page != buf_page)
            major_changed = (u_major != buf_major_section and buf_has_body)
            sec_changed = (u_section != buf_section and buf_has_body)
            projected = buf_len + 1 + u_len

            should_break = (
                page_changed
                or major_changed
                or projected > max_chars
                or (sec_changed and buf_len >= short_merge_floor)
                or (buf_has_body and projected > target and buf_len >= short_merge_floor)
                or (unit['is_table'] and buf_has_body and projected > target)
            )
            if should_break:
                flush_buf()

        if not buf_units:
            buf_page = u_page
            buf_section = u_section
            buf_major_section = u_major
            buf_anchor_heading = u_anchor
        elif not buf_has_body:
            if u_section:
                buf_section = u_section
            if u_major:
                buf_major_section = u_major
            if u_anchor:
                buf_anchor_heading = u_anchor
        elif u_section != buf_section and buf_major_section:
            buf_section = buf_major_section

        buf_units.append(unit)
        buf_len = buf_len + (1 if len(buf_units) > 1 else 0) + u_len
        if unit['has_body']:
            buf_has_body = True

    flush_buf()
    return chunks


def _page_may_have_table(page) -> bool:
    """Cheap vector-drawing pre-check to skip expensive find_tables() on pure prose PDF pages."""
    try:
        drawings = page.get_drawings()
    except Exception:
        return True
    if not drawings:
        return False
    horiz = 0
    vert = 0
    rects = 0
    for d in drawings:
        for item in d.get('items') or ():
            kind = item[0]
            if kind == 'l' and len(item) >= 3:
                p1, p2 = item[1], item[2]
                dx = abs(p1.x - p2.x)
                dy = abs(p1.y - p2.y)
                if dy <= 2.0 and dx >= 12.0:
                    horiz += 1
                elif dx <= 2.0 and dy >= 6.0:
                    vert += 1
            elif kind == 're' and len(item) >= 2:
                rect = item[1]
                if rect.width >= 10.0 and rect.height >= 6.0:
                    rects += 1
                    horiz += 2
                    vert += 2
            elif kind == 'qu' and len(item) >= 2:
                rects += 1
                horiz += 2
                vert += 2
            if horiz >= 2 or (horiz >= 1 and vert >= 1) or rects >= 2:
                return True
    return False


def _extract_pdf_tables(page) -> list[tuple[float, float, float, float, str]]:
    """Detect structured tables on a PyMuPDF page and convert them to Markdown pipe tables."""
    if not _page_may_have_table(page):
        return []
    try:
        finder = page.find_tables()
        tables = getattr(finder, 'tables', None) or []
    except Exception:
        return []

    extracted: list[tuple[float, float, float, float, str]] = []
    for tbl in tables:
        try:
            bbox = tbl.bbox
            raw_rows = tbl.extract()
        except Exception:
            continue
        if not bbox or len(bbox) != 4 or not raw_rows or len(raw_rows) < 2:
            continue
        cleaned_rows: list[list[str]] = []
        for row in raw_rows:
            if not row:
                continue
            cells = [_repair_inline_wraps(str(c or '')) for c in row]
            if any(cells):
                cleaned_rows.append(cells)
        if len(cleaned_rows) < 2:
            continue
        cols = max(len(r) for r in cleaned_rows)
        if cols < 2:
            continue
        normalized = [[_escape_md_cell(r[i]) if i < len(r) else '' for i in range(cols)] for r in cleaned_rows]
        # Drop phantom all-empty columns introduced by double/broken PDF grid rulings.
        active_cols = [c for c in range(cols) if any(r[c] for r in normalized)]
        if len(active_cols) < 2:
            continue
        compact = [[r[c] for c in active_cols] for r in normalized]
        col_count = len(active_cols)
        md_lines = [
            '| ' + ' | '.join(compact[0]) + ' |',
            '| ' + ' | '.join(['---'] * col_count) + ' |',
        ]
        for r in compact[1:]:
            if any(cell for cell in r):
                md_lines.append('| ' + ' | '.join(r) + ' |')
        if len(md_lines) < 3:
            continue
        extracted.append((float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]), '\n'.join(md_lines)))
    return extracted


def _block_covered_by_tables(x0: float, y0: float, x1: float, y1: float,
                             table_boxes: list[tuple[float, float, float, float, str]]) -> bool:
    if not table_boxes:
        return False
    cx = (x0 + x1) * 0.5
    cy = (y0 + y1) * 0.5
    area = max(1.0, (x1 - x0) * (y1 - y0))
    for tx0, ty0, tx1, ty1, _ in table_boxes:
        pad = 2.0
        if (tx0 - pad) <= cx <= (tx1 + pad) and (ty0 - pad) <= cy <= (ty1 + pad):
            return True
        ix0, iy0 = max(x0, tx0 - pad), max(y0, ty0 - pad)
        ix1, iy1 = min(x1, tx1 + pad), min(y1, ty1 + pad)
        if ix1 > ix0 and iy1 > iy0 and ((ix1 - ix0) * (iy1 - iy0)) / area >= 0.5:
            return True
    return False


def _parse_pdf_local(data: bytes, *, max_chars: int = _DEFAULT_CHUNK_MAX_CHARS,
                     overlap: int = _DEFAULT_CHUNK_OVERLAP_CHARS,
                     max_pages: int = _PDF_MAX_PAGES,
                     timeout_seconds: float | None = _PDF_DEFAULT_TIMEOUT) -> list[dict]:
    try:
        doc = pymupdf.open(stream=data, filetype='pdf')
    except Exception:
        raise ParseError('PDF 文件损坏或无法读取。') from None

    raw_pages: list[tuple[int, float, list[tuple[float, float, float, float, str]], list[tuple[float, float, float, float, str]]]] = []
    total_non_ws = 0
    deadline = (monotonic() + timeout_seconds) if (timeout_seconds is not None and timeout_seconds > 0) else None
    try:
        if len(doc) > max_pages:
            raise ParseError(f'PDF 页数超过上限（{max_pages} 页），请拆分文档后上传。')
        for idx, page in enumerate(doc):
            if deadline is not None and monotonic() > deadline:
                raise ParseError('PDF 解析超时，请拆分文档后上传。')
            height = float(page.rect.height) if page.rect and page.rect.height else 1.0
            table_items = _extract_pdf_tables(page)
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
            raw_pages.append((idx + 1, height, page_blocks, table_items))
    finally:
        doc.close()

    if total_non_ws < _MIN_PDF_TEXT_CHARS:
        raise ParseError(_SCANNED_PDF_ERROR)

    num_pages = len(raw_pages)
    # Detect repeated running headers/footers across >= 3 pages in top/bottom margins.
    margin_line_pages: Counter[str] = Counter()
    if num_pages >= 3:
        for _, height, page_blocks, _ in raw_pages:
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

    for page_num, height, page_blocks, table_items in raw_pages:
        # Filter margin headers/footers, table-covered duplicate blocks, and bare page numbers.
        cleaned_items: list[tuple[float, float, str, bool]] = []
        for x0, y0, x1, y1, text in page_blocks:
            if _block_covered_by_tables(x0, y0, x1, y1, table_items):
                continue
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
                cleaned_items.append((x0, y0, block_text, False))

        # Sort prose blocks top-to-bottom before merging wrapped continuations (handles hanging indents).
        cleaned_items.sort(key=lambda item: (round(item[1], 1), round(item[0], 1)))
        merged_prose: list[tuple[float, float, str, bool]] = []
        for x0, y0, text, is_tbl in cleaned_items:
            if merged_prose:
                prev_x0, prev_y0, prev_text, prev_tbl = merged_prose[-1]
                prev_lines = prev_text.splitlines()
                cur_lines = text.splitlines()
                if (not is_tbl and not prev_tbl and prev_lines and cur_lines
                        and abs(x0 - prev_x0) <= 75.0 and 0 <= (y0 - prev_y0) <= 85.0
                        and _should_merge_wrapped(prev_lines[-1], cur_lines[0], min_prev_len=14)):
                    stitched = _join_wrapped(prev_lines[-1], cur_lines[0])
                    new_lines = prev_lines[:-1] + [stitched] + cur_lines[1:]
                    merged_prose[-1] = (prev_x0, prev_y0, '\n'.join(new_lines), False)
                    continue
            merged_prose.append((x0, y0, text, is_tbl))

        combined_page_items = merged_prose + [
            (tx0, ty0, md_tbl, True) for tx0, ty0, _, _, md_tbl in table_items
        ]
        combined_page_items.sort(key=lambda item: (round(item[1], 1), round(item[0], 1)))

        # Drop isolated bare page numbers at the very start/end of a multi-page PDF page.
        if num_pages >= 2:
            while combined_page_items and not combined_page_items[0][3] and _BARE_PAGE_NUM.match(combined_page_items[0][2]):
                combined_page_items.pop(0)
            while combined_page_items and not combined_page_items[-1][3] and _BARE_PAGE_NUM.match(combined_page_items[-1][2]):
                combined_page_items.pop()

        for _, _, text, is_tbl in combined_page_items:
            remaining_non_ws += sum(1 for ch in text if not ch.isspace())
            if is_tbl:
                structural_blocks.append({
                    'text': text,
                    'page': page_num,
                    'section': _format_section(section_stack),
                    'major_section': _format_section(section_stack, max_level=2),
                    'leaf_heading': _parent_clause_heading(section_stack),
                    'clause': current_clause,
                    'is_heading': False,
                    'is_clause_start': False,
                    'is_table': True,
                    'style_level': None,
                })
                continue

            first_line = text.splitlines()[0]
            top_chapter = _leading_top_chapter(section_stack.get(1))
            is_heading, level, sec_title, h_clause = _is_heading_line(first_line, current_top_chapter=top_chapter)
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
                    'leaf_heading': _parent_clause_heading(section_stack),
                    'clause': current_clause,
                    'is_heading': True,
                    'is_clause_start': bool(h_clause),
                    'is_table': False,
                    'style_level': None,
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
                'leaf_heading': _parent_clause_heading(section_stack),
                'clause': current_clause,
                'is_heading': False,
                'is_clause_start': is_clause_start,
                'is_table': False,
                'style_level': None,
            })

    if remaining_non_ws < _MIN_PDF_TEXT_CHARS or not structural_blocks:
        raise ParseError(_SCANNED_PDF_ERROR)

    chunks = _chunk_blocks(structural_blocks, 'pdf', max_chars=max_chars, overlap=overlap)
    if not chunks:
        raise ParseError(_SCANNED_PDF_ERROR)
    return chunks


def check_docx_archive(zf: ZipFile, *, max_total_bytes: int = _DOCX_TOTAL_MAX_BYTES,
                       max_entries: int = _DOCX_MAX_ENTRIES,
                       max_ratio: int = _DOCX_XML_MAX_RATIO) -> None:
    """Validate cumulative ZIP archive size, entry count, and per-entry header ratios before extraction."""
    infos = zf.infolist()
    if len(infos) > max_entries:
        raise ParseError('DOCX 压缩包条目过多，无法解析。')
    total_size = 0
    for item in infos:
        if item.file_size < 0 or item.compress_size < 0:
            raise ParseError('DOCX 正文过大或压缩异常，请拆分后上传。')
        total_size += item.file_size
        if total_size > max_total_bytes:
            raise ParseError('DOCX 正文过大或压缩异常，请拆分后上传。')
        if item.compress_size > 0 and item.file_size / item.compress_size > max_ratio:
            raise ParseError('DOCX 正文过大或压缩异常，请拆分后上传。')


class _BoundedZipStream:
    """Streaming file wrapper that enforces actual decompressed byte count and compression ratio."""

    def __init__(self, stream, *, compress_size: int, max_bytes: int, max_ratio: int):
        self._stream = stream
        self._compress_size = max(int(compress_size or 0), 1)
        self._max_bytes = max_bytes
        self._max_ratio = max_ratio
        self.bytes_read = 0

    def read(self, size: int = -1) -> bytes:
        to_read = _DOCX_STREAM_CHUNK if (size is None or size < 0) else min(size, _DOCX_STREAM_CHUNK)
        chunk = self._stream.read(to_read)
        if not chunk:
            return b''
        self.bytes_read += len(chunk)
        if self.bytes_read > self._max_bytes:
            raise ParseError('DOCX 正文过大或压缩异常，请拆分后上传。')
        # Enforce actual decompression ratio even if ZIP central-directory headers were spoofed.
        if self.bytes_read > 65536 and self.bytes_read / self._compress_size > self._max_ratio:
            raise ParseError('DOCX 正文过大或压缩异常，请拆分后上传。')
        return chunk


def read_zip_member_bounded(zf: ZipFile, name: str, *, max_bytes: int = _DOCX_XML_MAX_BYTES,
                            max_ratio: int = _DOCX_XML_MAX_RATIO) -> bytes:
    """Read a ZIP member with header + actual streaming byte and ratio enforcement."""
    info = zf.getinfo(name)
    if info.file_size > max_bytes or (info.compress_size > 0 and info.file_size / info.compress_size > max_ratio):
        raise ParseError('DOCX 正文过大或压缩异常，请拆分后上传。')
    buf = bytearray()
    with zf.open(info) as raw_stream:
        bounded = _BoundedZipStream(raw_stream, compress_size=info.compress_size,
                                    max_bytes=max_bytes, max_ratio=max_ratio)
        while True:
            chunk = bounded.read(_DOCX_STREAM_CHUNK)
            if not chunk:
                break
            buf.extend(chunk)
    return bytes(buf)


def _extract_docx_paragraph(p_el: ET.Element, *, _depth: int = 0) -> tuple[str, int | None]:
    """Extract cleaned text and optional heading level from a <w:p> element, skipping deletions & Fallbacks."""
    if _depth > _DOCX_MAX_XML_DEPTH:
        raise ParseError('DOCX 正文 XML 嵌套层级过深，无法解析。')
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
    skip_tags = (_MC_FALLBACK, f'{_W_TAG}del', f'{_W_TAG}drawing', f'{_W_TAG}pict', f'{_W_TAG}object', f'{_W_TAG}instrText')

    def walk(node: ET.Element, depth: int):
        if depth > _DOCX_MAX_XML_DEPTH:
            raise ParseError('DOCX 正文 XML 嵌套层级过深，无法解析。')
        tag = node.tag
        if tag in skip_tags:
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
            walk(child, depth + 1)

    walk(p_el, _depth)
    text = _repair_inline_wraps(''.join(parts))
    return text, style_level


def _escape_md_cell(text: str) -> str:
    return text.replace('|', '\\|').replace('\n', ' ').strip()


def _extract_docx_nested_table_lines(tbl_el: ET.Element, *, _depth: int = 0) -> list[str]:
    if _depth > _DOCX_MAX_XML_DEPTH:
        raise ParseError('DOCX 正文 XML 嵌套层级过深，无法解析。')
    lines: list[str] = []
    for tr in tbl_el.findall(f'{_W_TAG}tr'):
        nested_cells: list[str] = []
        for tc in tr.findall(f'{_W_TAG}tc'):
            cell_text = _extract_docx_cell_text(tc, _depth=_depth + 1)
            if cell_text:
                nested_cells.append(cell_text.replace('\n', ' '))
        if nested_cells:
            lines.append(' | '.join(nested_cells))
    return lines


def _extract_docx_cell_text(tc_el: ET.Element, *, _depth: int = 0) -> str:
    if _depth > _DOCX_MAX_XML_DEPTH:
        raise ParseError('DOCX 正文 XML 嵌套层级过深，无法解析。')
    parts: list[str] = []
    for child in _iter_docx_body_children(tc_el, _depth=_depth + 1):
        if child.tag == f'{_W_TAG}p':
            pt, _ = _extract_docx_paragraph(child, _depth=_depth + 1)
            if pt:
                parts.append(pt)
        elif child.tag == f'{_W_TAG}tbl':
            parts.extend(_extract_docx_nested_table_lines(child, _depth=_depth + 1))
    return '\n'.join(parts).strip()


def _extract_docx_table_items(tbl_el: ET.Element, *, _depth: int = 0) -> list[tuple[str, bool]]:
    """Extract a <w:tbl> into clean prose (for 1-col layout boxes) and Markdown pipe tables (for >=2-col grids)."""
    if _depth > _DOCX_MAX_XML_DEPTH:
        raise ParseError('DOCX 正文 XML 嵌套层级过深，无法解析。')
    rows: list[list[str]] = []
    for tr in tbl_el.findall(f'{_W_TAG}tr'):
        cells: list[str] = []
        for tc in tr.findall(f'{_W_TAG}tc'):
            cells.append(_extract_docx_cell_text(tc, _depth=_depth + 1))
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


def _iter_docx_body_children(container: ET.Element, *, _depth: int = 0):
    if _depth > _DOCX_MAX_XML_DEPTH:
        raise ParseError('DOCX 正文 XML 嵌套层级过深，无法解析。')
    for child in container:
        if child.tag in (f'{_W_TAG}p', f'{_W_TAG}tbl'):
            yield child
        elif child.tag == f'{_W_TAG}sdt':
            content = child.find(f'{_W_TAG}sdtContent')
            if content is not None:
                yield from _iter_docx_body_children(content, _depth=_depth + 1)


def _is_logical_body_container(ancestors: list[str]) -> bool:
    """True iff the tag chain from <w:body> down to a child is empty or pairs of (<w:sdt>, <w:sdtContent>)."""
    if not ancestors:
        return True
    if len(ancestors) % 2 != 0:
        return False
    sdt = f'{_W_TAG}sdt'
    sdt_content = f'{_W_TAG}sdtContent'
    for i in range(0, len(ancestors), 2):
        if ancestors[i] != sdt or ancestors[i + 1] != sdt_content:
            return False
    return True


def _parse_docx_local(data: bytes, *, max_chars: int = _DEFAULT_CHUNK_MAX_CHARS,
                      overlap: int = _DEFAULT_CHUNK_OVERLAP_CHARS) -> list[dict]:
    # Pass 1: Stream word/document.xml with ET.iterparse + elem.clear() so peak RAM stays <20 MB.
    raw_elements: list[dict] = []
    body_found = False
    body_tag = f'{_W_TAG}body'
    p_tag = f'{_W_TAG}p'
    tbl_tag = f'{_W_TAG}tbl'

    try:
        with ZipFile(BytesIO(data)) as zf:
            check_docx_archive(zf)
            info = zf.getinfo('word/document.xml')
            if info.file_size > _DOCX_XML_MAX_BYTES or (
                    info.compress_size > 0 and info.file_size / info.compress_size > _DOCX_XML_MAX_RATIO):
                raise ParseError('DOCX 正文过大或压缩异常，请拆分后上传。')
            with zf.open(info) as raw_stream:
                bounded = _BoundedZipStream(raw_stream, compress_size=info.compress_size,
                                            max_bytes=_DOCX_XML_MAX_BYTES, max_ratio=_DOCX_XML_MAX_RATIO)
                elem_stack: list[ET.Element] = []
                body_idx: int | None = None
                active_top_elem: ET.Element | None = None
                for event, elem in ET.iterparse(bounded, events=('start', 'end')):
                    if event == 'start':
                        elem_stack.append(elem)
                        if len(elem_stack) > _DOCX_MAX_XML_DEPTH:
                            raise ParseError('DOCX 正文 XML 嵌套层级过深，无法解析。')
                        if body_idx is None and elem.tag == body_tag:
                            body_idx = len(elem_stack) - 1
                            body_found = True
                        elif body_idx is not None and active_top_elem is None and elem.tag in (p_tag, tbl_tag):
                            ancestors = [e.tag for e in elem_stack[body_idx + 1:-1]]
                            if _is_logical_body_container(ancestors):
                                active_top_elem = elem
                    else:
                        if elem_stack:
                            elem_stack.pop()
                        parent = elem_stack[-1] if elem_stack else None
                        if active_top_elem is elem:
                            if elem.tag == p_tag:
                                text, style_level = _extract_docx_paragraph(elem)
                                if text:
                                    # Merge split paragraphs from PDF-to-Word conversion.
                                    if (raw_elements and not raw_elements[-1]['is_table'] and style_level is None
                                            and _should_merge_wrapped(raw_elements[-1]['text'], text, min_prev_len=18)):
                                        raw_elements[-1]['text'] = _join_wrapped(raw_elements[-1]['text'], text)
                                    else:
                                        raw_elements.append({'text': text, 'style_level': style_level, 'is_table': False})
                            elif elem.tag == tbl_tag:
                                for tbl_text, is_table in _extract_docx_table_items(elem):
                                    if tbl_text:
                                        raw_elements.append({'text': tbl_text, 'style_level': None, 'is_table': is_table})
                            active_top_elem = None
                            elem.clear()
                            if parent is not None:
                                try:
                                    parent.remove(elem)
                                except ValueError:
                                    pass
                        elif body_idx is not None and len(elem_stack) == body_idx:
                            body_idx = None
                            elem.clear()
                        elif active_top_elem is None and body_idx is not None:
                            # Free non-content sibling subtrees (e.g. sectPr, sdtPr) immediately.
                            if elem.tag not in (f'{_W_TAG}sdt', f'{_W_TAG}sdtContent'):
                                elem.clear()
                                if parent is not None:
                                    try:
                                        parent.remove(elem)
                                    except ValueError:
                                        pass
    except ParseError:
        raise
    except ET.ParseError:
        raise ParseError('DOCX 正文 XML 格式异常，无法解析。') from None
    except (BadZipFile, KeyError, OSError):
        raise ParseError('DOCX 文件损坏或缺少正文内容。') from None

    if not body_found or not raw_elements:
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
                'leaf_heading': _parent_clause_heading(section_stack),
                'clause': current_clause,
                'is_heading': False,
                'is_clause_start': False,
                'is_table': True,
            })
            continue

        first_line = text.splitlines()[0]
        top_chapter = _leading_top_chapter(section_stack.get(1))
        is_heading, level, sec_title, h_clause = _is_heading_line(
            first_line, style_level=elem['style_level'], current_top_chapter=top_chapter,
        )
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
                'leaf_heading': _parent_clause_heading(section_stack),
                'clause': current_clause,
                'is_heading': True,
                'is_clause_start': bool(h_clause),
                'is_table': False,
                'style_level': elem['style_level'],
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
            'leaf_heading': _parent_clause_heading(section_stack),
            'clause': current_clause,
            'is_heading': False,
            'is_clause_start': is_clause_start,
            'is_table': False,
            'style_level': elem['style_level'],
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
            return _parse_pdf_local(data, max_chars=self.chunk_max_chars, overlap=self.chunk_overlap_chars,
                                    timeout_seconds=self.timeout)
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
