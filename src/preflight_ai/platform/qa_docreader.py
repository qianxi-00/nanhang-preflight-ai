from collections import Counter
from io import BytesIO
import re
from threading import Lock
from time import monotonic
from xml.etree import ElementTree as ET
from xml.parsers import expat
from zipfile import BadZipFile, ZipFile

import pymupdf

from preflight_ai.platform.qa_provider import TemporaryError

# MuPDF's underlying C fz_context is not thread-safe across concurrent worker threads.
_PYMUPDF_LOCK = Lock()


class ParseError(ValueError):
    pass


class ReaderUnavailable(ParseError, TemporaryError):
    """The parser service was unreachable, overloaded or too slow. The same request may succeed later."""


_HEADING = re.compile(r'^ {0,3}(#{1,6})\s+(\S.*)')
_FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})([^\r\n]*)')
_BOUNDARY = re.compile(r'\n|(?:[。！？!?；;][”’"」』》）)\]]*)|\.(?=\s|$)')
_SENTENCE_SPLIT_RE = re.compile(r'(?:[。！？!?；;][”’"」』》）)\]]*|\.(?=\s|$)|\n)+')
_MD_TABLE_SEP = re.compile(r'^\|?[ \t]*:?-{3,}:?[ \t]*(?:\|[ \t]*:?-{3,}:?[ \t]*)+\|?$')
_DEFAULT_CHUNK_MAX_CHARS = 600
_DEFAULT_CHUNK_OVERLAP_CHARS = 80

# Streaming XML parsing keeps peak memory <20 MB even for large documents; enforce strict zip-bomb & depth bounds.
_DOCX_XML_MAX_BYTES = 128 * 1024 * 1024
_DOCX_AUX_XML_MAX_BYTES = 16 * 1024 * 1024
_DOCX_TOTAL_MAX_BYTES = 256 * 1024 * 1024
_DOCX_MAX_ENTRIES = 10_000
_DOCX_XML_MAX_RATIO = 200
_DOCX_STREAM_CHUNK = 65536
_DOCX_MAX_XML_DEPTH = 128
_DOCX_MAX_GRID_SPAN = 64
_DOCX_MAX_EXTRACTED_CHARS = 16_000_000
_DOCX_MAX_TABLE_ROWS = 20_000
_DOCX_MAX_TABLE_CELLS = 100_000
_XML_DTD_ERROR = 'XML 文档包含不允许的 DTD/实体声明'
_PDF_MAX_PAGES = 2000
_PDF_DEFAULT_TIMEOUT = 120.0
_MIN_PDF_TEXT_CHARS = 20

_SCANNED_PDF_ERROR = '该 PDF 为扫描件或无可提取纯文本正文，请上传可复制文本版 PDF 或 DOCX 文档。'
_LEGACY_DOC_ERROR = '暂不支持无外部解析服务时的老式 .doc 格式，请转换为 .docx 后重新上传。'

_W_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
_MC_NS = 'http://schemas.openxmlformats.org/markup-compatibility/2006'
_W_TAG = f'{{{_W_NS}}}'
_MC_FALLBACK = f'{{{_MC_NS}}}Fallback'

_BARE_PAGE_NUM = re.compile(
    r'^(?:[-—–·•]\s*)?(?:'
    r'\d{1,4}'
    r'|第\s*\d{1,4}\s*页(?:\s*[/／]\s*共?\s*\d{1,4}\s*页)?'
    r'|\d{1,4}\s*[/／]\s*\d{1,4}'
    r'|[A-Za-z0-9]{1,3}(?:\.\d{1,3})?[-—–]\d{1,4}'
    r'|[Pp]\.?\s*\d{1,4}'
    r'|[Pp]age\s*\d{1,4}(?:\s*(?:of|[/／])\s*\d{1,4})?'
    r')(?:\s*[-—–·•])?$'
)
_BARE_NUM_PREFIX = re.compile(r'^(?:\d{1,3}(?:\.\d{1,3}){0,4}|[（(]\d{1,2}[）)])$')
_CHAPTER_HEADING = re.compile(
    r'^(第\s*[0-9一二三四五六七八九十百千]+\s*[章节篇部])(?:([\s、.．:：]+)(.+)|([\u3400-\u9fff（(【《].+))?$'
)
_CONTINUATION_TABLE_LABEL_RE = re.compile(
    r'^(?:续\s*[上前]?\s*表[\s\dA-Za-z.\-—–:：]*'
    r'|(?:表\s*[\dA-Za-z.\-]+\s*)?[（(]\s*续(?:\s*表|\s*\d+)?\s*[）)]'
    r'|.{0,28}[（(]\s*续\s*[）)]\s*[:：]?'
    r'|(?:table\s*[\dA-Za-z.\-]+\s*)?\(?\s*cont(?:inued|\.)\s*\)?)$',
    re.IGNORECASE,
)
_DATA_NUM_VALUE_RE = re.compile(r'(?:^|[\s≤≥<>±~～(（])\d+(?:\.\d+)?')
_APPENDIX_HEADING = re.compile(r'^(附\s*[录件]\s*[A-Za-z0-9一二三四五六七八九十]+)(?:[\s、.．:：]+(.+))?$')
_NUMBERED_HEADING = re.compile(
    r'^(\d{1,3}(?:\.\d{1,3}){0,3})(?!\.\d)(?:(\s+|[、.．]\s*)|(?=[\u3400-\u9fff（(【《]))(\S.*)$'
)
_CN_TOP_HEADING = re.compile(r'^([一二三四五六七八九十百]+[、.．])\s*(\S.*)$')
_CN_SUB_HEADING = re.compile(r'^([（(][一二三四五六七八九十]+[）)])\s*(\S.*)$')
_CLAUSE_PREFIX = re.compile(
    r'^(\d{1,3}(?:\.\d{1,3}){1,4})(?!\.\d)(?:\s+|[、.．:：]\s*|(?=[\u3400-\u9fff（(【《])|$)'
)
_CN_ARTICLE_CLAUSE = re.compile(r'^(第[一二三四五六七八九十百千0-9]+条)(?:\s|$|[：:、，,])')
_LIST_START = re.compile(
    r'^(?:[（(]\d{1,2}[）)]|\d{1,2}(?:[、）)]|[.)](?!\d))|[a-zA-Z][.)）]\s*|[•·▪●■◆\-]\s+|n\s+\S'
    r'|第\s*[0-9一二三四五六七八九十百千]+\s*[章节条])'
)
_SUBITEM_BOUNDARY_RE = re.compile(r'^(?:[（(]\d{1,2}[）)]|\d{1,2}(?:[、）)]|[.)](?!\d))|[a-zA-Z][.)）])\s*')
_FIGURE_CALLOUT_RE = re.compile(r'(?:按键|开关|指示灯|灯|手柄|喇叭|话筒|面板|按钮|TEST|RESET|SWITCH|PTT|HORN|---)', re.IGNORECASE)
_WORD_HEADING_STYLE = re.compile(r'^(?:heading\s*|标题\s*)([1-6])$', re.IGNORECASE)
_PROSE_OBLIGATION_RE = re.compile(r'(?:须|应|应当|必须|严禁|不得|可以|按|经|进行)')
_TERMINAL_PUNCT = set('。！？；：.!?;:')
_CLOSING_WRAP = set('”’"」』》）)]】')
_HEADING_FORBIDDEN_PUNCT = re.compile(r'[。！？；!?]|\.(?:\s|$)')
_CJK_RANGE_RE = re.compile(r'[\u3400-\u9fff\u3000-\u303f\uff00-\uffef]')
_UNESCAPED_PIPE_RE = re.compile(r'(?<!\\)\|')
_DIGIT_RUN_RE = re.compile(r'\d+')
_CN_DIGITS = '零一二三四五六七八九'
_CIRCLED_NUMS = '①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳'


def _is_md_table_sep(line: str) -> bool:
    return bool(_MD_TABLE_SEP.match(line.strip()))


def _forbid_xml_dtd(*_args, **_kwargs) -> None:
    raise ParseError(_XML_DTD_ERROR)


class _SafeXMLParser:
    """Stdlib expat-backed ElementTree parser rejecting DTD/entity declarations and excessive nesting."""

    def __init__(self, *, max_depth: int = _DOCX_MAX_XML_DEPTH, encoding: str | None = None) -> None:
        self._max_depth = max_depth
        self._depth = 0
        self.target = ET.TreeBuilder()
        parser = expat.ParserCreate(encoding, '}')
        self.parser = parser
        self._names: dict[str, str] = {}
        parser.StartDoctypeDeclHandler = _forbid_xml_dtd
        parser.EntityDeclHandler = _forbid_xml_dtd
        parser.UnparsedEntityDeclHandler = _forbid_xml_dtd
        parser.ExternalEntityRefHandler = _forbid_xml_dtd
        parser.StartElementHandler = self._start
        parser.EndElementHandler = self._end
        parser.CharacterDataHandler = self.target.data
        parser.buffer_text = True
        parser.ordered_attributes = True

    def _fixname(self, key: str) -> str:
        name = self._names.get(key)
        if name is None:
            name = '{' + key if '}' in key else key
            self._names[key] = name
        return name

    def _start(self, tag: str, attr_list: list[str]) -> ET.Element:
        self._depth += 1
        if self._depth > self._max_depth:
            raise ParseError('DOCX 正文 XML 嵌套层级过深，无法解析。')
        fixname = self._fixname
        attrib: dict[str, str] = {}
        if attr_list:
            for i in range(0, len(attr_list), 2):
                attrib[fixname(attr_list[i])] = attr_list[i + 1]
        return self.target.start(fixname(tag), attrib)

    def _end(self, tag: str) -> ET.Element:
        self._depth = max(0, self._depth - 1)
        return self.target.end(self._fixname(tag))

    def _setevents(self, events_queue: list[tuple[str, ET.Element]], events_to_report: tuple[str, ...]) -> None:
        append = events_queue.append
        for event_name in events_to_report:
            if event_name == 'start':
                def _on_start(tag, attr_list, _append=append, _start=self._start):
                    _append(('start', _start(tag, attr_list)))
                self.parser.StartElementHandler = _on_start
            elif event_name == 'end':
                def _on_end(tag, _append=append, _end=self._end):
                    _append(('end', _end(tag)))
                self.parser.EndElementHandler = _on_end
            else:
                raise ValueError(f'unsupported XML event: {event_name!r}')

    def feed(self, data: bytes | str) -> None:
        try:
            self.parser.Parse(data, False)
        except expat.ExpatError as exc:
            err = ET.ParseError(str(exc))
            err.code = exc.code
            err.position = (exc.lineno, exc.offset)
            raise err from None

    def close(self) -> ET.Element:
        try:
            self.parser.Parse(b'', True)
        except expat.ExpatError as exc:
            err = ET.ParseError(str(exc))
            err.code = exc.code
            err.position = (exc.lineno, exc.offset)
            raise err from None
        return self.target.close()


def safe_xml_fromstring(data: bytes | str, *, max_depth: int = _DOCX_MAX_XML_DEPTH) -> ET.Element:
    """Parse XML bytes/string safely, rejecting DOCTYPE, entity declarations, and excessive nesting."""
    parser = _SafeXMLParser(max_depth=max_depth)
    parser.feed(data)
    return parser.close()


def safe_xml_iterparse(source, events: tuple[str, ...] = ('end',), *, max_depth: int = _DOCX_MAX_XML_DEPTH):
    """Stream-parse XML safely, rejecting DOCTYPE, entity declarations, and excessive nesting."""
    events_queue: list[tuple[str, ET.Element]] = []
    parser = _SafeXMLParser(max_depth=max_depth)
    parser._setevents(events_queue, tuple(events))
    while True:
        chunk = source.read(16 * 1024)
        if not chunk:
            break
        parser.feed(chunk)
        if events_queue:
            batch = list(events_queue)
            events_queue.clear()
            yield from batch
    parser.close()
    if events_queue:
        batch = list(events_queue)
        events_queue.clear()
        yield from batch


class _DocxBudget:
    """Cumulative logical extraction limits preventing vMerge/gridSpan/table decompression bombs."""

    __slots__ = ('extracted_chars', 'table_rows', 'table_cells')

    def __init__(self) -> None:
        self.extracted_chars = 0
        self.table_rows = 0
        self.table_cells = 0

    def add_chars(self, count: int) -> None:
        if count <= 0:
            return
        self.extracted_chars += count
        if self.extracted_chars > _DOCX_MAX_EXTRACTED_CHARS:
            raise ParseError('DOCX 正文字符数超过上限，请拆分后上传。')

    def add_table_row(self) -> None:
        self.table_rows += 1
        if self.table_rows > _DOCX_MAX_TABLE_ROWS:
            raise ParseError('DOCX 表格行数超过上限，请拆分后上传。')

    def add_table_cells(self, count: int) -> None:
        if count <= 0:
            return
        self.table_cells += count
        if self.table_cells > _DOCX_MAX_TABLE_CELLS:
            raise ParseError('DOCX 表格单元格数超过上限，请拆分后上传。')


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
    has_section_stack: bool = False,
) -> tuple[bool, int | None, str | None, str | None]:
    """Return (is_heading, level, section_title, clause_id)."""
    s = line.strip()
    if not s or len(s) > 75:
        return False, None, None, None
    if _HEADING_FORBIDDEN_PUNCT.search(s):
        return False, None, None, None

    if m := _CHAPTER_HEADING.match(s):
        label = re.sub(r'\s+', '', m[1])
        has_sep = bool(m[2])
        rest = (m[3] if has_sep else m[4]) or ''
        rest = rest.strip()
        if rest and not has_sep and style_level is None:
            if len(rest) > 20 or rest[0] in '的中内所为已将对是由按及与和或并' or _PROSE_OBLIGATION_RE.search(rest):
                return False, None, None, None
        title = f'{label} {rest}' if rest else label
        level = 1 if ('章' in label or '篇' in label or '部' in label) else 2
        if style_level is not None:
            level = style_level
        return True, level, title, None

    if m := _APPENDIX_HEADING.match(s):
        label = re.sub(r'\s+', '', m[1])
        rest = m[2].strip() if m[2] and m[2].strip() else ''
        title = f'{label} {rest}' if rest else label
        return True, (style_level if style_level is not None else 1), title, None

    if m := _NUMBERED_HEADING.match(s):
        num, sep, rest = m[1], m[2] or '', m[3].strip()
        has_dot = '.' in num
        # Without explicit separator (e.g. "3天内"), only dotted clause numbers like "3.2.1危险源" qualify.
        if not has_dot and not sep:
            pass
        else:
            has_trailing_colon = rest.endswith(('：', ':'))
            rest_body = rest.rstrip(':：').strip()
            if rest_body and len(rest_body) <= 55:
                dot_depth = num.count('.')
                # 4-level numbered items without explicit Word heading style are usually body clauses unless short/colon-ended.
                if dot_depth >= 3 and style_level is None and not has_trailing_colon:
                    if len(rest_body) > 22 or _PROSE_OBLIGATION_RE.search(rest_body):
                        return False, None, None, None
                if not has_dot and style_level is None:
                    # Never let an unstyled bare single-number line clear an existing section_stack,
                    # except when advancing sequentially to the next top-level chapter (e.g. "1 总则" -> "2 客舱职责").
                    if has_section_stack or current_top_chapter is not None:
                        is_next_chapter = (
                            current_top_chapter is not None
                            and int(num) == current_top_chapter + 1
                            and not sep.startswith('、')
                        )
                        if not is_next_chapter:
                            return False, None, None, None
                    if _FIGURE_CALLOUT_RE.search(rest_body):
                        return False, None, None, None
                    if len(rest_body) > 28 and _PROSE_OBLIGATION_RE.search(rest_body):
                        return False, None, None, None
                level = style_level if style_level is not None else (dot_depth + 1)
                clause = num if has_dot else None
                return True, level, f'{num} {rest}', clause

    if m := _CN_TOP_HEADING.match(s):
        rest = m[2].strip()
        rest_body = rest.rstrip(':：').strip()
        if rest_body and len(s) <= 48 and (
            style_level is not None
            or rest.endswith(('：', ':'))
            or (len(rest_body) <= 24 and not _PROSE_OBLIGATION_RE.search(rest_body))
        ):
            return True, (style_level if style_level is not None else 2), f'{m[1]}{rest}', None

    if m := _CN_SUB_HEADING.match(s):
        rest = m[2].strip()
        rest_body = rest.rstrip(':：').strip()
        if rest_body and len(s) <= 48 and (
            style_level is not None
            or (len(rest_body) <= 20 and not _PROSE_OBLIGATION_RE.search(rest_body))
        ):
            return True, (style_level if style_level is not None else 3), f'{m[1]}{rest}', None

    if style_level is not None and len(s) <= 60:
        clause_m = _CLAUSE_PREFIX.match(s)
        return True, style_level, s, (clause_m[1] if clause_m else None)

    return False, None, None, None


def _leading_top_chapter(title: str | None) -> int | None:
    if not title:
        return None
    m = re.match(r'^(\d{1,3})(?:\b|\.)', title.strip())
    return int(m[1]) if m else None


def _detect_clause(line: str) -> str | None:
    s = line.strip()
    if m := _CLAUSE_PREFIX.match(s):
        return m[1]
    if m := _CN_ARTICLE_CLAUSE.match(s):
        return m[1]
    return None


def _detect_clauses_in_text(text: str) -> list[str]:
    found: list[str] = []
    for raw in text.splitlines():
        clause = _detect_clause(raw)
        if clause:
            found.append(clause)
    return found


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


def _emit_text_pieces(
    chunks,
    block,
    base_line,
    fmt,
    section,
    *,
    max_chars,
    overlap,
    default_clause: str | None = None,
):
    prev_low = 0
    line_acc = base_line
    active_clause = default_clause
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
        piece_clauses = _detect_clauses_in_text(quote)
        if piece_clauses:
            active_clause = piece_clauses[-1]
            clause_str = _format_clause_range(piece_clauses)
        else:
            clause_str = active_clause
        if clause_str:
            locator['clause'] = clause_str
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
        if i + 1 < n and '|' in value and _is_md_table_sep(section_lines[i + 1]):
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


def decode_text_bytes(data: bytes) -> str:
    """Decode TXT/MD bytes as UTF-8 (with optional BOM), falling back to GB18030 for legacy Chinese files."""
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        return data.decode('gb18030')


def _text_chunks(data, fmt, *, max_chars=_DEFAULT_CHUNK_MAX_CHARS, overlap=_DEFAULT_CHUNK_OVERLAP_CHARS):
    text = decode_text_bytes(data)
    if '\0' in text:
        raise ParseError('原件包含无效文本。')
    lines = text.splitlines(keepends=True)
    # Each entry: (start_line_idx, section_path, heading_clause)
    sections: list[tuple[int, str | None, str | None]] = [(0, None, None)]
    if fmt == 'md':
        fence = None
        md_stack: dict[int, str] = {}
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
                lvl = len(match[1])
                heading_text = match[2].strip()
                for k in list(md_stack):
                    if k >= lvl:
                        del md_stack[k]
                md_stack[lvl] = heading_text
                sec_path = _format_section(md_stack)
                h_clause = _detect_clause(heading_text) or _nearest_stack_clause(md_stack)
                if line == 0:
                    sections[0] = (line, sec_path, h_clause)
                else:
                    sections.append((line, sec_path, h_clause))
    elif fmt == 'txt':
        txt_stack: dict[int, str] = {}
        for line, value in enumerate(lines):
            stripped = _clean_line(value)
            if not stripped:
                continue
            top_chapter = _leading_top_chapter(txt_stack.get(1))
            is_heading, level, sec_title, h_clause = _is_heading_line(
                stripped, current_top_chapter=top_chapter, has_section_stack=bool(txt_stack),
            )
            if is_heading and level is not None and sec_title:
                for k in list(txt_stack):
                    if k >= level:
                        del txt_stack[k]
                txt_stack[level] = sec_title
                sec_path = _format_section(txt_stack)
                eff_clause = h_clause or _nearest_stack_clause(txt_stack)
                if line == 0:
                    sections[0] = (line, sec_path, eff_clause)
                else:
                    sections.append((line, sec_path, eff_clause))

    # Coalesce consecutive heading-only sections in MD/TXT so nested headings never emit orphan heading-only chunks.
    coalesced: list[tuple[int, int, str | None, str | None]] = []
    pending_start: int | None = None
    pending_chars = 0
    pending_clause: str | None = None
    for idx_sec, ((line, section, heading_clause), (end_line, _, _)) in enumerate(
        zip(sections, sections[1:] + [(len(lines), None, None)])
    ):
        section_lines = lines[line:end_line]
        non_empty = [ln for ln in section_lines if ln.strip()]
        is_heading_only = section is not None and len(non_empty) == 1
        has_next = idx_sec + 1 < len(sections)
        if is_heading_only and has_next and (pending_chars + len(non_empty[0]) <= max_chars // 2):
            if pending_start is None:
                pending_start = line
            pending_chars += sum(len(ln) for ln in section_lines)
            if heading_clause:
                pending_clause = heading_clause
            continue
        start_idx = pending_start if pending_start is not None else line
        eff_clause = heading_clause or pending_clause
        coalesced.append((start_idx, end_line, section, eff_clause))
        pending_start = None
        pending_chars = 0
        pending_clause = None
    if pending_start is not None:
        _, last_sec, last_cl = sections[-1]
        coalesced.append((pending_start, len(lines), last_sec, last_cl or pending_clause))

    chunks = []
    for line, end_line, section, heading_clause in coalesced:
        section_lines = lines[line:end_line]
        block = ''.join(section_lines).rstrip('\r\n')
        if fmt != 'md' or len(block) <= max_chars:
            _emit_text_pieces(
                chunks, block, line, fmt, section,
                max_chars=max_chars, overlap=overlap, default_clause=heading_clause,
            )
            continue

        segments = _split_md_section_segments(section_lines)
        if not any(is_table for _, _, is_table in segments):
            _emit_text_pieces(
                chunks, block, line, fmt, section,
                max_chars=max_chars, overlap=overlap, default_clause=heading_clause,
            )
            continue

        idx = 0
        while idx < len(segments):
            seg_start, seg_end, is_table = segments[idx]
            if not is_table:
                prose_block = ''.join(section_lines[seg_start:seg_end]).rstrip('\r\n')
                prose_stripped = prose_block.strip()
                # Merge leading section heading(s) into the first table chunk when they fit max_chars.
                if (seg_start == 0 and section is not None and prose_stripped
                        and all(_HEADING.match(ln) for ln in prose_stripped.splitlines() if ln.strip())
                        and idx + 1 < len(segments) and segments[idx + 1][2]):
                    t_start, t_end, _ = segments[idx + 1]
                    t_block = ''.join(section_lines[t_start:t_end]).rstrip('\r\n')
                    t_spans = _split_markdown_table_spans(t_block, max_chars=max_chars, overlap=overlap)
                    if t_spans and len(prose_stripped) + 1 + len(t_spans[0][0]) > max_chars:
                        lead_budget = max_chars - len(prose_stripped) - 1
                        if lead_budget >= max(100, max_chars // 4):
                            t_spans = _split_markdown_table_spans(
                                t_block, max_chars=max_chars, overlap=overlap, first_max_chars=lead_budget,
                            )
                    if t_spans and len(prose_stripped) + 1 + len(t_spans[0][0]) <= max_chars:
                        for piece_idx, (piece, off_start, off_end) in enumerate(t_spans):
                            quote = f'{prose_stripped}\n{piece}' if piece_idx == 0 else piece
                            start = (line + seg_start + 1) if piece_idx == 0 else (line + t_start + off_start + 1)
                            end = line + t_start + off_end + 1
                            locator = {'format': fmt, 'start_line': start, 'end_line': max(start, end)}
                            if section:
                                locator['section'] = section
                            if heading_clause:
                                locator['clause'] = heading_clause
                            chunks.append({'quote': quote, 'locator': locator})
                        idx += 2
                        continue
                _emit_text_pieces(
                    chunks, prose_block, line + seg_start, fmt, section,
                    max_chars=max_chars, overlap=overlap, default_clause=heading_clause,
                )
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
                if heading_clause:
                    locator['clause'] = heading_clause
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


def _last_sentence_overlap(text: str, max_len: int) -> str:
    """Return the final complete sentence of `text` if it fits within `max_len`."""
    if max_len <= 0 or not text:
        return ''
    units = [u.strip() for u in _split_sentences(text) if u.strip()]
    if not units:
        return ''
    last = units[-1]
    if len(last) <= max_len:
        return last
    return ''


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
        if eff_overlap > 0:
            for prev_unit in reversed(buf):
                cand_ov = [prev_unit] + ov
                cand_ov_len = len(''.join(cand_ov).strip())
                if cand_ov_len > eff_overlap:
                    break
                if len(''.join(cand_ov + [unit]).strip()) > cap:
                    break
                ov = cand_ov
            if not ov and len(buf) > 1:
                last_unit = buf[-1]
                last_len = len(last_unit.strip())
                if last_len <= min(eff_overlap * 2, cap // 2) and len(''.join([last_unit, unit]).strip()) <= cap:
                    ov = [last_unit]
        buf = ov
        buf_has_new = False

    if buf and buf_has_new:
        piece = ''.join(buf).strip()
        if piece:
            parts.append(piece)
    return parts


def _parse_md_row_cells(row: str) -> list[str] | None:
    stripped = row.strip()
    if '|' not in stripped:
        return None
    parts = _UNESCAPED_PIPE_RE.split(stripped)
    if stripped.startswith('|') and parts:
        parts = parts[1:]
    if stripped.endswith('|') and parts:
        parts = parts[:-1]
    if not parts:
        return None
    return [p.strip() for p in parts]


def _format_md_row(cells: list[str]) -> str:
    return '| ' + ' | '.join(cells) + ' |'


def _split_oversized_table_row(row: str, col_count: int, budget: int, overlap: int) -> list[str]:
    """Split an oversized Markdown pipe row cleanly by cell boundaries without dropping non-empty cells or exceeding budget."""
    cells = _parse_md_row_cells(row)
    if not cells or col_count < 1:
        return _semantic_split(row, max_chars=budget, overlap=overlap, target=budget)

    if len(cells) < col_count:
        cells = cells + [''] * (col_count - len(cells))
    elif len(cells) > col_count:
        cells = cells[:col_count - 1] + [' '.join(cells[col_count - 1:])]

    formatted_full = _format_md_row(cells)
    if len(formatted_full) <= budget:
        return [formatted_full]

    # Minimum overhead for '| ' + ' | '.join(['']*col_count) + ' |' = 3 * col_count + 1.
    pipe_overhead = 3 * col_count + 1
    avail_total = budget - pipe_overhead
    if avail_total <= 8:
        return _semantic_split(row, max_chars=budget, overlap=overlap, target=budget)

    # Fast path: only one column is verbose and all other columns fit comfortably alongside it.
    longest_idx = max(range(col_count), key=lambda i: len(cells[i]))
    other_cells = [
        (c if i != longest_idx else '')
        for i, c in enumerate(cells)
    ]
    other_len = sum(len(c) for c in other_cells)
    single_cell_budget = avail_total - other_len
    min_single_budget = max(8, min(24, avail_total // 2))
    if single_cell_budget >= min_single_budget and single_cell_budget >= avail_total // 2:
        cell_overlap = min(overlap, max(0, single_cell_budget // 4))
        sub_texts = _semantic_split(
            cells[longest_idx], max_chars=single_cell_budget, overlap=cell_overlap, target=single_cell_budget,
        ) or ['']
        out_rows: list[str] = []
        for sub in sub_texts:
            row_cells = list(other_cells)
            row_cells[longest_idx] = sub
            out_rows.append(_format_md_row(row_cells))
        return out_rows

    # Multi-column path: preserve col 0 as a compact anchor label and emit EVERY non-empty column without loss.
    max_label = min(len(cells[0]), 32, max(0, min(avail_total // 3, avail_total - 8))) if col_count >= 2 else 0
    base_label = cells[0][:max_label] if (col_count >= 2 and cells[0] and max_label > 0) else ''
    has_other_non_empty = any(bool(cells[j]) for j in range(1, col_count))
    col0_covered_by_anchor = bool(base_label) and base_label == cells[0] and has_other_non_empty

    out_rows = []
    pending_row = [base_label] + [''] * (col_count - 1) if col_count >= 2 else ['']
    pending_has_content = False

    def flush_pending() -> None:
        nonlocal pending_row, pending_has_content
        if pending_has_content:
            out_rows.append(_format_md_row(pending_row))
            pending_row = [base_label] + [''] * (col_count - 1) if col_count >= 2 else ['']
            pending_has_content = False

    for i in range(col_count):
        val = cells[i]
        if not val:
            continue
        if i == 0:
            if col0_covered_by_anchor:
                continue
            cell_budget = avail_total
            cell_overlap = min(overlap, max(0, cell_budget // 4))
            sub_texts = _semantic_split(val, max_chars=cell_budget, overlap=cell_overlap, target=cell_budget) or ['']
            for sub in sub_texts:
                row_cells = [''] * col_count
                row_cells[0] = sub
                out_rows.append(_format_md_row(row_cells))
            continue

        cand = list(pending_row)
        cand[i] = val
        if len(_format_md_row(cand)) <= budget:
            pending_row = cand
            pending_has_content = True
            continue

        flush_pending()
        solo = [base_label] + [''] * (col_count - 1)
        solo[i] = val
        if len(_format_md_row(solo)) <= budget:
            pending_row = solo
            pending_has_content = True
            continue

        cell_budget = avail_total - len(base_label)
        cell_overlap = min(overlap, max(0, cell_budget // 4))
        sub_texts = _semantic_split(val, max_chars=cell_budget, overlap=cell_overlap, target=cell_budget) or ['']
        for sub in sub_texts:
            row_cells = [base_label] + [''] * (col_count - 1)
            row_cells[i] = sub
            out_rows.append(_format_md_row(row_cells))

    flush_pending()
    return out_rows or [_format_md_row([''] * col_count)]


def _split_markdown_table_spans(table_text: str, *, max_chars: int = _DEFAULT_CHUNK_MAX_CHARS,
                                overlap: int = _DEFAULT_CHUNK_OVERLAP_CHARS,
                                target: int | None = None,
                                hard_max: int | None = None,
                                first_max_chars: int | None = None) -> list[tuple[str, int, int]]:
    cap = hard_max if hard_max is not None else max_chars
    first_cap = min(cap, first_max_chars) if first_max_chars is not None else cap
    numbered = [(idx, line) for idx, line in enumerate(table_text.splitlines()) if line.strip()]
    if not numbered:
        return []
    lines = [line for _, line in numbered]
    first_idx, last_idx = numbered[0][0], numbered[-1][0]
    normalized = '\n'.join(lines)
    if len(normalized) <= first_cap:
        return [(normalized, first_idx, last_idx)]

    has_header = len(lines) >= 2 and _is_md_table_sep(lines[1])
    header = lines[:2] if has_header else []
    body = numbered[len(header):]
    if not body:
        return [(piece, first_idx, last_idx)
                for piece in _semantic_split(normalized, max_chars=cap, overlap=overlap, target=target)]

    header_cells = _parse_md_row_cells(header[0]) if header else None
    col_count = len(header_cells) if header_cells else 0
    header_text = '\n'.join(header)
    eff_target = min(cap, max(1, int(cap * 0.78))) if target is None else min(cap, max(1, target))
    min_flush_len = min(eff_target // 2, max(1, int(cap * 0.25)))
    if header_text and len(header_text) + 1 >= first_cap - 20:
        return [(piece, first_idx, last_idx)
                for piece in _semantic_split(normalized, max_chars=cap, overlap=overlap, target=eff_target)]

    chunks: list[tuple[str, int, int]] = []
    buf = list(header)
    buf_indices: list[int] = []
    buf_len = len(header_text)
    includes_header_span = has_header

    def active_cap() -> int:
        return first_cap if not chunks else cap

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
        cur_cap = active_cap()
        if header_text and len(header_text) + 1 + len(row) > cur_cap:
            if len(buf) > len(header):
                flush_buf()
                cur_cap = active_cap()
            row_prefix = header_text + '\n'
            row_budget = cur_cap - len(row_prefix)
            row_overlap = min(overlap, max(0, row_budget // 4))
            sub_rows = _split_oversized_table_row(row, col_count, row_budget, row_overlap)
            for sub in sub_rows:
                start_off = first_idx if includes_header_span else row_idx
                chunks.append((row_prefix + sub, start_off, row_idx))
                includes_header_span = False
            continue
        if not header_text and len(row) > cur_cap:
            if buf:
                flush_buf()
                cur_cap = active_cap()
            inferred_cols = len(_parse_md_row_cells(row) or ())
            sub_rows = (
                _split_oversized_table_row(row, inferred_cols, cur_cap, overlap)
                if inferred_cols >= 2
                else _semantic_split(row, max_chars=cur_cap, overlap=overlap, target=min(cur_cap, eff_target))
            )
            for sub in sub_rows:
                chunks.append((sub, row_idx, row_idx))
            continue

        needed = (1 if buf else 0) + len(row)
        if len(buf) > len(header):
            cur_target = min(cur_cap, eff_target)
            if buf_len + needed > cur_cap or (buf_len + needed > cur_target and buf_len >= min_flush_len):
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
    # Retain full 3-4 level civil-aviation chapter hierarchy up to 180 chars.
    kept = ordered[-4:]
    while len(kept) > 1 and len(' / '.join(kept)) > 180:
        kept = kept[1:]
    title = ' / '.join(kept)
    if len(title) > 180:
        title = kept[-1][:180]
    return title.strip() or None


def _parent_clause_heading(stack: dict[int, str]) -> str | None:
    """Return the deepest section heading above subitem bullets, for context-preserving continuation headers."""
    for lvl in sorted(stack, reverse=True):
        title = (stack[lvl] or '').strip()
        if title and not _SUBITEM_BOUNDARY_RE.match(title) and len(title) <= 60:
            return title
    return None


def _nearest_stack_clause(stack: dict[int, str]) -> str | None:
    """Return the deepest ancestor clause identifier currently in `stack` (inherits across unnumbered subheadings)."""
    for lvl in sorted(stack, reverse=True):
        clause = _detect_clause(stack[lvl] or '')
        if clause:
            return clause
    return None


def _format_clause_range(clauses: list[str]) -> str | None:
    """Preserve all unique clause identifiers in a chunk (comma-separated, never range-collapsing middle clauses)."""
    unique = list(dict.fromkeys(c.strip() for c in clauses if c and c.strip()))
    if not unique:
        return None
    out: list[str] = []
    total = 0
    for item in unique:
        needed = len(item) + (1 if out else 0)
        if out and total + needed > 200:
            break
        out.append(item)
        total += needed
    return ','.join(out) if out else unique[0]


_SHORT_FRAGMENT_CHARS = 80
_ANCHOR_TITLE_MAX_LEN = 75


def _unit_text(unit: dict) -> str:
    parts = (
        [b['text'] for b in unit.get('leading_blocks', [])]
        + [b['text'] for b in unit['blocks']]
        + [b['text'] for b in unit.get('trailing_blocks', [])]
    )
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
        extra_all = (
            extra_unit.get('leading_blocks', [])
            + extra_unit['blocks']
            + extra_unit.get('trailing_blocks', [])
        )
        combined_leading = (
            extra_all + target_unit.get('leading_blocks', [])
            if prepend
            else target_unit.get('leading_blocks', [])
        )
        trailing = (
            target_unit.get('trailing_blocks', [])
            if prepend
            else target_unit.get('trailing_blocks', []) + extra_all
        )
        return {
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

    extra_all = extra_unit.get('leading_blocks', []) + extra_unit['blocks'] + extra_unit.get('trailing_blocks', [])
    target_all = target_unit.get('leading_blocks', []) + target_unit['blocks'] + target_unit.get('trailing_blocks', [])
    merged_blocks = (extra_all + target_all) if prepend else (target_all + extra_all)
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
            can_prepend_to_table = nxt['is_table'] and cur_len <= max(100, max_chars // 3)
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


def _unit_leaf_heading(unit: dict) -> str | None:
    for b in unit.get('blocks', []):
        if b.get('leaf_heading'):
            return b['leaf_heading']
    for b in unit.get('leading_blocks', []):
        if b.get('leaf_heading'):
            return b['leaf_heading']
    return None


def _split_oversized_prose_unit(unit: dict, *, max_chars: int, overlap: int, target: int) -> list[str]:
    """Split an oversized prose clause on subitem/paragraph boundaries with continuation overlap or anchor."""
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
    else:
        parent_heading = _unit_leaf_heading(unit)
        if parent_heading and len(parent_heading) <= max_chars // 4:
            anchor_title = parent_heading

    has_subitems = any(_SUBITEM_BOUNDARY_RE.match(ln) for ln in content_lines)
    groups = _group_subitem_lines(content_lines) if has_subitems else content_lines
    if len(groups) <= 1 and not anchor_title:
        return _semantic_split(full_text, max_chars=max_chars, overlap=overlap, target=target)

    first_prefix_lines = list(leading_headings) if leading_headings else (
        [anchor_title] if (anchor_title and not leading_headings and content_lines is not lines) else []
    )
    if first_prefix_lines and len('\n'.join(first_prefix_lines)) > int(max_chars * 0.4):
        return _semantic_split(full_text, max_chars=max_chars, overlap=overlap, target=target)

    pieces: list[str] = []
    buf: list[str] = list(first_prefix_lines)
    buf_has_body = False
    last_body_text = ''

    def flush_piece(next_grp: str | None = None) -> None:
        nonlocal buf, buf_has_body, last_body_text
        if not buf or not buf_has_body:
            return
        text = '\n'.join(buf).strip()
        if text:
            pieces.append(text)
            last_body_text = text
        next_is_list = bool(next_grp and (_SUBITEM_BOUNDARY_RE.match(next_grp) or _LIST_START.match(next_grp)))
        new_buf: list[str] = []
        if anchor_title and (next_is_list or has_subitems or not overlap):
            new_buf.append(anchor_title)
        elif not next_is_list and overlap > 0 and last_body_text:
            # Non-list prose continuation: retain 1 trailing sentence overlap (or fall back to parent heading anchor).
            ov_cap = min(max(overlap, 80), max_chars // 3)
            tail_sent = _last_sentence_overlap(last_body_text, ov_cap)
            if tail_sent and (next_grp is None or len(tail_sent) + 1 + len(next_grp) <= max_chars):
                new_buf.append(tail_sent)
            elif anchor_title and (next_grp is None or len(anchor_title) + 1 + len(next_grp) <= max_chars):
                new_buf.append(anchor_title)
        elif anchor_title:
            new_buf.append(anchor_title)
        buf = new_buf
        buf_has_body = False

    for grp in groups:
        cur_text = '\n'.join(buf)
        projected = len(cur_text) + (1 if cur_text else 0) + len(grp)
        if buf_has_body and (projected > max_chars or (projected > target and len(cur_text) >= int(max_chars * 0.45))):
            flush_piece(next_grp=grp)

        prefix_str = '\n'.join(buf)
        avail = max_chars - (len(prefix_str) + 1 if prefix_str else 0)
        if len(grp) <= avail:
            buf.append(grp)
            buf_has_body = True
            continue

        if not buf_has_body and buf:
            combined_first = prefix_str + '\n' + grp
            sub_target = min(max_chars, target)
            sub_pieces = _semantic_split(combined_first, max_chars=max_chars, overlap=overlap, target=sub_target)
            for s_idx, sub in enumerate(sub_pieces):
                if s_idx > 0 and anchor_title and not sub.startswith(anchor_title) and len(anchor_title) + 1 + len(sub) <= max_chars:
                    if _SUBITEM_BOUNDARY_RE.match(sub):
                        sub = f'{anchor_title}\n{sub}'
                pieces.append(sub)
                last_body_text = sub
            buf = [anchor_title] if (anchor_title and has_subitems) else []
            buf_has_body = False
            continue

        if buf_has_body:
            flush_piece(next_grp=grp)
            prefix_str = '\n'.join(buf)
            avail = max_chars - (len(prefix_str) + 1 if prefix_str else 0)

        sub_budget = max(80, avail)
        sub_target = min(sub_budget, max(60, int(sub_budget * 0.85)))
        sub_overlap = min(overlap, max(0, sub_budget // 4))
        for sub in _semantic_split(grp, max_chars=sub_budget, overlap=sub_overlap, target=sub_target):
            piece_head = anchor_title if (anchor_title and not sub.startswith(anchor_title)) else ''
            combined = f'{piece_head}\n{sub}' if (piece_head and len(piece_head) + 1 + len(sub) <= max_chars) else sub
            pieces.append(combined)
            last_body_text = combined
        buf = [anchor_title] if (anchor_title and has_subitems) else []
        buf_has_body = False

    if buf_has_body:
        flush_piece()

    return pieces or _semantic_split(full_text, max_chars=max_chars, overlap=overlap, target=target)


def _split_table_unit_into_pieces(unit: dict, *, max_chars: int, overlap: int, target: int) -> list[str]:
    table_text = unit['blocks'][0]['text'].strip()
    leading = '\n'.join(b['text'].strip() for b in unit.get('leading_blocks', []) if b.get('text', '').strip()).strip()
    trailing = '\n'.join(b['text'].strip() for b in unit.get('trailing_blocks', []) if b.get('text', '').strip()).strip()

    min_table_budget = max(100, max_chars // 4)
    raw_pieces = _split_markdown_table(table_text, max_chars=max_chars, overlap=overlap, target=target)
    if leading and raw_pieces:
        if len(leading) + 1 + len(raw_pieces[0]) <= max_chars:
            raw_pieces[0] = f'{leading}\n{raw_pieces[0]}'
        else:
            budget = max_chars - len(leading) - 1
            if budget >= min_table_budget:
                lines = [ln for ln in table_text.splitlines() if ln.strip()]
                has_hdr = len(lines) >= 2 and _is_md_table_sep(lines[1])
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
                    raw_pieces = _semantic_split(leading, max_chars=max_chars, overlap=overlap, target=target) + raw_pieces
            else:
                raw_pieces = _semantic_split(leading, max_chars=max_chars, overlap=overlap, target=target) + raw_pieces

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
        u_anchor = _unit_leaf_heading(unit)
        u_len = len(u_text)

        if u_len > max_chars:
            if unit['is_table'] and buf_units and not buf_has_body:
                for bu in reversed(buf_units):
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


# ── PDF structured extraction helpers ────────────────────────────────────────


def _generalize_margin_text(text: str) -> str:
    """Normalize whitespace and replace digit runs with '#' so running headers with changing numbers match."""
    cleaned = _clean_line(text)
    if not cleaned:
        return ''
    return _DIGIT_RUN_RE.sub('#', cleaned)


def _table_margin_signature(rows: list[list[str]]) -> str:
    flat = ' '.join(cell for row in rows for cell in row if cell)
    return _generalize_margin_text(flat)


def _format_table_rows_markdown(rows: list[list[str]]) -> str:
    if not rows:
        return ''
    col_count = max(len(r) for r in rows)
    normalized = [[_escape_md_cell(r[i]) if i < len(r) else '' for i in range(col_count)] for r in rows]
    md_lines = [
        '| ' + ' | '.join(normalized[0]) + ' |',
        '| ' + ' | '.join(['---'] * col_count) + ' |',
    ]
    for r in normalized[1:]:
        if any(cell for cell in r):
            md_lines.append('| ' + ' | '.join(r) + ' |')
    return '\n'.join(md_lines)


def _looks_like_data_row(row: list[str], prev_header: list[str]) -> bool:
    """True when `row` looks like a continuation data row rather than a repeated column header."""
    if not row or not prev_header or len(row) != len(prev_header):
        return False
    norm_row = [_clean_line(c) for c in row]
    norm_hdr = [_clean_line(c) for c in prev_header]
    if norm_row == norm_hdr:
        return False
    # If the previous header itself looks like long sentences, avoid false inheritance.
    if any(len(h) > 28 or any(ch in h for ch in '。！？') for h in norm_hdr):
        return False
    # Strong data signals: leading sequence/clause/code, long prose cell, sentence punctuation, or numeric content.
    first = norm_row[0]
    if re.match(r'^(?:\d+(?:\.\d+)*|[（(]\d+[）)]|[A-Za-z]-?\d+)$', first):
        return True
    if any(len(c) > 20 for c in norm_row):
        return True
    if any(any(ch in c for ch in '。；！？，,') for c in norm_row):
        return True
    if any(_DATA_NUM_VALUE_RE.search(c) for c in norm_row) and not any(_DATA_NUM_VALUE_RE.search(h) for h in norm_hdr):
        return True
    return False


def _is_continuation_table_label(text: str) -> bool:
    s = _clean_line(text)
    return bool(s and len(s) <= 40 and '\n' not in text.strip() and _CONTINUATION_TABLE_LABEL_RE.match(s))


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


def _extract_pdf_tables(page) -> list[tuple[float, float, float, float, list[list[str]]]]:
    """Detect structured tables on a PyMuPDF page and return their compacted 2D cell grids."""
    if not _page_may_have_table(page):
        return []
    try:
        finder = page.find_tables()
        tables = getattr(finder, 'tables', None) or []
    except Exception:
        return []

    extracted: list[tuple[float, float, float, float, list[list[str]]]] = []
    for tbl in tables:
        try:
            bbox = tbl.bbox
            raw_rows = tbl.extract()
        except Exception:
            continue
        if not bbox or len(bbox) != 4 or not raw_rows:
            continue
        cleaned_rows: list[list[str]] = []
        for row in raw_rows:
            if not row:
                continue
            cells = [_repair_inline_wraps(str(c or '')) for c in row]
            if any(cells):
                cleaned_rows.append(cells)
        if not cleaned_rows:
            continue
        cols = max(len(r) for r in cleaned_rows)
        if cols < 2:
            continue
        normalized = [[r[i] if i < len(r) else '' for i in range(cols)] for r in cleaned_rows]
        # Drop phantom all-empty columns introduced by double/broken PDF grid rulings.
        active_cols = [c for c in range(cols) if any(r[c] for r in normalized)]
        if len(active_cols) < 2:
            continue
        compact = [[r[c] for c in active_cols] for r in normalized]
        extracted.append((float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]), compact))
    return extracted


def _block_covered_by_tables(x0: float, y0: float, x1: float, y1: float,
                             table_boxes: list[tuple[float, float, float, float, object]]) -> bool:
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


def _order_pdf_items_reading_order(
    items: list[tuple[float, float, float, float, str, bool, int]],
    *,
    page_width: float,
    page_height: float,
) -> list[tuple[float, float, float, float, str, bool, int]]:
    """Order page items top-to-bottom, detecting basic two-column layouts cleanly."""
    if len(items) < 4 or page_width <= 0:
        return sorted(items, key=lambda it: (round(it[1], 1), round(it[0], 1)))

    mid = page_width * 0.5
    band_pad = page_width * 0.03
    left_items = [it for it in items if not it[5] and it[2] <= mid + band_pad]
    right_items = [it for it in items if not it[5] and it[0] >= mid - band_pad]
    if len(left_items) < 2 or len(right_items) < 2:
        return sorted(items, key=lambda it: (round(it[1], 1), round(it[0], 1)))

    left_min_y = min(it[1] for it in left_items)
    left_max_y = max(it[3] for it in left_items)
    right_min_y = min(it[1] for it in right_items)
    right_max_y = max(it[3] for it in right_items)
    overlap_y = min(left_max_y, right_max_y) - max(left_min_y, right_min_y)
    if overlap_y < max(40.0, page_height * 0.12):
        return sorted(items, key=lambda it: (round(it[1], 1), round(it[0], 1)))

    # Avoid splitting borderless 2-column key-value tables (short y-aligned left labels paired with right values).
    y_paired = sum(
        1 for li in left_items
        if any(abs(li[1] - ri[1]) <= 8.0 for ri in right_items)
    )
    if y_paired / len(left_items) >= 0.7:
        avg_left_len = sum(len(li[4].strip()) for li in left_items) / len(left_items)
        all_left_short_labels = all(
            '\n' not in li[4].strip()
            and len(li[4].strip()) <= 14
            and not li[4].rstrip().endswith(('。', '！', '？', '.', '!', '?'))
            for li in left_items
        )
        if avg_left_len <= 12 and all_left_short_labels:
            return sorted(items, key=lambda it: (round(it[1], 1), round(it[0], 1)))

    # Partition by full-width barriers (items crossing the center gutter).
    def classify(it: tuple[float, float, float, float, str, bool, int]) -> str:
        x0, _, x1, _, _, is_tbl, _ = it
        if is_tbl and x0 < mid - band_pad and x1 > mid + band_pad:
            return 'full'
        if x1 <= mid + band_pad:
            return 'left'
        if x0 >= mid - band_pad:
            return 'right'
        return 'full'

    ordered_by_y = sorted(items, key=lambda it: (round(it[1], 1), round(it[0], 1)))
    result: list[tuple[float, float, float, float, str, bool, int]] = []
    cur_left: list[tuple[float, float, float, float, str, bool, int]] = []
    cur_right: list[tuple[float, float, float, float, str, bool, int]] = []

    def flush_columns() -> None:
        if cur_left:
            cur_left.sort(key=lambda it: (round(it[1], 1), round(it[0], 1)))
            result.extend(cur_left)
            cur_left.clear()
        if cur_right:
            cur_right.sort(key=lambda it: (round(it[1], 1), round(it[0], 1)))
            result.extend(cur_right)
            cur_right.clear()

    for it in ordered_by_y:
        kind = classify(it)
        if kind == 'full':
            flush_columns()
            result.append(it)
        elif kind == 'left':
            cur_left.append(it)
        else:
            cur_right.append(it)
    flush_columns()
    return result


def _merge_wrapped_pdf_prose(
    items: list[tuple[float, float, float, float, str, bool, int]],
) -> list[tuple[float, float, float, float, str, bool, int]]:
    """Stitch wrapped prose blocks using true vertical gap (y0 - prev_y1) <= line_gap."""
    merged: list[tuple[float, float, float, float, str, bool, int]] = []
    for x0, y0, x1, y1, text, is_tbl, raw_lines in items:
        if merged and not is_tbl:
            prev_x0, prev_y0, prev_x1, prev_y1, prev_text, prev_tbl, prev_raw_lines = merged[-1]
            if not prev_tbl:
                prev_lines = prev_text.splitlines()
                cur_lines = text.splitlines()
                prev_h = max(0.0, prev_y1 - prev_y0)
                est_line_h = (
                    max(8.0, min(28.0, prev_h / max(prev_raw_lines, len(prev_lines), 1)))
                    if prev_h > 0 else 14.0
                )
                line_gap = max(18.0, est_line_h * 1.8)
                v_gap = y0 - prev_y1
                if (prev_lines and cur_lines
                        and abs(x0 - prev_x0) <= 75.0
                        and -4.0 <= v_gap <= line_gap
                        and _should_merge_wrapped(prev_lines[-1], cur_lines[0], min_prev_len=14)):
                    stitched = _join_wrapped(prev_lines[-1], cur_lines[0])
                    new_lines = prev_lines[:-1] + [stitched] + cur_lines[1:]
                    merged[-1] = (
                        prev_x0, prev_y0, max(prev_x1, x1), max(prev_y1, y1),
                        '\n'.join(new_lines), False, prev_raw_lines + max(raw_lines, 1),
                    )
                    continue
        merged.append((x0, y0, x1, y1, text, is_tbl, max(raw_lines, 1)))
    return merged


def _parse_pdf_local(data: bytes, *, max_chars: int = _DEFAULT_CHUNK_MAX_CHARS,
                     overlap: int = _DEFAULT_CHUNK_OVERLAP_CHARS,
                     max_pages: int = _PDF_MAX_PAGES,
                     timeout_seconds: float | None = _PDF_DEFAULT_TIMEOUT) -> list[dict]:
    raw_pages: list[tuple[
        int, float, float,
        list[tuple[float, float, float, float, str]],
        list[tuple[float, float, float, float, list[list[str]]]],
    ]] = []
    total_non_ws = 0
    with _PYMUPDF_LOCK:
        try:
            doc = pymupdf.open(stream=data, filetype='pdf')
        except Exception:
            raise ParseError('PDF 文件损坏或无法读取。') from None

        deadline = (monotonic() + timeout_seconds) if (timeout_seconds is not None and timeout_seconds > 0) else None
        try:
            if len(doc) > max_pages:
                raise ParseError(f'PDF 页数超过上限（{max_pages} 页），请拆分文档后上传。')
            for idx, page in enumerate(doc):
                if deadline is not None and monotonic() > deadline:
                    raise ParseError('PDF 解析超时，请拆分文档后上传。')
                width = float(page.rect.width) if page.rect and page.rect.width else 595.0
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
                raw_pages.append((idx + 1, width, height, page_blocks, table_items))
        finally:
            doc.close()

    if total_non_ws < _MIN_PDF_TEXT_CHARS:
        raise ParseError(_SCANNED_PDF_ERROR)

    num_pages = len(raw_pages)
    # Detect repeated running headers/footers (both text lines and bordered header/footer tables) with digit generalization.
    margin_line_pages: Counter[str] = Counter()
    margin_table_pages: Counter[str] = Counter()
    if num_pages >= 2:
        for _, _, height, page_blocks, table_items in raw_pages:
            seen_lines: set[str] = set()
            for _, y0, _, y1, text in page_blocks:
                if (y1 <= height * 0.12) or (y0 >= height * 0.88):
                    for raw_line in text.splitlines():
                        sig = _generalize_margin_text(raw_line)
                        if sig and len(sig) <= 80:
                            seen_lines.add(sig)
            for sig in seen_lines:
                margin_line_pages[sig] += 1

            seen_tables: set[str] = set()
            for _, ty0, _, ty1, rows in table_items:
                if (ty1 <= height * 0.12) or (ty0 >= height * 0.88):
                    sig = _table_margin_signature(rows)
                    if sig:
                        seen_tables.add(sig)
            for sig in seen_tables:
                margin_table_pages[sig] += 1

    # Support odd/even alternating running headers on >=4-page PDFs as well as every-page headers on >=3-page PDFs.
    line_min_pages = 3 if num_pages == 3 else max(2, int(num_pages * 0.4))
    repeated_margin_lines = (
        {sig for sig, count in margin_line_pages.items() if count >= line_min_pages}
        if num_pages >= 3
        else set()
    )
    table_min_pages = max(2, int(num_pages * 0.4))
    repeated_margin_tables = (
        {sig for sig, count in margin_table_pages.items() if count >= table_min_pages}
        if num_pages >= 2
        else set()
    )

    section_stack: dict[int, str] = {}
    current_clause: str | None = None
    structural_blocks: list[dict] = []
    remaining_non_ws = 0
    prev_page_trailing_header: list[str] | None = None
    prev_page_table_near_bottom = False

    for page_num, width, height, page_blocks, table_items in raw_pages:
        # Keep all_table_boxes for coverage filtering so dropped bordered header tables never leak back as prose.
        kept_tables: list[tuple[float, float, float, float, list[list[str]]]] = []
        for tx0, ty0, tx1, ty1, rows in table_items:
            in_margin = (ty1 <= height * 0.12) or (ty0 >= height * 0.88)
            if in_margin and _table_margin_signature(rows) in repeated_margin_tables:
                continue
            kept_tables.append((tx0, ty0, tx1, ty1, rows))

        cleaned_prose: list[tuple[float, float, float, float, str, bool, int]] = []
        for x0, y0, x1, y1, text in page_blocks:
            if _block_covered_by_tables(x0, y0, x1, y1, table_items):
                continue
            in_top_margin = y1 <= height * 0.12
            in_bottom_margin = y0 >= height * 0.88
            in_margin = in_top_margin or in_bottom_margin
            lines = [_clean_line(ln) for ln in text.splitlines()]
            kept: list[str] = []
            for ln in lines:
                if not ln:
                    continue
                if in_margin and _generalize_margin_text(ln) in repeated_margin_lines:
                    continue
                if in_margin and _BARE_PAGE_NUM.match(ln):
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
                cleaned_prose.append((x0, y0, x1, y1, block_text, False, len(kept)))

        # Combine prose + raw table placeholders to establish reading order & detect cross-page continuation tables.
        raw_page_entries: list[tuple[float, float, float, float, str, bool, int]] = list(cleaned_prose)
        table_placeholder_map: dict[str, list[list[str]]] = {}
        for t_idx, (tx0, ty0, tx1, ty1, rows) in enumerate(kept_tables):
            key = f'__TBL_{t_idx}__'
            table_placeholder_map[key] = rows
            raw_page_entries.append((tx0, ty0, tx1, ty1, key, True, 1))

        ordered_items = _order_pdf_items_reading_order(
            raw_page_entries,
            page_width=width,
            page_height=height,
        )
        ordered_items = _merge_wrapped_pdf_prose(ordered_items)

        # Drop isolated bare page numbers at the very start/end of a multi-page PDF page.
        if num_pages >= 2:
            while ordered_items and not ordered_items[0][5] and _BARE_PAGE_NUM.match(ordered_items[0][4]):
                ordered_items.pop(0)
            while ordered_items and not ordered_items[-1][5] and _BARE_PAGE_NUM.match(ordered_items[-1][4]):
                ordered_items.pop()

        # Render tables (inheriting header from previous page's trailing table when a headerless continuation starts page).
        rendered_items: list[tuple[str, bool, list[str] | None, float]] = []
        for idx_on_page, (_, ty0, _, ty1, text, is_tbl, _) in enumerate(ordered_items):
            if not is_tbl:
                rendered_items.append((text, False, None, ty1))
                continue
            rows = table_placeholder_map[text]
            has_cont_label = (
                idx_on_page == 1
                and not ordered_items[0][5]
                and _is_continuation_table_label(ordered_items[0][4])
            )
            is_continuation = False
            if prev_page_trailing_header is not None and len(rows[0]) == len(prev_page_trailing_header):
                if has_cont_label:
                    norm_first = [_clean_line(c) for c in rows[0]]
                    norm_prev_hdr = [_clean_line(c) for c in prev_page_trailing_header]
                    is_continuation = norm_first != norm_prev_hdr
                elif (
                    idx_on_page == 0
                    and prev_page_table_near_bottom
                    and ty0 <= height * 0.35
                    and _looks_like_data_row(rows[0], prev_page_trailing_header)
                ):
                    is_continuation = True
            if is_continuation:
                rows = [list(prev_page_trailing_header), *rows]
            elif len(rows) < 2:
                # Standalone 1-row box is not a data table; fall back to plain prose so callout boxes are never lost.
                box_text = ' '.join(cell for row in rows for cell in row if cell).strip()
                if box_text:
                    rendered_items.append((box_text, False, None, ty1))
                continue
            md_tbl = _format_table_rows_markdown(rows)
            if md_tbl and md_tbl.count('\n') >= 2:
                rendered_items.append((md_tbl, True, list(rows[0]), ty1))
            else:
                box_text = ' '.join(cell for row in rows for cell in row if cell).strip()
                if box_text:
                    rendered_items.append((box_text, False, None, ty1))

        if rendered_items and rendered_items[-1][1]:
            prev_page_trailing_header = rendered_items[-1][2]
            prev_page_table_near_bottom = rendered_items[-1][3] >= height * 0.60
        else:
            prev_page_trailing_header = None
            prev_page_table_near_bottom = False

        for text, is_tbl, _, _ in rendered_items:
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
            is_heading, level, sec_title, h_clause = _is_heading_line(
                first_line, current_top_chapter=top_chapter, has_section_stack=bool(section_stack),
            )
            if is_heading and level is not None and sec_title:
                for lvl in list(section_stack):
                    if lvl >= level:
                        del section_stack[lvl]
                section_stack[level] = sec_title
                current_clause = h_clause or _nearest_stack_clause(section_stack)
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


# ── DOCX ZIP safety, styles, numbering, and table extraction ─────────────────


def _effective_compress_size(compress_size: int, archive_size: int | None) -> int:
    raw_compress = max(int(compress_size or 0), 0)
    if archive_size is not None:
        raw_compress = min(raw_compress, max(int(archive_size), 0))
    return raw_compress


def check_docx_archive(zf: ZipFile, *, max_total_bytes: int = _DOCX_TOTAL_MAX_BYTES,
                       max_entries: int = _DOCX_MAX_ENTRIES,
                       max_ratio: int = _DOCX_XML_MAX_RATIO,
                       archive_size: int | None = None) -> None:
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
        eff_compress = _effective_compress_size(item.compress_size, archive_size)
        if eff_compress > 0 and item.file_size / eff_compress > max_ratio:
            raise ParseError('DOCX 正文过大或压缩异常，请拆分后上传。')


class _BoundedZipStream:
    """Streaming file wrapper that enforces actual decompressed byte count and compression ratio."""

    def __init__(self, stream, *, compress_size: int, max_bytes: int, max_ratio: int,
                 archive_size: int | None = None):
        self._stream = stream
        self._compress_size = max(_effective_compress_size(compress_size, archive_size), 1)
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
        if self.bytes_read > 65536 and self.bytes_read / self._compress_size > self._max_ratio:
            raise ParseError('DOCX 正文过大或压缩异常，请拆分后上传。')
        return chunk


def read_zip_member_bounded(zf: ZipFile, name: str, *, max_bytes: int = _DOCX_XML_MAX_BYTES,
                            max_ratio: int = _DOCX_XML_MAX_RATIO,
                            archive_size: int | None = None) -> bytes:
    """Read a ZIP member with header + actual streaming byte and ratio enforcement."""
    info = zf.getinfo(name)
    eff_compress = _effective_compress_size(info.compress_size, archive_size)
    if info.file_size > max_bytes or (eff_compress > 0 and info.file_size / eff_compress > max_ratio):
        raise ParseError('DOCX 正文过大或压缩异常，请拆分后上传。')
    buf = bytearray()
    with zf.open(info) as raw_stream:
        bounded = _BoundedZipStream(raw_stream, compress_size=info.compress_size,
                                    max_bytes=max_bytes, max_ratio=max_ratio,
                                    archive_size=archive_size)
        while True:
            chunk = bounded.read(_DOCX_STREAM_CHUNK)
            if not chunk:
                break
            buf.extend(chunk)
    return bytes(buf)


def _format_alpha(n: int, *, upper: bool = False) -> str:
    if n <= 0:
        return str(n)
    chars: list[str] = []
    base = ord('A') if upper else ord('a')
    val = n
    while val > 0:
        val -= 1
        chars.append(chr(base + (val % 26)))
        val //= 26
    return ''.join(reversed(chars))


def _format_roman(n: int, *, upper: bool = False) -> str:
    if n <= 0 or n >= 4000:
        return str(n)
    table = (
        (1000, 'M'), (900, 'CM'), (500, 'D'), (400, 'CD'),
        (100, 'C'), (90, 'XC'), (50, 'L'), (40, 'XL'),
        (10, 'X'), (9, 'IX'), (5, 'V'), (4, 'IV'), (1, 'I'),
    )
    out: list[str] = []
    rem = n
    for value, sym in table:
        while rem >= value:
            out.append(sym)
            rem -= value
    res = ''.join(out)
    return res if upper else res.lower()


def _format_chinese_num(n: int) -> str:
    if n <= 0 or n >= 1000:
        return str(n)
    if n < 10:
        return _CN_DIGITS[n]
    if n < 20:
        return '十' + ('' if n == 10 else _CN_DIGITS[n % 10])
    if n < 100:
        tens, ones = divmod(n, 10)
        return _CN_DIGITS[tens] + '十' + ('' if ones == 0 else _CN_DIGITS[ones])
    hundreds, rem = divmod(n, 100)
    if rem == 0:
        return _CN_DIGITS[hundreds] + '百'
    if rem < 10:
        return _CN_DIGITS[hundreds] + '百零' + _CN_DIGITS[rem]
    tens, ones = divmod(rem, 10)
    return _CN_DIGITS[hundreds] + '百' + _CN_DIGITS[tens] + '十' + ('' if ones == 0 else _CN_DIGITS[ones])


def _format_num_value(n: int, num_fmt: str) -> str:
    fmt = (num_fmt or 'decimal').strip()
    if fmt == 'decimal':
        return str(n)
    if fmt == 'decimalZero':
        return f'{n:02d}'
    if fmt == 'lowerLetter':
        return _format_alpha(n, upper=False)
    if fmt == 'upperLetter':
        return _format_alpha(n, upper=True)
    if fmt == 'lowerRoman':
        return _format_roman(n, upper=False)
    if fmt == 'upperRoman':
        return _format_roman(n, upper=True)
    if fmt in ('chineseCounting', 'chineseCountingThousand', 'taiwaneseCounting', 'ideographDigital', 'ideographTraditional'):
        return _format_chinese_num(n)
    if fmt == 'decimalEnclosedCircle' and 1 <= n <= len(_CIRCLED_NUMS):
        return _CIRCLED_NUMS[n - 1]
    return str(n)


def _parse_docx_styles(zf: ZipFile, *, archive_size: int | None = None) -> tuple[dict[str, int], dict[str, tuple[str, int]]]:
    """Parse word/styles.xml for paragraph styleId -> (outline heading level, inherited numPr)."""
    if 'word/styles.xml' not in zf.namelist():
        return {}, {}
    try:
        raw = read_zip_member_bounded(zf, 'word/styles.xml', max_bytes=_DOCX_AUX_XML_MAX_BYTES, archive_size=archive_size)
        root = safe_xml_fromstring(raw)
    except (ET.ParseError, KeyError, OSError):
        return {}, {}

    direct_levels: dict[str, int] = {}
    direct_num_pr: dict[str, tuple[str | None, int | None]] = {}
    based_on: dict[str, str] = {}

    for st in root.findall(f'{_W_TAG}style'):
        if st.attrib.get(f'{_W_TAG}type', 'paragraph') != 'paragraph':
            continue
        style_id = (st.attrib.get(f'{_W_TAG}styleId') or '').strip()
        if not style_id:
            continue

        base_el = st.find(f'{_W_TAG}basedOn')
        if base_el is not None:
            parent_id = (base_el.attrib.get(f'{_W_TAG}val') or '').strip()
            if parent_id:
                based_on[style_id] = parent_id

        lvl: int | None = None
        ppr = st.find(f'{_W_TAG}pPr')
        if ppr is not None:
            outline = ppr.find(f'{_W_TAG}outlineLvl')
            if outline is not None:
                raw_lvl = (outline.attrib.get(f'{_W_TAG}val') or '').strip()
                if raw_lvl.isdigit() and 0 <= int(raw_lvl) <= 5:
                    lvl = int(raw_lvl) + 1
            num_pr = ppr.find(f'{_W_TAG}numPr')
            if num_pr is not None:
                num_id_el = num_pr.find(f'{_W_TAG}numId')
                ilvl_el = num_pr.find(f'{_W_TAG}ilvl')
                num_id = (num_id_el.attrib.get(f'{_W_TAG}val') or '').strip() if num_id_el is not None else ''
                ilvl_raw = (ilvl_el.attrib.get(f'{_W_TAG}val') or '').strip() if ilvl_el is not None else ''
                ilvl_val = int(ilvl_raw) if ilvl_raw.isdigit() else None
                if num_id or ilvl_val is not None:
                    direct_num_pr[style_id] = (num_id or None, ilvl_val)

        if lvl is None:
            name_el = st.find(f'{_W_TAG}name')
            name_val = (name_el.attrib.get(f'{_W_TAG}val') or '').strip() if name_el is not None else ''
            for candidate in (name_val, style_id):
                if m := _WORD_HEADING_STYLE.match(candidate):
                    lvl = int(m[1])
                    break

        if lvl is not None:
            direct_levels[style_id] = lvl

    def resolve_level(sid: str) -> int | None:
        seen: set[str] = set()
        cur: str | None = sid
        while cur and cur not in seen:
            seen.add(cur)
            if cur in direct_levels:
                return direct_levels[cur]
            cur = based_on.get(cur)
        return None

    def resolve_num_pr(sid: str) -> tuple[str, int] | None:
        seen: set[str] = set()
        cur: str | None = sid
        found_num_id: str | None = None
        found_ilvl: int | None = None
        while cur and cur not in seen:
            seen.add(cur)
            if cur in direct_num_pr:
                nid, lv = direct_num_pr[cur]
                if found_num_id is None and nid is not None:
                    found_num_id = nid
                if found_ilvl is None and lv is not None:
                    found_ilvl = lv
                if found_num_id is not None and found_ilvl is not None:
                    break
            cur = based_on.get(cur)
        if found_num_id is None:
            return None
        return (found_num_id, found_ilvl if found_ilvl is not None else 0)

    all_ids = set(direct_levels) | set(direct_num_pr) | set(based_on)
    resolved_levels = {sid: lv for sid in all_ids if (lv := resolve_level(sid)) is not None}
    resolved_num_pr = {sid: np_val for sid in all_ids if (np_val := resolve_num_pr(sid)) is not None}
    return resolved_levels, resolved_num_pr


def _parse_docx_numbering(zf: ZipFile, *, archive_size: int | None = None) -> dict[str, dict[int, dict]]:
    """Parse word/numbering.xml into numId -> {ilvl: {start, numFmt, lvlText, lvlRestart}}."""
    if 'word/numbering.xml' not in zf.namelist():
        return {}
    try:
        raw = read_zip_member_bounded(zf, 'word/numbering.xml', max_bytes=_DOCX_AUX_XML_MAX_BYTES, archive_size=archive_size)
        root = safe_xml_fromstring(raw)
    except (ET.ParseError, KeyError, OSError):
        return {}

    def _parse_lvl_el(lvl_el: ET.Element, ilvl: int) -> dict:
        start_el = lvl_el.find(f'{_W_TAG}start')
        start_raw = (start_el.attrib.get(f'{_W_TAG}val') or '1').strip() if start_el is not None else '1'
        start_val = int(start_raw) if start_raw.lstrip('-').isdigit() else 1
        fmt_el = lvl_el.find(f'{_W_TAG}numFmt')
        num_fmt = (fmt_el.attrib.get(f'{_W_TAG}val') or 'decimal').strip() if fmt_el is not None else 'decimal'
        txt_el = lvl_el.find(f'{_W_TAG}lvlText')
        lvl_text = txt_el.attrib.get(f'{_W_TAG}val', f'%{ilvl + 1}.') if txt_el is not None else f'%{ilvl + 1}.'
        restart_el = lvl_el.find(f'{_W_TAG}lvlRestart')
        restart_raw = (restart_el.attrib.get(f'{_W_TAG}val') or '').strip() if restart_el is not None else ''
        lvl_restart = int(restart_raw) if restart_raw.isdigit() else None
        return {
            'start': start_val,
            'numFmt': num_fmt,
            'lvlText': lvl_text,
            'lvlRestart': lvl_restart,
        }

    abstract_defs: dict[str, dict[int, dict]] = {}
    for abs_el in root.findall(f'{_W_TAG}abstractNum'):
        abs_id = (abs_el.attrib.get(f'{_W_TAG}abstractNumId') or '').strip()
        if not abs_id:
            continue
        levels: dict[int, dict] = {}
        for lvl_el in abs_el.findall(f'{_W_TAG}lvl'):
            ilvl_raw = (lvl_el.attrib.get(f'{_W_TAG}ilvl') or '').strip()
            if not ilvl_raw.isdigit():
                continue
            ilvl = int(ilvl_raw)
            levels[ilvl] = _parse_lvl_el(lvl_el, ilvl)
        abstract_defs[abs_id] = levels

    num_defs: dict[str, dict[int, dict]] = {}
    for num_el in root.findall(f'{_W_TAG}num'):
        num_id = (num_el.attrib.get(f'{_W_TAG}numId') or '').strip()
        abs_ref = num_el.find(f'{_W_TAG}abstractNumId')
        if not num_id or abs_ref is None:
            continue
        abs_id = (abs_ref.attrib.get(f'{_W_TAG}val') or '').strip()
        base_levels = abstract_defs.get(abs_id)
        if not base_levels:
            continue
        merged_levels = {k: dict(v) for k, v in base_levels.items()}
        for ov_el in num_el.findall(f'{_W_TAG}lvlOverride'):
            ilvl_raw = (ov_el.attrib.get(f'{_W_TAG}ilvl') or '').strip()
            if not ilvl_raw.isdigit():
                continue
            ilvl = int(ilvl_raw)
            lvl_ov = ov_el.find(f'{_W_TAG}lvl')
            if lvl_ov is not None:
                merged_levels[ilvl] = _parse_lvl_el(lvl_ov, ilvl)
            start_ov = ov_el.find(f'{_W_TAG}startOverride')
            if start_ov is not None:
                val_raw = (start_ov.attrib.get(f'{_W_TAG}val') or '').strip()
                if val_raw.lstrip('-').isdigit():
                    entry = merged_levels.setdefault(
                        ilvl, {'start': 1, 'numFmt': 'decimal', 'lvlText': f'%{ilvl + 1}.', 'lvlRestart': None},
                    )
                    entry['start'] = int(val_raw)
        num_defs[num_id] = merged_levels
    return num_defs


class _DocxNumberingTracker:
    """Tracks Word automatic list/clause numbering counters across paragraphs in document order."""

    def __init__(self, num_defs: dict[str, dict[int, dict]]):
        self._defs = num_defs
        self._counters: dict[str, dict[int, int]] = {}

    def next_label(self, num_id: str, ilvl: int) -> tuple[str | None, bool]:
        """Advance counters for `(num_id, ilvl)` and return `(rendered_prefix, is_list_item)`."""
        if not num_id or num_id == '0':
            return None, False
        levels = self._defs.get(num_id)
        if not levels:
            return None, True
        lvl_def = levels.get(ilvl)
        if not lvl_def:
            return None, True
        num_fmt = lvl_def['numFmt']
        if num_fmt == 'none':
            return None, False
        if num_fmt == 'bullet':
            return None, True

        state = self._counters.setdefault(num_id, {})
        if ilvl in state:
            state[ilvl] += 1
        else:
            state[ilvl] = lvl_def['start']
        # Reset deeper levels whose lvlRestart permits restart (default restarts on any shallower increment).
        for deeper in list(state):
            if deeper > ilvl:
                d_def = levels.get(deeper, {})
                restart_at = d_def.get('lvlRestart')
                if restart_at == 0:
                    continue
                if restart_at is None or ilvl + 1 <= restart_at:
                    del state[deeper]

        def _repl(match: re.Match) -> str:
            ref_ilvl = int(match[1]) - 1
            ref_def = levels.get(ref_ilvl, {'start': 1, 'numFmt': 'decimal'})
            val = state.get(ref_ilvl, ref_def['start'])
            return _format_num_value(val, ref_def['numFmt'])

        raw_tpl = lvl_def.get('lvlText', '')
        rendered = re.sub(r'%([1-9])', _repl, raw_tpl).strip()
        if not rendered:
            return None, True
        return rendered, True


def _extract_docx_paragraph(
    p_el: ET.Element,
    *,
    _depth: int = 0,
    style_levels: dict[str, int] | None = None,
    style_num_pr: dict[str, tuple[str, int]] | None = None,
    numbering: _DocxNumberingTracker | None = None,
) -> tuple[str, int | None, bool]:
    """Extract cleaned text, heading level, and list-item flag from `<w:p>`, restoring Word numbering."""
    if _depth > _DOCX_MAX_XML_DEPTH:
        raise ParseError('DOCX 正文 XML 嵌套层级过深，无法解析。')
    style_level: int | None = None
    num_ref: tuple[str, int] | None = None
    ppr = p_el.find(f'{_W_TAG}pPr')
    if ppr is not None:
        pstyle = ppr.find(f'{_W_TAG}pStyle')
        style_id = (pstyle.attrib.get(f'{_W_TAG}val') or '').strip() if pstyle is not None else ''
        if style_id:
            if style_levels and style_id in style_levels:
                style_level = style_levels[style_id]
            elif m := _WORD_HEADING_STYLE.match(style_id):
                style_level = int(m[1])
            if style_num_pr and style_id in style_num_pr:
                num_ref = style_num_pr[style_id]
        if style_level is None:
            outline = ppr.find(f'{_W_TAG}outlineLvl')
            if outline is not None:
                raw_lvl = (outline.attrib.get(f'{_W_TAG}val') or '').strip()
                if raw_lvl.isdigit() and 0 <= int(raw_lvl) <= 5:
                    style_level = int(raw_lvl) + 1
        num_pr = ppr.find(f'{_W_TAG}numPr')
        if num_pr is not None:
            num_id_el = num_pr.find(f'{_W_TAG}numId')
            ilvl_el = num_pr.find(f'{_W_TAG}ilvl')
            num_id = (num_id_el.attrib.get(f'{_W_TAG}val') or '').strip() if num_id_el is not None else ''
            ilvl_raw = (ilvl_el.attrib.get(f'{_W_TAG}val') or '').strip() if ilvl_el is not None else ''
            ilvl_val = int(ilvl_raw) if ilvl_raw.isdigit() else None
            if num_id:
                base_ilvl = num_ref[1] if num_ref is not None else 0
                num_ref = (num_id, ilvl_val if ilvl_val is not None else base_ilvl)
            elif ilvl_val is not None and num_ref is not None:
                num_ref = (num_ref[0], ilvl_val)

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
    is_list_item = False
    if text and num_ref is not None and numbering is not None:
        prefix, is_list_item = numbering.next_label(num_ref[0], num_ref[1])
        if prefix and not text.startswith(prefix):
            sep = '' if prefix.endswith(('、', '）', '：', ':')) else ' '
            text = f'{prefix}{sep}{text}'
    return text, style_level, is_list_item


def _escape_md_cell(text: str) -> str:
    return text.replace('|', '\\|').replace('\n', ' ').strip()


def _extract_docx_nested_table_lines(
    tbl_el: ET.Element,
    *,
    _depth: int = 0,
    style_levels: dict[str, int] | None = None,
    style_num_pr: dict[str, tuple[str, int]] | None = None,
    numbering_defs: dict[str, dict[int, dict]] | None = None,
    _budget: _DocxBudget | None = None,
) -> list[str]:
    if _depth > _DOCX_MAX_XML_DEPTH:
        raise ParseError('DOCX 正文 XML 嵌套层级过深，无法解析。')
    lines: list[str] = []
    nested_chars = 0
    for tr in tbl_el.findall(f'{_W_TAG}tr'):
        if _budget is not None:
            _budget.add_table_row()
        nested_cells: list[str] = []
        for tc in tr.findall(f'{_W_TAG}tc'):
            if _budget is not None:
                _budget.add_table_cells(1)
            cell_text = _extract_docx_cell_text(
                tc, _depth=_depth + 1,
                style_levels=style_levels, style_num_pr=style_num_pr, numbering_defs=numbering_defs,
                _budget=_budget,
            )
            if cell_text:
                nested_chars += len(cell_text)
                if _budget is not None and _budget.extracted_chars + nested_chars > _DOCX_MAX_EXTRACTED_CHARS:
                    raise ParseError('DOCX 正文字符数超过上限，请拆分后上传。')
                nested_cells.append(cell_text.replace('\n', ' '))
        if nested_cells:
            lines.append(' | '.join(nested_cells))
    return lines


def _extract_docx_cell_text(
    tc_el: ET.Element,
    *,
    _depth: int = 0,
    style_levels: dict[str, int] | None = None,
    style_num_pr: dict[str, tuple[str, int]] | None = None,
    numbering_defs: dict[str, dict[int, dict]] | None = None,
    _budget: _DocxBudget | None = None,
) -> str:
    if _depth > _DOCX_MAX_XML_DEPTH:
        raise ParseError('DOCX 正文 XML 嵌套层级过深，无法解析。')
    local_numbering = _DocxNumberingTracker(numbering_defs) if numbering_defs else None
    parts: list[str] = []
    for child in _iter_docx_body_children(tc_el, _depth=_depth + 1):
        if child.tag == f'{_W_TAG}p':
            pt, _, _ = _extract_docx_paragraph(
                child, _depth=_depth + 1,
                style_levels=style_levels, style_num_pr=style_num_pr, numbering=local_numbering,
            )
            if pt:
                parts.append(pt)
        elif child.tag == f'{_W_TAG}tbl':
            parts.extend(_extract_docx_nested_table_lines(
                child, _depth=_depth + 1,
                style_levels=style_levels, style_num_pr=style_num_pr, numbering_defs=numbering_defs,
                _budget=_budget,
            ))
    return '\n'.join(parts).strip()


def _extract_docx_table_items(
    tbl_el: ET.Element,
    *,
    _depth: int = 0,
    style_levels: dict[str, int] | None = None,
    style_num_pr: dict[str, tuple[str, int]] | None = None,
    numbering_defs: dict[str, dict[int, dict]] | None = None,
    _budget: _DocxBudget | None = None,
) -> list[tuple[str, bool]]:
    """Extract `<w:tbl>` into clean prose (1-col layout boxes) and Markdown pipe tables with vMerge/gridSpan."""
    if _depth > _DOCX_MAX_XML_DEPTH:
        raise ParseError('DOCX 正文 XML 嵌套层级过深，无法解析。')
    budget = _budget if _budget is not None else _DocxBudget()
    rows: list[tuple[list[str], bool]] = []
    prev_vmerge: dict[int, str] = {}

    for tr in tbl_el.findall(f'{_W_TAG}tr'):
        budget.add_table_row()
        tcs = tr.findall(f'{_W_TAG}tc')
        if not tcs:
            continue
        expanded_cells: list[str] = []
        col_idx = 0
        single_plain_cell = False
        for tc in tcs:
            tc_pr = tc.find(f'{_W_TAG}tcPr')
            span = 1
            vmerge_el = None
            if tc_pr is not None:
                gs_el = tc_pr.find(f'{_W_TAG}gridSpan')
                if gs_el is not None:
                    gs_raw = (gs_el.attrib.get(f'{_W_TAG}val') or '').strip()
                    if gs_raw.isdigit() and int(gs_raw) >= 1:
                        span = min(int(gs_raw), _DOCX_MAX_GRID_SPAN)
                vmerge_el = tc_pr.find(f'{_W_TAG}vMerge')

            budget.add_table_cells(span)
            cell_text = _extract_docx_cell_text(
                tc, _depth=_depth + 1,
                style_levels=style_levels, style_num_pr=style_num_pr, numbering_defs=numbering_defs,
                _budget=budget,
            )
            if vmerge_el is not None:
                vm_val = (vmerge_el.attrib.get(f'{_W_TAG}val') or 'continue').strip().lower()
                if vm_val == 'restart':
                    for c in range(col_idx, col_idx + span):
                        prev_vmerge[c] = cell_text
                else:
                    if not cell_text:
                        cell_text = prev_vmerge.get(col_idx, '')
            else:
                for c in range(col_idx, col_idx + span):
                    prev_vmerge.pop(c, None)

            budget.add_chars(len(cell_text))
            if len(tcs) == 1 and span == 1:
                single_plain_cell = True
                expanded_cells.append(cell_text)
            else:
                expanded_cells.append(cell_text)
                if span > 1:
                    expanded_cells.extend([''] * (span - 1))
            col_idx += span

        if any(c for c in expanded_cells):
            rows.append((expanded_cells, single_plain_cell))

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

    for row, is_single_plain in rows:
        if is_single_plain and len(row) == 1:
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
    """True iff the tag chain from `<w:body>` down to a child is empty or pairs of (`<w:sdt>`, `<w:sdtContent>`)."""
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

    archive_size = len(data)
    budget = _DocxBudget()

    try:
        with ZipFile(BytesIO(data)) as zf:
            check_docx_archive(zf, archive_size=archive_size)
            style_levels, style_num_pr = _parse_docx_styles(zf, archive_size=archive_size)
            numbering_defs = _parse_docx_numbering(zf, archive_size=archive_size)
            numbering_tracker = _DocxNumberingTracker(numbering_defs) if numbering_defs else None

            info = zf.getinfo('word/document.xml')
            eff_compress = _effective_compress_size(info.compress_size, archive_size)
            if info.file_size > _DOCX_XML_MAX_BYTES or (
                    eff_compress > 0 and info.file_size / eff_compress > _DOCX_XML_MAX_RATIO):
                raise ParseError('DOCX 正文过大或压缩异常，请拆分后上传。')
            with zf.open(info) as raw_stream:
                bounded = _BoundedZipStream(raw_stream, compress_size=info.compress_size,
                                            max_bytes=_DOCX_XML_MAX_BYTES, max_ratio=_DOCX_XML_MAX_RATIO,
                                            archive_size=archive_size)
                elem_stack: list[ET.Element] = []
                body_idx: int | None = None
                active_top_elem: ET.Element | None = None
                for event, elem in safe_xml_iterparse(bounded, events=('start', 'end')):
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
                                text, style_level, is_list_item = _extract_docx_paragraph(
                                    elem,
                                    style_levels=style_levels,
                                    style_num_pr=style_num_pr,
                                    numbering=numbering_tracker,
                                )
                                if text:
                                    budget.add_chars(len(text))
                                    # Merge split paragraphs from PDF-to-Word conversion, never merging list items.
                                    if (raw_elements and not raw_elements[-1]['is_table']
                                            and style_level is None and not is_list_item
                                            and raw_elements[-1].get('style_level') is None
                                            and not raw_elements[-1].get('is_list_item')
                                            and _should_merge_wrapped(raw_elements[-1]['text'], text, min_prev_len=18)):
                                        raw_elements[-1]['text'] = _join_wrapped(raw_elements[-1]['text'], text)
                                    else:
                                        raw_elements.append({
                                            'text': text,
                                            'style_level': style_level,
                                            'is_table': False,
                                            'is_list_item': is_list_item,
                                        })
                            elif elem.tag == tbl_tag:
                                for tbl_text, is_table in _extract_docx_table_items(
                                    elem,
                                    style_levels=style_levels,
                                    style_num_pr=style_num_pr,
                                    numbering_defs=numbering_defs,
                                    _budget=budget,
                                ):
                                    if tbl_text:
                                        raw_elements.append({
                                            'text': tbl_text,
                                            'style_level': None,
                                            'is_table': is_table,
                                            'is_list_item': False,
                                        })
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
            first_line,
            style_level=elem['style_level'],
            current_top_chapter=top_chapter,
            has_section_stack=bool(section_stack),
        )
        if is_heading and level is not None and sec_title:
            for lvl in list(section_stack):
                if lvl >= level:
                    del section_stack[lvl]
            section_stack[level] = sec_title
            current_clause = h_clause or _nearest_stack_clause(section_stack)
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
        self.address = (address or '').strip()
        self.engine = engine
        self.timeout = timeout
        self.chunk_max_chars = chunk_max_chars
        self.chunk_overlap_chars = chunk_overlap_chars

    def close(self):
        return None

    def __call__(self, name, data):
        fmt = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
        if fmt in ('txt', 'md'):
            return _text_chunks(data, fmt, max_chars=self.chunk_max_chars, overlap=self.chunk_overlap_chars)
        if self.address:
            raise ParseError('外部 gRPC 文档解析服务已移除，请留空 QA_DOCREADER_ADDRESS 使用本地解析器。')
        signatures = {'pdf': b'%PDF-', 'docx': b'PK\x03\x04', 'doc': b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'}
        if fmt not in signatures:
            raise ParseError('原件格式不正确或文档解析服务不可用。')

        if fmt == 'doc':
            raise ParseError(_LEGACY_DOC_ERROR)
        if not data.startswith(signatures[fmt]):
            raise ParseError('原件格式不正确。')
        if fmt == 'pdf':
            return _parse_pdf_local(data, max_chars=self.chunk_max_chars, overlap=self.chunk_overlap_chars,
                                    timeout_seconds=self.timeout)
        return _parse_docx_local(data, max_chars=self.chunk_max_chars, overlap=self.chunk_overlap_chars)
