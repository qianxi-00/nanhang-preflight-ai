import atexit
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from contextvars import copy_context
from functools import lru_cache
from hashlib import sha256
from heapq import nsmallest
import inspect
from io import BytesIO
import logging
from math import hypot, isfinite
import os
from pathlib import Path
import re
import stat
import tempfile
from threading import Event, Lock, Thread
from time import monotonic
from unicodedata import normalize
from urllib.parse import urlsplit
from zipfile import ZipFile

import jieba
from sqlalchemy.exc import SQLAlchemyError

from preflight_ai.modules.qa.text_utils import (
    DEFAULT_QA_SYNONYMS,
    extract_num_unit_pairs,
    is_pure_num_unit_query,
    merge_qa_synonyms,
    num_unit_match_pattern,
)
from preflight_ai.platform.qa_docreader import (
    ParseError, _DOCX_XML_MAX_BYTES, _DOCX_XML_MAX_RATIO, check_docx_archive,
    decode_text_bytes, read_zip_member_bounded, safe_xml_fromstring,
)
from preflight_ai.platform.qa_provider import TemporaryError


log = logging.getLogger(__name__)
_FORMATS = {'pdf', 'txt', 'md', 'docx', 'doc'}
_DOCUMENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')
_VERSION = re.compile(r'v[1-9][0-9]{0,8}')
_DIGEST = re.compile(r'[a-f0-9]{64}')
_TERMS = re.compile(r'[\u3400-\u9fff]+|[a-z0-9]+(?:[.-][a-z0-9]+)*')
_ALNUM_BOUNDARY = re.compile(r'[a-z]+|\d+')
_CLAUSE_REF = re.compile(r'(?<![a-z0-9.])\d+(?:\.\d+)+(?![a-z0-9]|\.[0-9])')
_CJK_RE = re.compile(r'[\u3400-\u9fff]')
_FILE_EXT_RE = re.compile(r'\.(?:pdf|docx|doc|md|txt)$', re.IGNORECASE)
_SUBQUERY_QMARK_SPLIT = re.compile(r'[？?]+')
_SUBQUERY_CLAUSE_SPLIT = re.compile(
    r'[；;\n]+'
    r'|[，,。]\s*(?=(?:另外|此外|除此之外|同时|并且)\s*[\u3400-\u9fffA-Za-z0-9])'
    r'|[，,。]\s*(?=以及.{2,40}(?:哪些|什么|如何|怎么|是否|能否|优先级|原则|规定|要求))'
    r'|。\s*(?=当.{2,45}时(?:应|需|须|如何|怎么|按))'
)
_AVIATION_TERMS = (
    '客舱乘务员', '客舱乘务员手册', '客舱机组操作手册', '机型手册', '飞行手册', '运行手册',
    '乘务长', '主任乘务长', '客舱机组', '客舱安全', '安全员', '航空安全员', '空勤人员',
    '体检合格证', '体检证', '训练合格证', '训练证', '空勤登机证', '登机证', '合格证',
    '锂电池', '备用锂电池', '锂离子电池', '锂金属电池', '充电宝', '移动电源', '热失控',
    '额定能量', '额定瓦特小时', '瓦特小时', '备用电池',
    '应急撤离', '灭火瓶', '手提式灭火瓶', '海伦灭火瓶', '水灭火瓶', '防烟面罩', '防烟呼吸器',
    '舱门预位', '滑梯预位', '解除预位', '滑梯解除预位', '交叉检查', '交叉核对', '口述复诵',
    '双人制', '防误放', '滑梯误放', '舱门风险', '客舱门', '驾驶舱门', '驾驶舱',
    '风险防控', '防控策略', '核心策略', '优先级', '从严原则', '就严原则', '适用顺序',
    '释压', '客舱释压', '座舱释压', '快速释压', '缓慢释压', '颠簸', '中度颠簸', '严重颠簸', '重度颠簸',
    '安全管理', '安全管理体系', '危险源', '风险评估', '风险控制', '安全隐患', '安全信息',
    '强制报告', '自愿报告', '不安全事件', '差错管理', '安全绩效', '安全文化', '法定自查', '应急响应',
    '危险品', '危险品运输', '应急设备', '应急出口', '应急滑梯', '应急照明', '应急定位发射机',
    '氧气面罩', '便携式氧气瓶', '救生衣', '救生船', '急救箱', '应急医疗箱', '除颤仪', '卫生防疫包',
    '防冲击姿势', '水上迫降', '陆地迫降', '便携式电子设备', '电子设备', '烟雾报警', '洗手间', '失火', '冒烟', '客舱失火',
    '特殊旅客', '轮椅旅客', '无陪儿童', '无人陪伴儿童', '担架旅客', '孕妇旅客', '婴儿摇篮', '导盲犬',
    '机长', '飞行机组', '航前协作', '航前协作会', '航前准备', '航前准备会', '航前协同', '航后讲评',
    '安全演示', '安全检查', '客舱安全检查', '证照检查', '应急演练', '清舱',
    '执勤期', '值勤期', '飞行时间', '休息期', '排班', '备份', '复训', '差异训练', '转机型训练',
    '最小设备清单', '最低设备清单', '最低数量配备', '运行规范', '手册修订', '有效版本', '飞行关键阶段',
    '非法干扰', '扰乱行为', '机上安保', '安全带', '清点人数', '突发事件', '民航局', '局方',
    '灭火器', '酒测', '酒精测试', '酒精检测', '饮酒检测', '氧气瓶', '手提式氧气瓶', '应急门',
    '紧急出口', '滑梯', '充气滑梯', '逃生滑梯', '撤除预位', '航前会', '气流颠簸', '晴空颠簸',
    '失压', '自动体外除颤器', '应急医疗箱', '防疫包',
)
_SOFT_DOMAIN_TERMS = frozenset({
    '规定', '标准', '流程', '执行', '条件', '办法', '要求',
})
_STOPWORDS = frozenset({
    '的', '了', '和', '与', '及', '或', '在', '是', '有', '为', '于', '以', '对', '把', '被',
    '从', '由', '将', '向', '到', '之', '中', '上', '下', '内', '等', '这', '那', '其', '该',
    '吗', '呢', '吧', '啊', '呀', '哦', '嘛', '么', '什么', '怎么', '怎样', '如何', '哪里',
    '哪儿', '哪些', '哪个', '谁', '为什么', '为何', '是否', '能否', '请问', '一下', '一些',
    '一个', '一种', '可以吗', '行吗', '能吗', '怎么处理', '怎么办', '是什么', '在哪里',
    '我们', '你们', '他们', '自己', '这里', '那里', '这个', '那个', '这些', '那些',
    '如果', '要是', '的话', '时候', '一般', '通常', '关于', '有关', '相关', '进行', '能',
    # Generic query boilerplate stopwords (domain-meaningful words like 规定/标准/流程/执行 stay indexed and downweighted).
    '情形', '具体', '应该', '应当', '需要',
    '必须', '包括', '方面', '情况', '属于', '按照', '根据', '依据', '以及', '或者',
    '并且', '同时', '另外', '此外', '当', '时', '应按', '有哪些', '有什么', '可以', '应', '需',
    'a', 'an', 'the', 'is', 'are', 'was', 'were', 'be', 'to', 'of', 'in', 'on', 'at',
    'for', 'with', 'by', 'from', 'as', 'and', 'or', 'if', 'it', 'this', 'that',
})
_BIGRAM_PREFIX = 'bg:'
_HEADER_PREFIX = 'hdr:'
_BIGRAM_WEIGHT = 0.35
_HEADER_WEIGHT = 0.30
_SYNONYM_WEIGHT = 0.75
_SOFT_DOMAIN_WEIGHT = 0.25
_BIGRAM_GLUE_CHARS = frozenset('的了和与及或在是有为于以对把被从由将向到之中上下内等这那其该吗呢吧啊呀哦嘛么')
_TOKENIZER_LOCK = Lock()
_TOKENIZER = None
_ERROR_MESSAGES = {
    'FILE_FETCH_FAILED': '未能读取或校验文件原件。',
    'PARSE_FAILED': '未能从文件读取可用正文。',
    'INDEX_FAILED': '未能建立文档索引。',
}
_MAX_CHUNKS = 16384
_MAX_QUOTE = 4000
_MAX_RESULTS = 10
_MAX_QUERY_TERMS = 160
_MAX_SUB_QUERIES = 3
_RERANK_CANDIDATES = 36
_RERANK_NOISE_FLOOR = 0.01
_EMBED_BATCH = 32
_EMBED_BACKFILL_COOLDOWN_SECONDS = 300.0
_NON_RETRYABLE_EMBED_STATUSES = frozenset({401, 403, 404})
# Waits before the second, third and fourth attempt after a download or parser outage.
_RETRY_DELAYS = (30, 60, 120)
_QUERY_EMBED_POOL_LOCK = Lock()
_QUERY_EMBED_POOL: ThreadPoolExecutor | None = None


def _get_query_embed_pool() -> ThreadPoolExecutor:
    global _QUERY_EMBED_POOL
    if _QUERY_EMBED_POOL is None:
        with _QUERY_EMBED_POOL_LOCK:
            if _QUERY_EMBED_POOL is None:
                _QUERY_EMBED_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix='qa-qemb')
                atexit.register(_shutdown_query_embed_pool)
    return _QUERY_EMBED_POOL


def _shutdown_query_embed_pool() -> None:
    global _QUERY_EMBED_POOL
    with _QUERY_EMBED_POOL_LOCK:
        pool = _QUERY_EMBED_POOL
        _QUERY_EMBED_POOL = None
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)


def _error_status_code(exc: Exception) -> int | None:
    status = getattr(exc, 'status_code', None)
    if status is None:
        resp = getattr(exc, 'response', None)
        status = getattr(resp, 'status_code', None)
    return status


class KnowledgeError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class _JobTaken(Exception):
    """Another worker owns the version now, or a newer change ended it."""


class _BackfillStopped(Exception):
    """Idle embedding backfill was interrupted by worker shutdown."""


def contextual_text(
    quote: str,
    *,
    file_name: str = '',
    section: str | None = None,
    clause: str | None = None,
) -> str:
    """Attach `[文档: ... | 章节: ... | 条款: ...]` header for Contextual Retrieval while leaving `quote` pure."""
    parts: list[str] = []
    fn = (file_name or '').strip()
    if fn:
        parts.append(f'文档: {fn}')
    sec = (section or '').strip()
    if sec:
        parts.append(f'章节: {sec}')
    cls = (clause or '').strip()
    if cls:
        parts.append(f'条款: {cls}')
    if not parts:
        return quote
    return f'[{" | ".join(parts)}]\n{quote}'


def _invalid():
    return KnowledgeError(422, 'INVALID_REQUEST', '文档标识、版本或原件信息有误。')


def _version(document_id, version):
    if (not isinstance(document_id, str) or not _DOCUMENT.fullmatch(document_id)
            or not isinstance(version, str) or not _VERSION.fullmatch(version)):
        raise _invalid()
    return int(version[1:])


def _format(file_name):
    _, separator, suffix = file_name.rpartition('.')
    return suffix.lower() if separator else ''


def _file_stem(file_name: str | None) -> str:
    if not file_name:
        return ''
    return _FILE_EXT_RE.sub('', str(file_name).strip())


def _checked_format(name, data):
    """Identify the original before passing bytes to a parser. TXT/MD share UTF-8 content."""
    fmt = _format(name)
    if data.startswith(b'%PDF-'):
        actual = 'pdf' if re.match(rb'%PDF-[0-9]\.[0-9]', data) and b'%%EOF' in data[-1024:] else None
    elif data.startswith(b'PK\x03\x04'):
        archive_size = len(data)
        with ZipFile(BytesIO(data)) as package:
            # Generic ZIP, XLSX and PPTX all have the same magic number as DOCX.
            check_docx_archive(package, archive_size=archive_size)
            manifest = package.getinfo('[Content_Types].xml')
            doc_xml = package.getinfo('word/document.xml')
            if manifest.file_size > 1024 * 1024 or not doc_xml.file_size:
                raise ValueError('invalid Word package')
            eff_doc_compress = min(doc_xml.compress_size, archive_size) if doc_xml.compress_size > 0 else 0
            if doc_xml.file_size > _DOCX_XML_MAX_BYTES or (
                    eff_doc_compress > 0 and doc_xml.file_size / eff_doc_compress > _DOCX_XML_MAX_RATIO):
                raise ParseError('DOCX 正文过大或压缩异常，请拆分后上传。')
            manifest_bytes = read_zip_member_bounded(
                package, '[Content_Types].xml', max_bytes=1024 * 1024, max_ratio=_DOCX_XML_MAX_RATIO,
                archive_size=archive_size,
            )
            types = safe_xml_fromstring(manifest_bytes)
            overrides = types.findall('{http://schemas.openxmlformats.org/package/2006/content-types}Override')
            main_type = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml'
            actual = 'docx' if any(part.get('PartName') == '/word/document.xml' and
                                   part.get('ContentType') == main_type for part in overrides) else None
    elif data.startswith(b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'):
        # CFB directory entries are 128-byte aligned. Look for a WordDocument stream.
        entry = 'WordDocument\0'.encode('utf-16le').ljust(64, b'\0') + b'\x1a\x00\x02'
        pos = data.find(entry, 512)
        actual = 'doc' if pos >= 512 and pos % 128 == 0 and data[28:30] == b'\xfe\xff' else None
    else:
        actual = None
        if fmt in ('md', 'txt'):
            text = decode_text_bytes(data)
            if text.strip() and not re.search(r'[\x00-\x08\x0e-\x1f\x7f]', text):
                actual = fmt
    if actual != fmt:
        raise ValueError('content does not match the original format')
    return actual


def _valid_url(url):
    if not url.startswith('https://') or any(ch.isspace() or ord(ch) < 32 for ch in url):
        return False
    try:
        parsed = urlsplit(url)
        return bool(parsed.hostname and parsed.username is None and '\\' not in url
                    and (parsed.port is None or parsed.port > 0))
    except ValueError:
        return False


def _validate_submission(body):
    if not isinstance(body, dict) or set(body) != {'file_name', 'file_url', 'sha256'}:
        raise _invalid()
    if any(not isinstance(value, str) for value in body.values()):
        raise _invalid()
    name = body['file_name']
    if not name.strip() or any(ord(ch) < 32 for ch in name):
        raise _invalid()
    if not _valid_url(body['file_url']) or not _DIGEST.fullmatch(body['sha256']):
        raise _invalid()
    if _format(name) not in _FORMATS:
        raise KnowledgeError(415, 'UNSUPPORTED_FILE_TYPE', '当前不支持此文件格式。')


def _private_jieba_tmp_dir() -> str:
    """Return a private 0700 directory for jieba's marshal cache instead of shared /tmp."""
    uid = os.getuid() if hasattr(os, 'getuid') else f'u{os.getpid()}'
    candidate = Path(tempfile.gettempdir()) / f'preflight-jieba-{uid}'
    try:
        try:
            os.mkdir(candidate, 0o700)
        except FileExistsError:
            pass
        st = os.lstat(candidate)
        if not stat.S_ISDIR(st.st_mode):
            raise OSError('jieba cache path is not a directory')
        if hasattr(os, 'getuid'):
            if st.st_uid != os.getuid():
                raise PermissionError('jieba cache directory is owned by another user')
            if (st.st_mode & 0o077) != 0:
                os.chmod(candidate, 0o700)
        return str(candidate)
    except OSError:
        return tempfile.mkdtemp(prefix='preflight-jieba-')


def _tokenizer():
    global _TOKENIZER
    if _TOKENIZER is None:
        with _TOKENIZER_LOCK:
            if _TOKENIZER is None:
                jieba.setLogLevel(logging.WARNING)
                tok = jieba.Tokenizer()
                tok.tmp_dir = _private_jieba_tmp_dir()
                for word in _AVIATION_TERMS:
                    tok.add_word(word, freq=20000)
                _TOKENIZER = tok
    return _TOKENIZER


def _clause_refs(text):
    normalized = normalize('NFKC', text).casefold()
    return tuple(dict.fromkeys(_CLAUSE_REF.findall(normalized)))


def _expand_non_cjk(span: str, *, query: bool = False) -> list[str]:
    """Expand alphanumeric/hyphen/dotted tokens and multi-level clause parent prefixes."""
    out: list[str] = [span]
    if _CLAUSE_REF.fullmatch(span):
        if not query:
            parts = span.split('.')
            for end in range(len(parts) - 1, 1, -1):
                out.append('.'.join(parts[:end]))
        return out

    if '-' in span or '.' in span:
        parts = [p for p in re.split(r'[-.]', span) if p]
        for idx, part in enumerate(parts):
            out.append(part)
            if idx + 1 < len(parts) and part.isalpha() and parts[idx + 1].isdigit():
                out.append(part + parts[idx + 1])
            sub_pieces = _ALNUM_BOUNDARY.findall(part)
            if len(sub_pieces) >= 2:
                for piece in sub_pieces:
                    if len(piece) >= 2 or piece.isdigit():
                        out.append(piece)
        return out

    sub_pieces = _ALNUM_BOUNDARY.findall(span)
    if len(sub_pieces) >= 2:
        for piece in sub_pieces:
            if len(piece) >= 2 or piece.isdigit():
                out.append(piece)
    return out


def _emit_cjk_exact_tokens(span: str, tokenizer, *, include_long_subwords: bool) -> tuple[list[str], list[str], list[tuple[str, str]]]:
    """Segment a CJK span using exact HMM=True mode; return (primary_terms, fallback_all, long_subwords)."""
    primary: list[str] = []
    fallback: list[str] = []
    long_subwords: list[tuple[str, str]] = []
    singles: list[tuple[str, int, int]] = []

    for word, start, end in tokenizer.tokenize(span, mode='default', HMM=True):
        fallback.append(word)
        if word in _STOPWORDS:
            continue
        if len(word) >= 2:
            primary.append(word)
            if include_long_subwords and len(word) >= 4:
                for sub in tokenizer.cut_for_search(word):
                    if sub != word and len(sub) >= 2 and sub not in _STOPWORDS:
                        long_subwords.append((sub, word))
        else:
            singles.append((word, start, end))

    paired: set[int] = set()
    for idx in range(len(singles) - 1):
        w1, _, e1 = singles[idx]
        w2, s2, _ = singles[idx + 1]
        if e1 == s2:
            gram = w1 + w2
            if gram not in _STOPWORDS:
                primary.append(gram)
            paired.add(idx)
            paired.add(idx + 1)
    for idx, (word, _, _) in enumerate(singles):
        if idx not in paired:
            primary.append(word)

    return primary, fallback, long_subwords


def _terms(text, *, query=False):
    """Tokenize text cleanly with jieba HMM=True exact segmentation (zero garbage cross-word 2-grams or 5x subwords)."""
    normalized = normalize('NFKC', text).casefold()
    tokenizer = _tokenizer()
    emitted: list[str] = []
    fallback: list[str] = []
    for span in _TERMS.findall(normalized):
        if not '\u3400' <= span[0] <= '\u9fff':
            for tok in _expand_non_cjk(span, query=query):
                fallback.append(tok)
                if tok not in _STOPWORDS:
                    emitted.append(tok)
            continue
        primary, fb, long_subs = _emit_cjk_exact_tokens(span, tokenizer, include_long_subwords=(not query))
        fallback.extend(fb)
        emitted.extend(primary)
        if not query:
            for sub, _ in long_subs:
                emitted.append(sub)
    yield from (emitted if emitted else fallback)


def _is_cjk_token(token: str) -> bool:
    return bool(token) and '\u3400' <= token[0] <= '\u9fff'


def _cjk_bigrams(text: str) -> list[str]:
    """Emit deduplicated `bg:` CJK character bigrams as an OOV/segmentation fallback channel."""
    normalized = normalize('NFKC', text).casefold()
    out: list[str] = []
    seen: set[str] = set()
    for match in re.finditer(r'[\u3400-\u9fff]+', normalized):
        run = match.group(0)
        if len(run) < 2:
            continue
        for i in range(len(run) - 1):
            gram = run[i:i + 2]
            if gram[0] in _BIGRAM_GLUE_CHARS and gram[1] in _BIGRAM_GLUE_CHARS:
                continue
            tok = _BIGRAM_PREFIX + gram
            if tok not in seen:
                seen.add(tok)
                out.append(tok)
    return out


@lru_cache(maxsize=512)
def _alnum_pattern(word: str) -> re.Pattern[str]:
    has_dot = '.' in word
    start_alnum = word[0].isascii() and word[0].isalnum()
    end_alnum = word[-1].isascii() and word[-1].isalnum()
    prefix = (r'(?<![a-z0-9.])' if has_dot else r'(?<![a-z0-9])') if start_alnum else ''
    suffix = (r'(?![a-z0-9]|\.[0-9])' if has_dot else r'(?![a-z0-9])') if end_alnum else ''
    return re.compile(prefix + re.escape(word) + suffix)


def query_terms_with_weights(
    query: str,
    *,
    max_terms: int = _MAX_QUERY_TERMS,
    synonyms: dict[str, tuple[str, ...] | list[str]] | None = None,
    include_synonyms: bool = True,
    include_bigrams: bool = True,
    include_headers: bool = True,
) -> tuple[list[str], dict[str, float], dict[str, str]]:
    """Extract primary query terms, synonym expansions, subwords, `hdr:` title terms, and `bg:` CJK bigrams."""
    normalized = normalize('NFKC', query).casefold()
    tokenizer = _tokenizer()
    if not include_synonyms:
        syn_map = {}
    elif not synonyms:
        syn_map = DEFAULT_QA_SYNONYMS
    else:
        syn_map = synonyms if all(isinstance(v, tuple) for v in synonyms.values()) else merge_qa_synonyms(synonyms)
    primary: list[str] = []
    fallback_all: list[str] = []
    sub_candidates: list[tuple[str, str]] = []
    cjk_runs_for_bigrams: list[str] = []

    for span in _TERMS.findall(normalized):
        if not '\u3400' <= span[0] <= '\u9fff':
            for tok in _expand_non_cjk(span, query=True):
                fallback_all.append(tok)
                if tok not in _STOPWORDS:
                    primary.append(tok)
            continue
        prim, fb, long_subs = _emit_cjk_exact_tokens(span, tokenizer, include_long_subwords=True)
        fallback_all.extend(fb)
        primary.extend(prim)
        sub_candidates.extend(long_subs)
        # Collect contiguous non-stopword runs for OOV bigram fallback.
        cur_run: list[str] = []
        for word, _, _ in tokenizer.tokenize(span, mode='default', HMM=True):
            if word in _STOPWORDS or word in _SOFT_DOMAIN_TERMS:
                if cur_run:
                    cjk_runs_for_bigrams.append(''.join(cur_run))
                    cur_run = []
            else:
                cur_run.append(word)
        if cur_run:
            cjk_runs_for_bigrams.append(''.join(cur_run))

    if not primary:
        primary = fallback_all

    ordered_primary = list(dict.fromkeys(primary))[:max_terms]
    primary_set = set(ordered_primary)
    term_weights: dict[str, float] = {
        w: (_SOFT_DOMAIN_WEIGHT if w in _SOFT_DOMAIN_TERMS else 1.0)
        for w in ordered_primary
    }
    fallback_parents: dict[str, str] = {}
    words = list(ordered_primary)

    # 1. Synonym / abbreviation expansions (linked to source concept so hits never double-stack).
    syn_candidates: list[tuple[str, str]] = []
    for w in ordered_primary:
        for syn in syn_map.get(w, ()):
            syn_candidates.append((syn, w))
    # Also detect multi-char synonym keys directly present in the normalized query (e.g. '酒测', '充电宝').
    # ASCII/alnum keys require word-boundary matching so 'elt'/'um'/'ped' never trigger inside 'seatbelt'/'maximum'/'equipped'.
    for key, vals in syn_map.items():
        if len(key) < 2:
            continue
        if (key[0].isascii() and key[0].isalnum()) or (key[-1].isascii() and key[-1].isalnum()):
            matched = key in primary_set or bool(_alnum_pattern(key).search(normalized))
        else:
            matched = key in normalized
        if matched:
            parent = key
            for syn in vals:
                syn_candidates.append((syn, parent))

    expanded_syns: list[str] = []
    for syn, parent in syn_candidates:
        if len(words) >= max_terms:
            break
        syn_norm = normalize('NFKC', syn).casefold().strip()
        if not syn_norm or syn_norm in _STOPWORDS:
            continue
        if syn_norm not in primary_set and syn_norm not in fallback_parents:
            words.append(syn_norm)
            term_weights[syn_norm] = _SYNONYM_WEIGHT
            fallback_parents[syn_norm] = parent
            expanded_syns.append(syn_norm)
        # Also include tokenized pieces for custom multi-word synonyms not in the built-in jieba dict.
        if _is_cjk_token(syn_norm) and len(syn_norm) >= 4:
            for piece in _terms(syn_norm, query=True):
                if len(words) >= max_terms:
                    break
                if piece != syn_norm and piece not in primary_set and piece not in fallback_parents and piece not in _SOFT_DOMAIN_TERMS:
                    words.append(piece)
                    term_weights[piece] = 0.40
                    fallback_parents[piece] = parent

    # 2. Long-word fallback subwords (weight=0.40).
    for sub, parent in sub_candidates:
        if len(words) >= max_terms:
            break
        if sub in primary_set or sub in fallback_parents:
            continue
        words.append(sub)
        term_weights[sub] = 0.40
        fallback_parents[sub] = parent

    # 3. Separate title/section header lookup terms (`hdr:` prefix, weight=0.30).
    if include_headers:
        seen_hdr: set[str] = set()
        for src_term in (*ordered_primary, *expanded_syns):
            if len(words) >= max_terms:
                break
            if src_term in _SOFT_DOMAIN_TERMS or (_is_cjk_token(src_term) and len(src_term) < 2) or len(src_term) < 2:
                continue
            htok = _HEADER_PREFIX + src_term
            if htok not in seen_hdr and htok not in term_weights:
                seen_hdr.add(htok)
                words.append(htok)
                term_weights[htok] = _HEADER_WEIGHT

    # 4. CJK bigram fallback channel (`bg:` prefix, weight=0.35) for OOV / segmentation mismatch.
    if include_bigrams:
        seen_bg: set[str] = set()
        for run in (*cjk_runs_for_bigrams, *(s for s in expanded_syns if _is_cjk_token(s))):
            for bg in _cjk_bigrams(run):
                if len(words) >= max_terms:
                    break
                if bg not in seen_bg and bg not in term_weights:
                    seen_bg.add(bg)
                    words.append(bg)
                    term_weights[bg] = _BIGRAM_WEIGHT

    return words, term_weights, fallback_parents


def _split_sub_queries(query: str) -> list[str]:
    """Split multi-part compound questions into `[original, sub1, sub2, ...]` (at most 3 sub-queries)."""
    cleaned = ' '.join((query or '').split()).strip()
    if len(cleaned) < 12:
        return [cleaned] if cleaned else []

    raw_parts = [p.strip(' \t\r\n，,；;。？?') for p in _SUBQUERY_QMARK_SPLIT.split(cleaned) if p.strip(' \t\r\n，,；;。？?')]
    if len(raw_parts) < 2:
        raw_parts = [p.strip(' \t\r\n，,；;。？?') for p in _SUBQUERY_CLAUSE_SPLIT.split(cleaned) if p.strip(' \t\r\n，,；;。？?')]

    valid_subs: list[str] = []
    seen_norm: set[str] = set()
    for part in raw_parts:
        if len(part) < 5:
            continue
        meaningful = list(dict.fromkeys(_terms(part, query=True)))
        if len(meaningful) < 2 and not _clause_refs(part):
            continue
        key = normalize('NFKC', part).casefold()
        if key not in seen_norm:
            seen_norm.add(key)
            valid_subs.append(part)

    if len(valid_subs) < 2:
        return [cleaned]
    return [cleaned, *valid_subs[:_MAX_SUB_QUERIES]]


def _parse_error_message(exc):
    if not isinstance(exc, ParseError) or isinstance(exc, TemporaryError):
        return None
    message = ' '.join(str(exc).split())
    if not message or len(message) > 500 or not _CJK_RE.search(message):
        return None
    return message


def _positive_int(value):
    return type(value) is int and value > 0


def _record(parsed, fmt, *, file_name: str = ''):
    quote, locator = parsed['quote'], parsed['locator']
    if (not isinstance(quote, str) or not quote.strip() or '\0' in quote or len(quote) > _MAX_QUOTE
            or not isinstance(locator, dict) or locator.get('format', fmt) != fmt):
        raise ValueError('invalid quote or source format')
    fields = {'pdf': ('page',), 'txt': ('start_line', 'end_line'), 'md': ('start_line', 'end_line')}.get(fmt, ())
    if any(not _positive_int(locator.get(field)) for field in fields):
        raise ValueError('missing or invalid source coordinates')
    if len(fields) == 2 and locator['end_line'] < locator['start_line']:
        raise ValueError('reversed line range')
    coordinates = dict(format=fmt, **{field: locator[field] for field in fields})
    for field in ('section', 'clause'):
        value = locator.get(field)
        if value is not None:
            if not isinstance(value, str) or not value.strip() or '\0' in value:
                raise ValueError('invalid section or clause')
            coordinates[field] = value
    body_terms = list(dict.fromkeys(_terms(quote)))
    clause_val = coordinates.get('clause')
    if clause_val:
        for tok in _terms(clause_val):
            if tok not in body_terms:
                body_terms.append(tok)
    bg_terms = _cjk_bigrams(quote)
    header_parts = [p for p in (_file_stem(file_name), coordinates.get('section')) if p]
    hdr_terms: list[str] = []
    if header_parts:
        seen_hdr: set[str] = set()
        for tok in _terms(' '.join(header_parts)):
            if tok in _SOFT_DOMAIN_TERMS or (_is_cjk_token(tok) and len(tok) < 2) or len(tok) < 2:
                continue
            htok = _HEADER_PREFIX + tok
            if htok not in seen_hdr:
                seen_hdr.add(htok)
                hdr_terms.append(htok)
    terms = ' '.join((*body_terms, *bg_terms, *hdr_terms))
    return {'quote': quote, 'locator': coordinates, 'terms': f' {terms} ', 'embedding': None}


def _unit_vectors(vectors, count):
    if len(vectors) != count:
        raise ValueError('wrong number of embeddings')
    result = []
    for vector in vectors:
        if not 0 < len(vector) <= 8192 or (result and len(vector) != len(result[0])):
            raise ValueError('inconsistent embedding dimensions')
        if any(type(value) not in (int, float) or not isfinite(value) for value in vector):
            raise ValueError('invalid embedding value')
        norm = hypot(*vector)
        if not norm or not isfinite(norm):
            raise ValueError('invalid embedding norm')
        result.append([value / norm for value in vector])
    return result


def _chunk_key(row):
    return row['document_id'], row['version'], row['position']


def _fused(lists, depth, *, weights=None, floor_per_list: int = 0):
    """Weighted Reciprocal Rank Fusion without alphabetical `document_id` tie-breaking."""
    scores: dict = {}
    best_rank: dict = {}
    first_seen: dict = {}
    seq = 0
    route_weights = weights if weights is not None else [1.0] * len(lists)
    for r_idx, (results, weight) in enumerate(zip(lists, route_weights)):
        for rank, row in enumerate(results[:depth], 1):
            key = _chunk_key(row)
            scores[key] = scores.get(key, 0.0) + float(weight) / (60 + rank)
            rt = (rank, r_idx)
            if key not in best_rank or rt < best_rank[key]:
                best_rank[key] = rt
            if key not in first_seen:
                first_seen[key] = seq
                seq += 1

    ranked = sorted(scores, key=lambda k: (-scores[k], best_rank[k], first_seen[k]))
    if floor_per_list > 0 and len(lists) > 1 and len(ranked) > depth:
        selected = list(ranked[:depth])
        selected_set = set(selected)
        pinned: set = set()
        for results in lists:
            taken = 0
            for row in results[:depth]:
                key = _chunk_key(row)
                if key in selected_set:
                    pinned.add(key)
                    taken += 1
                else:
                    for idx in range(len(selected) - 1, -1, -1):
                        if selected[idx] not in pinned:
                            selected_set.remove(selected[idx])
                            selected[idx] = key
                            selected_set.add(key)
                            pinned.add(key)
                            taken += 1
                            break
                if taken >= floor_per_list:
                    break
        selected.sort(key=lambda k: (-scores[k], best_rank[k], first_seen[k]))
        return selected[:depth]
    return ranked[:depth]


def _evidence(row, titles):
    document_id, version, position = _chunk_key(row)
    return {
        'chunk_id': f'{document_id}/v{version}/{position + 1}',
        'document_id': document_id,
        'version': f'v{version}',
        'file_name': titles.get((document_id, version), row['body']['file_name']),
        'preview_url': row['body']['file_url'],
        'quote': row['quote'],
        'locator': row['locator'],
    }


def _supports_kwarg(fn, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


class Knowledge:
    @property
    def snapshot_query(self):
        return self.store.snapshot_query

    def __init__(self, store, *, provider, parser, embed=None, rerank=None, lease_seconds=120,
                 embedding_id='default', retrieval_top_k=_MAX_RESULTS, synonyms=None):
        if not isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError('lease_seconds must be positive and finite')
        if not _positive_int(retrieval_top_k):
            raise ValueError('retrieval_top_k must be a positive integer')
        if embed is not None and (not isinstance(embedding_id, str) or not embedding_id.strip()):
            raise ValueError('embedding_id must identify the configured embedding model')
        self.store = store
        self.provider = provider
        self.parser = parser
        self.embed = embed
        self.rerank = rerank
        self.embedding_id = embedding_id
        self.lease_seconds = lease_seconds
        self.retrieval_top_k = retrieval_top_k
        self.synonyms = merge_qa_synonyms(synonyms)
        self._embed_backfill_cooldowns: dict[tuple[str, int], float] = {}
        self._finish_lost_lease_count = 0

    @property
    def finish_lost_lease_count(self) -> int:
        return self._finish_lost_lease_count

    def _vectors(self, texts, keep=None, *, allow_partial: bool = False):
        """Unit vectors for one version or query, with contextvar propagation and resilient batch degradation."""
        batches = [texts[offset:offset + _EMBED_BATCH] for offset in range(0, len(texts), _EMBED_BATCH)]
        if not batches:
            return []
        can_partial = allow_partial and len(batches) > 1
        # Single batch or short test leases run sequentially so per-batch lease renewal hooks behave predictably.
        if len(batches) == 1 or (keep is not None and self.lease_seconds < 30):
            vectors = []
            first_dims = None
            first_error = None
            any_success = False
            for idx, batch in enumerate(batches):
                if keep is not None and idx:
                    keep()
                try:
                    unit = _unit_vectors(self.embed(batch), len(batch))
                except (_JobTaken, _BackfillStopped, ValueError):
                    raise
                except Exception as exc:
                    status = _error_status_code(exc)
                    log.warning(
                        'qa_embed_batch_failed batch=%d/%d error=%s status=%s',
                        idx + 1, len(batches), type(exc).__name__, status if status is not None else '-',
                    )
                    if not can_partial or status in _NON_RETRYABLE_EMBED_STATUSES:
                        raise
                    if first_error is None:
                        first_error = exc
                    vectors.extend([None] * len(batch))
                    continue
                if first_dims is None:
                    first_dims = len(unit[0])
                elif len(unit[0]) != first_dims:
                    raise ValueError('embedding dimensions changed between batches')
                vectors.extend(unit)
                any_success = True
            if not any_success and first_error is not None:
                raise first_error
            return vectors

        results: list[list[list[float] | None] | None] = [None] * len(batches)
        max_workers = min(4, len(batches))
        aborted = Event()
        first_error = None
        any_success = False

        def _run_batch(batch):
            if aborted.is_set():
                return None
            try:
                return self.embed(batch)
            except Exception as exc:
                if _error_status_code(exc) in _NON_RETRYABLE_EMBED_STATUSES:
                    aborted.set()
                raise

        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix='qa-embed') as pool:
            future_to_idx = {
                pool.submit(copy_context().run, _run_batch, batch): idx
                for idx, batch in enumerate(batches)
            }
            completed = 0
            try:
                for future in as_completed(future_to_idx):
                    idx = future_to_idx[future]
                    try:
                        raw = future.result()
                        if raw is None:
                            continue
                        results[idx] = _unit_vectors(raw, len(batches[idx]))
                        any_success = True
                    except (_JobTaken, _BackfillStopped, ValueError):
                        raise
                    except Exception as exc:
                        status = _error_status_code(exc)
                        log.warning(
                            'qa_embed_batch_failed batch=%d/%d error=%s status=%s',
                            idx + 1, len(batches), type(exc).__name__, status if status is not None else '-',
                        )
                        if not can_partial or status in _NON_RETRYABLE_EMBED_STATUSES:
                            raise
                        if first_error is None:
                            first_error = exc
                        results[idx] = [None] * len(batches[idx])
                    completed += 1
                    if keep is not None and completed < len(batches):
                        keep()
            except BaseException:
                aborted.set()
                for fut in future_to_idx:
                    fut.cancel()
                raise

        if not any_success and first_error is not None:
            raise first_error

        vectors = []
        first_dims = None
        for idx, chunk_vecs in enumerate(results):
            if chunk_vecs is None:
                chunk_vecs = [None] * len(batches[idx])
            for vec in chunk_vecs:
                if vec is not None:
                    if first_dims is None:
                        first_dims = len(vec)
                    elif len(vec) != first_dims:
                        raise ValueError('embedding dimensions changed between batches')
                vectors.append(vec)
        return vectors

    def _embed_query_vector(self, query: str) -> list[float]:
        """Compute normalized query vector using `embed_query(..., remaining_fn=...)` when available."""
        embed_query_fn = getattr(self.embed, 'embed_query', None)
        if callable(embed_query_fn):
            from preflight_ai.modules.qa.turns import remaining_seconds

            if _supports_kwarg(embed_query_fn, 'remaining_fn'):
                raw = embed_query_fn(query, remaining_fn=remaining_seconds)
            else:
                raw = embed_query_fn(query)
            return _unit_vectors([raw], 1)[0]
        return self._vectors([query])[0]

    def sync_item(self, item, *, validate_new=None):
        return self.store.sync_item(item, validate_new=validate_new)

    def sync_batch(self, items, apply_fn):
        return self.store.sync_batch(items, apply_fn)

    def submit(self, document_id, version, body):
        number = _version(document_id, version)
        _validate_submission(body)
        status, error = self.store.submit(document_id, number, body)
        if status == 'conflict':
            raise KnowledgeError(409, 'DOCUMENT_VERSION_CONFLICT', '文档版本冲突。')
        if status == 'busy':
            raise KnowledgeError(409, 'DOCUMENT_BUSY', '该文档已有版本正在处理。')
        payload = {'document_id': document_id, 'version': version, 'status': status}
        if error:
            payload['error'] = error
        return (202 if status == 'processing' else 200), payload

    def disable(self, document_id, version):
        self.store.disable(document_id, _version(document_id, version))

    def _fail(self, claim, code, fmt=None, message=None):
        text = message if message else _ERROR_MESSAGES[code]
        finished = self.store.finish(claim, error={'code': code, 'message': text}, actual_format=fmt)
        if finished is False:
            self._finish_lost_lease_count += 1
            log.warning(
                'qa_index_finish_lost_lease document_id=%s version=v%s code=%s lost_lease_total=%d',
                claim.get('document_id', '-'), claim.get('version', '-'), code, self._finish_lost_lease_count,
            )
        return True

    def _failed(self, claim, code, exc, fmt=None):
        attempts = (claim['error'] or {}).get('attempts', 0) + 1
        if not isinstance(exc, TemporaryError) or attempts > len(_RETRY_DELAYS):
            message = _parse_error_message(exc) if code == 'PARSE_FAILED' else None
            return self._fail(claim, code, fmt, message=message)
        delay = _RETRY_DELAYS[attempts - 1]
        error = {'code': code, 'message': _ERROR_MESSAGES[code], 'attempts': attempts}
        if self.store.release(claim, delay=delay, error=error):
            log.warning('qa_index %s looks temporary; attempt %d retries in %d s', code, attempts, delay)
        return True

    def _keep(self, claim):
        if not self.store.renew(claim, self.lease_seconds):
            raise _JobTaken

    def once(self):
        claim = self.store.claim(self.lease_seconds)
        if claim is None:
            return False
        try:
            with self._heartbeat(claim):
                self._index(claim)
        except _JobTaken:
            log.warning('qa_index job was taken over or superseded; result discarded')
        return True

    @contextmanager
    def _heartbeat(self, claim):
        done = Event()

        def renew():
            interval = self.lease_seconds / 3
            failures = 0
            while True:
                wait_s = interval if failures == 0 else min(interval, min(5.0, 0.5 * (2 ** min(failures - 1, 4))))
                if done.wait(wait_s):
                    return
                try:
                    if not self.store.renew(claim, self.lease_seconds):
                        return
                except SQLAlchemyError as exc:
                    failures += 1
                    log.warning(
                        'qa_index heartbeat transient error=%s consecutive_failures=%d',
                        type(exc).__name__, failures,
                    )
                else:
                    failures = 0

        thread = Thread(target=renew, daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join(timeout=min(1.0, self.lease_seconds / 3))

    def _index(self, claim, *, stop=None):
        started = monotonic()
        body = claim['body']
        doc_id = claim.get('document_id', '-')
        ver = claim.get('version', '-')
        file_name = body.get('file_name', '')

        def _keep_or_stop() -> None:
            if stop is not None and stop.is_set():
                try:
                    self.store.release(claim, delay=0, error=claim.get('error'))
                except Exception:
                    pass
                raise _JobTaken
            self._keep(claim)

        if stop is not None and stop.is_set():
            try:
                self.store.release(claim, delay=0, error=claim.get('error'))
            except Exception:
                pass
            raise _JobTaken
        log.debug('qa_index_start document_id=%s version=v%s file_name=%r', doc_id, ver, file_name or '-')
        try:
            data = self.provider.file(body['file_url'])
            if not isinstance(data, bytes) or not data:
                raise ValueError('empty file')
            if 'sha256' in body and sha256(data).hexdigest() != body['sha256']:
                raise ValueError('file digest mismatch')
        except Exception as exc:
            log.warning('qa_index_fetch_failed document_id=%s version=v%s error=%s duration_ms=%.1f',
                        doc_id, ver, type(exc).__name__, (monotonic() - started) * 1000)
            return self._failed(claim, 'FILE_FETCH_FAILED', exc)
        _keep_or_stop()
        fmt = None
        try:
            fmt = _checked_format(file_name, data)
            parsed = self.parser(file_name, data)
            if not parsed:
                raise ValueError('invalid number of parsed chunks')
            if len(parsed) > _MAX_CHUNKS:
                raise ParseError(f'文档切片数超过上限（{_MAX_CHUNKS}），请拆分文档后上传。')
            records = [_record(chunk, fmt, file_name=file_name) for chunk in parsed]
        except Exception as exc:
            return self._failed(claim, 'PARSE_FAILED', exc, fmt)
        finally:
            data = None
        _keep_or_stop()
        dimensions = None
        all_embedded = False
        if self.embed is not None:
            try:
                embed_texts = [
                    contextual_text(
                        row['quote'],
                        file_name=file_name,
                        section=row['locator'].get('section'),
                        clause=row['locator'].get('clause'),
                    )
                    for row in records
                ]
                vectors = self._vectors(embed_texts, keep=_keep_or_stop, allow_partial=True)
            except _JobTaken:
                raise
            except Exception as exc:
                status = _error_status_code(exc)
                log.warning(
                    'qa_index embedding unavailable error=%s status=%s; version indexed without vectors',
                    type(exc).__name__, status if status is not None else '-',
                )
            else:
                all_embedded = bool(vectors) and len(vectors) == len(records) and all(v is not None for v in vectors)
                if all_embedded:
                    for row, vector in zip(records, vectors):
                        row['embedding'] = vector
                    dimensions = len(vectors[0])
                else:
                    embedded_cnt = sum(v is not None for v in vectors)
                    log.warning(
                        'qa_index partial embedding document_id=%s version=v%s embedded=%d/%d; leaving embedding_id unset for backfill',
                        doc_id, ver, embedded_cnt, len(records),
                    )
        try:
            finish_kwargs = {
                'records': records,
                'dimensions': dimensions,
                'actual_format': fmt,
                'embedding_id': self.embedding_id if all_embedded else None,
            }
            if _supports_kwarg(self.store.finish, 'lease_seconds'):
                finish_kwargs['lease_seconds'] = self.lease_seconds
            finished = self.store.finish(claim, **finish_kwargs)
            if finished is False:
                self._finish_lost_lease_count += 1
                log.warning(
                    'qa_index_finish_lost_lease document_id=%s version=v%s chunks=%d lost_lease_total=%d duration_ms=%.1f',
                    doc_id, ver, len(records), self._finish_lost_lease_count, (monotonic() - started) * 1000,
                )
                return False
            log.debug('qa_index_done document_id=%s version=v%s format=%s chunks=%d dims=%s duration_ms=%.1f',
                      doc_id, ver, fmt, len(records), dimensions if dimensions is not None else 'lexical',
                      (monotonic() - started) * 1000)
        except SQLAlchemyError as exc:
            attempts = (claim['error'] or {}).get('attempts', 0) + 1
            if attempts <= len(_RETRY_DELAYS):
                delay = _RETRY_DELAYS[attempts - 1]
                err = {'code': 'INDEX_FAILED', 'message': _ERROR_MESSAGES['INDEX_FAILED'], 'attempts': attempts}
                try:
                    if self.store.release(claim, delay=delay, error=err):
                        log.warning('qa_index finish transient db error=%s; retrying in %ds', type(exc).__name__, delay)
                        return True
                except SQLAlchemyError:
                    pass
            return self._fail(claim, 'INDEX_FAILED', fmt)

    def notify_once(self):
        claim = self.store.claim_notice(self.lease_seconds)
        if claim is None:
            return False
        try:
            self.provider.document_status(claim['payload'])
        except Exception as exc:
            attempt = self.store.finish_notice(claim, delivered=False)
            if attempt is not None:
                log.log(logging.ERROR if attempt >= 3 else logging.WARNING,
                        'qa_callback document_id=%s version=v%s status=%s attempt=%s error=%s',
                        claim['document_id'], claim['version'], claim['status'], attempt, type(exc).__name__)
        else:
            self.store.finish_notice(claim, delivered=True)
        return True

    def snapshot(self):
        return self.store.snapshot()

    def readiness_stats(self) -> dict[str, int]:
        return self.store.readiness_stats()

    def _lexical_one(
        self,
        scope,
        sub_query: str,
        depth: int,
        *,
        supports_weights: bool,
        include_scores: bool = False,
    ):
        words, term_weights, fallback_parents = query_terms_with_weights(sub_query, synonyms=self.synonyms)
        clause_refs = _clause_refs(sub_query)
        extra = {}
        if include_scores and _supports_kwarg(self.store.lexical, 'include_scores'):
            extra['include_scores'] = True
        if supports_weights:
            return self.store.lexical(
                scope,
                words,
                depth,
                query_text=sub_query,
                clause_refs=clause_refs,
                term_weights=term_weights,
                fallback_parents=fallback_parents,
                **extra,
            )
        return self.store.lexical(scope, words, depth, query_text=sub_query, clause_refs=clause_refs, **extra)

    def _lexical_search(self, scope, query: str, depth: int, *, include_scores: bool = False) -> list[dict]:
        sub_queries = _split_sub_queries(query)
        supports_weights = _supports_kwarg(self.store.lexical, 'term_weights')
        if len(sub_queries) <= 1:
            return self._lexical_one(
                scope, query, depth, supports_weights=supports_weights, include_scores=include_scores,
            )

        sub_lists: list[list[dict]] = []
        sub_weights: list[float] = []
        batch_fn = getattr(self.store, 'lexical_batch', None)
        if supports_weights and callable(batch_fn):
            specs = []
            for sub_q in sub_queries:
                words, term_weights, fallback_parents = query_terms_with_weights(sub_q, synonyms=self.synonyms)
                specs.append({
                    'words': words,
                    'query_text': sub_q,
                    'clause_refs': _clause_refs(sub_q),
                    'term_weights': term_weights,
                    'fallback_parents': fallback_parents,
                })
            batch_kwargs = {'include_scores': True} if (include_scores and _supports_kwarg(batch_fn, 'include_scores')) else {}
            raw_lists = batch_fn(scope, specs, depth, **batch_kwargs)
            for idx, hits in enumerate(raw_lists):
                if hits:
                    sub_lists.append(hits)
                    sub_weights.append(1.2 if idx == 0 else 1.0)
        else:
            for idx, sub_q in enumerate(sub_queries):
                hits = self._lexical_one(
                    scope, sub_q, depth, supports_weights=supports_weights, include_scores=include_scores,
                )
                if hits:
                    sub_lists.append(hits)
                    sub_weights.append(1.2 if idx == 0 else 1.0)
        if not sub_lists:
            return []
        if len(sub_lists) == 1:
            return sub_lists[0][:depth]

        by_key: dict = {}
        for hits in sub_lists:
            for row in hits:
                key = _chunk_key(row)
                prev = by_key.get(key)
                if prev is None or (include_scores and row.get('_score', 0.0) > prev.get('_score', 0.0)):
                    by_key[key] = row
        floor = min(3, max(1, depth // len(sub_lists)))
        merged_keys = _fused(sub_lists, depth, weights=sub_weights, floor_per_list=floor)
        return [by_key[k] for k in merged_keys]

    def _diversify_and_backfill_lexical(
        self,
        keys: list[tuple],
        lex_rows: list[dict],
        found: dict,
        *,
        top_k: int,
        multi_doc: bool,
        backfill_neighbors: bool = True,
    ) -> list[tuple]:
        """Pure-lexical cross-manual quota (>=2 slots if dominant doc >70% and other doc >=0.35*top1) + neighbor backfill."""
        selected = list(keys[:top_k])
        if not selected:
            return selected

        # 1. Cross-document quota when one manual dominates >70% of top_k while another has strong hits (>=0.35*top1).
        if multi_doc and len(selected) >= 3 and lex_rows:
            top1_score = max((float(r.get('_score', 0.0)) for r in lex_rows), default=0.0)
            if top1_score > 0.0:
                doc_counts: dict[tuple, int] = {}
                for k in selected:
                    dk = (k[0], k[1])
                    doc_counts[dk] = doc_counts.get(dk, 0) + 1
                dom_doc, dom_cnt = max(doc_counts.items(), key=lambda kv: kv[1])
                if dom_cnt > 0.70 * len(selected):
                    threshold = 0.35 * top1_score
                    strong_by_other: dict[tuple, list[dict]] = {}
                    for r in lex_rows:
                        dk = (r['document_id'], r['version'])
                        if dk == dom_doc:
                            continue
                        if float(r.get('_score', 0.0)) >= threshold:
                            strong_by_other.setdefault(dk, []).append(r)
                    selected_set = set(selected)
                    neighbor_fn = getattr(self.store, 'section_neighbors', None)
                    for other_doc, cand_rows in sorted(
                        strong_by_other.items(),
                        key=lambda kv: -max(float(r.get('_score', 0.0)) for r in kv[1]),
                    ):
                        have = doc_counts.get(other_doc, 0)
                        if have >= 2:
                            continue
                        need = 2 - have
                        to_insert: list[tuple] = []
                        for r in cand_rows:
                            if len(to_insert) >= need:
                                break
                            k = _chunk_key(r)
                            if k not in selected_set:
                                found[k] = r
                                to_insert.append(k)
                                selected_set.add(k)
                        if len(to_insert) < need and callable(neighbor_fn):
                            seeds = [found[k] for k in selected if (k[0], k[1]) == other_doc] + [
                                found[k] for k in to_insert
                            ]
                            extras = neighbor_fn(
                                seeds, exclude_keys=selected_set, max_extra=need - len(to_insert),
                            )
                            for r in extras:
                                k = _chunk_key(r)
                                if k not in selected_set:
                                    found[k] = r
                                    to_insert.append(k)
                                    selected_set.add(k)
                        for ins_key in to_insert:
                            if dom_cnt <= 2:
                                break
                            for idx in range(len(selected) - 1, 0, -1):
                                if (selected[idx][0], selected[idx][1]) == dom_doc:
                                    selected_set.discard(selected[idx])
                                    selected[idx] = ins_key
                                    dom_cnt -= 1
                                    doc_counts[dom_doc] = dom_cnt
                                    doc_counts[other_doc] = doc_counts.get(other_doc, 0) + 1
                                    break

        # 1b. General multi-doc starvation guard: when 2+ manuals split top_k (none >70%) or top1 is
        #     boost-inflated (header/clause/num+unit), ensure any unrepresented document with a strong
        #     direct hit (>= min(0.50*top1, 0.75*tail_selected)) still gets 1 slot.
        if multi_doc and len(selected) >= 3 and lex_rows:
            top1_score = max((float(r.get('_score', 0.0)) for r in lex_rows), default=0.0)
            if top1_score > 0.0:
                doc_counts: dict[tuple, int] = {}
                for k in selected:
                    dk = (k[0], k[1])
                    doc_counts[dk] = doc_counts.get(dk, 0) + 1
                selected_set = set(selected)
                tail_score = min((float(found[k].get('_score', 0.0)) for k in selected if k in found), default=0.0)
                starved_threshold = min(0.50 * top1_score, 0.75 * tail_score) if tail_score > 0.0 else 0.50 * top1_score
                starved_best: dict[tuple, dict] = {}
                for r in lex_rows:
                    dk = (r['document_id'], r['version'])
                    if doc_counts.get(dk, 0) > 0:
                        continue
                    sc = float(r.get('_score', 0.0))
                    if sc >= starved_threshold:
                        prev = starved_best.get(dk)
                        if prev is None or sc > float(prev.get('_score', 0.0)):
                            starved_best[dk] = r
                for other_doc, best_row in sorted(
                    starved_best.items(),
                    key=lambda kv: (-float(kv[1].get('_score', 0.0)), kv[0]),
                ):
                    donor_doc, donor_cnt = max(doc_counts.items(), key=lambda kv: (kv[1], kv[0]))
                    if donor_cnt < 2:
                        break
                    ins_key = _chunk_key(best_row)
                    if ins_key in selected_set:
                        continue
                    for idx in range(len(selected) - 1, 0, -1):
                        if (selected[idx][0], selected[idx][1]) == donor_doc:
                            selected_set.discard(selected[idx])
                            found[ins_key] = best_row
                            selected[idx] = ins_key
                            selected_set.add(ins_key)
                            doc_counts[donor_doc] -= 1
                            doc_counts[other_doc] = 1
                            break

        # 2. Fill any remaining empty slots (< top_k) via same-parent-clause / position±1 section neighbors.
        if backfill_neighbors and len(selected) < top_k:
            neighbor_fn = getattr(self.store, 'section_neighbors', None)
            if callable(neighbor_fn):
                selected_set = set(selected)
                seeds = [found[k] for k in selected]
                extras = neighbor_fn(seeds, exclude_keys=selected_set, max_extra=top_k - len(selected))
                for r in extras:
                    k = _chunk_key(r)
                    if k not in selected_set:
                        found[k] = r
                        selected.append(k)
                        selected_set.add(k)
        return selected[:top_k]

    def search(self, scope, query):
        if not scope or not query.strip():
            return []
        query = query[:2000]
        # 0.7 scopes contained just the content key; their titles come from the immutable original.
        titles = {(row[0], row[1]): row[2] for row in scope if len(row) == 3}
        scope = [row[:2] for row in scope]
        top_k = self.retrieval_top_k
        rerank_pool = max(_RERANK_CANDIDATES, top_k)
        depth = top_k if self.rerank is None else rerank_pool

        use_vec = self.embed is not None and self.store.has_vectors(scope, self.embedding_id)
        lists: list[list[dict]] = []
        pure_lex_rows: list[dict] = []
        if use_vec:
            # Overlap query embedding HTTP RTT with local/DB lexical retrieval using a persistent small thread pool.
            vec_future = _get_query_embed_pool().submit(copy_context().run, self._embed_query_vector, query)
            try:
                lists.append(self._lexical_search(scope, query, depth))
            except BaseException:
                vec_future.cancel()
                raise
            try:
                vector = vec_future.result()
            except Exception as exc:
                status = _error_status_code(exc)
                log.warning(
                    'qa_search embedding unavailable error=%s status=%s; using lexical results',
                    type(exc).__name__, status if status is not None else '-',
                )
                vector = None
            if vector is not None:
                if hasattr(self.store, 'vector_search'):
                    lists.append(self.store.vector_search(scope, self.embedding_id, vector, depth))
                else:
                    with self.store.vectors(scope, self.embedding_id, len(vector)) as rows:
                        scores = ((sum(a * b for a, b in zip(vector, row['embedding'])), row) for row in rows)
                        hits = nsmallest(depth, ((score, row) for score, row in scores if score > 0),
                                         key=lambda hit: (-hit[0], _chunk_key(hit[1])))
                    lists.append([row for _, row in hits])
        else:
            lex_depth = max(depth, min(top_k * 3, 30)) if (len(scope) > 1 and self.rerank is None) else depth
            pure_lex_rows = self._lexical_search(scope, query, lex_depth, include_scores=(len(scope) > 1))
            lists.append(pure_lex_rows)

        found = {_chunk_key(row): row for results in lists for row in results}
        keys = _fused(lists, top_k)
        if self.rerank is not None:
            pool = _fused(lists, rerank_pool)
            if len(pool) > 1:
                try:
                    keys = self._reranked(query, pool, found, titles)
                except Exception as exc:
                    status = getattr(exc, 'status_code', None)
                    log.warning(
                        'qa_search reranker unavailable error=%s status=%s; using fused ranks',
                        type(exc).__name__, status if status is not None else '-',
                    )
        elif not use_vec:
            keys = self._diversify_and_backfill_lexical(
                keys,
                pure_lex_rows,
                found,
                top_k=top_k,
                multi_doc=len(scope) > 1,
                backfill_neighbors=not is_pure_num_unit_query(query),
            )
        return [_evidence(found[key], titles) for key in keys]

    def _reranked(self, query, pool, found, titles=None):
        titles_map = titles or {}
        docs = []
        for key in pool:
            row = found[key]
            file_name = titles_map.get((key[0], key[1]), (row.get('body') or {}).get('file_name', ''))
            locator = row.get('locator') or {}
            docs.append(contextual_text(
                row['quote'],
                file_name=file_name,
                section=locator.get('section'),
                clause=locator.get('clause'),
            ))
        scores = self.rerank(query, docs)
        if len(scores) != len(pool) or any(type(score) not in (int, float) or not isfinite(score)
                                           for score in scores):
            raise ValueError('invalid rerank scores')
        order = sorted(range(len(pool)), key=lambda i: (-scores[i], i))
        # Protective noise filtering for [0, 1] relevance probability scores without ever dropping the #1 hit.
        if all(0.0 <= s <= 1.0 for s in scores) and max(scores) >= _RERANK_NOISE_FLOOR:
            filtered = [i for i in order if scores[i] >= _RERANK_NOISE_FLOOR]
            if filtered:
                order = filtered
        return [pool[i] for i in order[:self.retrieval_top_k]]

    def _load_backfill_inputs(self, document_id, version) -> tuple[list[int], list[str]]:
        if hasattr(self.store, 'chunk_contexts'):
            ctx_rows = self.store.chunk_contexts(document_id, version)
            positions = [pos for pos, _, _, _ in ctx_rows]
            texts = [
                contextual_text(
                    quote,
                    file_name=file_name,
                    section=(locator or {}).get('section'),
                    clause=(locator or {}).get('clause'),
                )
                for _, quote, locator, file_name in ctx_rows
            ]
            return positions, texts
        quote_rows = self.store.chunk_quotes(document_id, version)
        return [pos for pos, _ in quote_rows], [quote for _, quote in quote_rows]

    def backfill_one_embedding(self, *, stop=None) -> bool:
        """Backfill vectors for at most one searchable completed version; intended for idle background execution."""
        if self.embed is None or (stop is not None and stop.is_set()):
            return False
        now = monotonic()
        expired = [key for key, until in self._embed_backfill_cooldowns.items() if until <= now]
        for key in expired:
            self._embed_backfill_cooldowns.pop(key, None)

        target = None
        for document_id, version, previous in self.store.embedding_backlog(self.embedding_id):
            if self._embed_backfill_cooldowns.get((document_id, version), 0.0) <= now:
                target = (document_id, version, previous)
                break
        if target is None:
            return False

        def _check_stop() -> None:
            if stop is not None and stop.is_set():
                raise _BackfillStopped

        document_id, version, previous = target
        try:
            _check_stop()
            positions, embed_texts = self._load_backfill_inputs(document_id, version)
            if not positions:
                self._embed_backfill_cooldowns[(document_id, version)] = monotonic() + _EMBED_BACKFILL_COOLDOWN_SECONDS
                log.warning(
                    'qa_embedding_backfill_empty document_id=%s version=v%s cooldown_s=%.0f',
                    document_id, version, _EMBED_BACKFILL_COOLDOWN_SECONDS,
                )
                return False
            _check_stop()
            vectors = self._vectors(
                embed_texts,
                keep=_check_stop if stop is not None else None,
                allow_partial=True,
            )
            _check_stop()
            all_embedded = bool(vectors) and len(vectors) == len(positions) and all(v is not None for v in vectors)
            if not all_embedded:
                self._embed_backfill_cooldowns[(document_id, version)] = monotonic() + _EMBED_BACKFILL_COOLDOWN_SECONDS
                log.warning(
                    'qa_embedding_backfill_partial document_id=%s version=v%s embedded=%d/%d cooldown_s=%.0f',
                    document_id, version, sum(v is not None for v in vectors), len(positions),
                    _EMBED_BACKFILL_COOLDOWN_SECONDS,
                )
                return False
            pairs = list(zip(positions, vectors))
            stored = self.store.set_embeddings(
                document_id, version, previous, self.embedding_id, pairs,
            )
        except _BackfillStopped:
            log.info(
                'qa_embedding_backfill_interrupted document_id=%s version=v%s',
                document_id, version,
            )
            return False
        except Exception as exc:
            self._embed_backfill_cooldowns[(document_id, version)] = monotonic() + _EMBED_BACKFILL_COOLDOWN_SECONDS
            status = getattr(exc, 'status_code', None)
            log.warning(
                'qa_embedding_backfill_failed document_id=%s version=v%s error=%s status=%s cooldown_s=%.0f',
                document_id, version, type(exc).__name__, status if status is not None else '-',
                _EMBED_BACKFILL_COOLDOWN_SECONDS,
            )
            return False

        if stored:
            self._embed_backfill_cooldowns.pop((document_id, version), None)
            log.info(
                'qa_embedding_backfill_done document_id=%s version=v%s chunks=%d',
                document_id, version, len(pairs),
            )
            return True
        log.info(
            'qa_embedding_backfill_skipped document_id=%s version=v%s reason=cas_conflict',
            document_id, version,
        )
        return False

    def backfill_embeddings(self):
        """Add vectors to searchable versions indexed without the configured embedding model."""
        if self.embed is None:
            raise ValueError('embeddings are not configured')
        result = {'embedded': 0, 'skipped': 0, 'failed': []}
        for document_id, version, previous in self.store.embedding_backlog(self.embedding_id):
            positions, embed_texts = self._load_backfill_inputs(document_id, version)
            try:
                vectors = self._vectors(embed_texts, allow_partial=True)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                log.warning(
                    'qa_embedding_backfill_failed document_id=%s version=v%s error=%s status=%s',
                    document_id, version, type(exc).__name__, status if status is not None else '-',
                )
                result['failed'].append(f'{document_id}/v{version}')
                continue
            all_embedded = bool(vectors) and len(vectors) == len(positions) and all(v is not None for v in vectors)
            if not all_embedded:
                log.warning(
                    'qa_embedding_backfill_partial document_id=%s version=v%s embedded=%d/%d',
                    document_id, version, sum(v is not None for v in vectors), len(positions),
                )
                result['failed'].append(f'{document_id}/v{version}')
                continue
            pairs = list(zip(positions, vectors))
            stored = self.store.set_embeddings(
                document_id, version, previous, self.embedding_id, pairs,
            )
            result['embedded' if stored else 'skipped'] += 1
        return result
