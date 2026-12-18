from array import array
from collections import OrderedDict
from contextlib import ExitStack, contextmanager, nullcontext
from copy import deepcopy
from functools import lru_cache
from heapq import nsmallest
import logging
import math
from math import log
import re
import struct
from threading import Event, Lock, Thread
from time import monotonic, sleep
from unicodedata import normalize
from uuid import uuid4

_log = logging.getLogger(__name__)

try:
    import numpy as np
except ImportError:
    np = None

_dot = getattr(math, 'sumprod', lambda a, b: sum(x * y for x, y in zip(a, b)))
from sqlalchemy import (
    JSON, Boolean, Column, Index, Integer, MetaData, String, Table, Text,
    UniqueConstraint, bindparam, case, create_engine, event, false, func,
    insert, inspect, or_, select, text, true, tuple_, update,
)
from sqlalchemy.dialects.mysql import VARCHAR as MYSQL_VARCHAR
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import StaticPool

from preflight_ai.platform import qa_sync_ledger
from preflight_ai.platform.db_compat import (
    EPOCH_FLOAT,
    LONG_BLOB,
    LONG_TEXT,
    audit_columns,
    db_now,
    deleted_column,
    dialect_flags,
    ensure_index,
    insert_ignore,
    is_server_dialect,
    normalize_database_url,
    release_shared_engine,
    schema_lock,
    server_engine_kwargs,
    shared_server_engine,
    supports_skip_locked,
    surrogate_pk,
)
from preflight_ai.platform.qa_sync_ledger import WORKER_WAKE_CHANNEL, pg_notify
from preflight_ai.platform.wakeup import TOPIC_QA_WORK, notify_wakeup


metadata = MetaData()
qa_sync_ledger.prepare(metadata)
documents = Table(
    'icc_ai_qa_document', metadata,
    surrogate_pk('qa_doc_id', '知识文档主键ID'),
    Column('document_id', String(128), nullable=False, comment='外部业务文档唯一标识'),
    Column('latest_version', Integer, nullable=False, comment='最新已同步版本号'),
    Column('disabled_through', Integer, nullable=False, default=0, server_default=text('0'), comment='历史停用截止版本号（旧协议兼容）'),
    Column('active_version', Integer, nullable=True, comment='当前检索生效版本号（未生效为NULL）'),
    Column('enabled', Boolean, nullable=False, default=True, server_default=true(), comment='启用状态：0停用/1启用'),
    *audit_columns(include_deleted=False),
    deleted_column('删除标记：0未删除/1已删除'),
    UniqueConstraint('document_id', name='UK_AI_QA_DOC_UID'),
    comment='算法问答知识文档主表',
)
versions = Table(
    'icc_ai_qa_version', metadata,
    surrogate_pk('qa_version_id', '文档版本主键ID'),
    Column('document_id', String(128), nullable=False, comment='关联知识文档业务标识'),
    Column('version', Integer, nullable=False, comment='文档递增版本号'),
    Column('body', JSON, nullable=False, comment='文档原始元数据JSON（文件名、原件URL等）'),
    Column('display_name', Text, nullable=True, comment='文档展示文件名'),
    Column('category', Text, nullable=True, comment='文档业务分类名称'),
    Column('actual_format', String(8), nullable=True, comment='原件探测实际格式（pdf/docx/doc/md/txt）'),
    Column(
        'status',
        String(16),
        nullable=False,
        comment='索引处理状态（pending待处理/processing处理中/completed已完成/failed失败/superseded已取代/disabled已停用/deleting清理中）',
    ),
    Column('error', JSON(none_as_null=True), nullable=True, comment='索引失败错误信息JSON'),
    Column('queued_at', EPOCH_FLOAT, nullable=False, comment='入队处理Unix时间戳(秒)'),
    Column('lease', String(32), nullable=True, comment='当前处理Worker租约UUID'),
    Column('lease_until', EPOCH_FLOAT, nullable=True, comment='Worker处理租约到期Unix时间戳(秒)'),
    Column('embedding_id', String(512), nullable=True, comment='向量化模型配置标识'),
    Column('dimensions', Integer, nullable=True, comment='向量维度数'),
    Column('chunk_count', Integer, nullable=True, comment='文档切片总数'),
    Column('total_chars', Integer, nullable=True, comment='切片累计总字符数'),
    Column('postings_ready', Boolean, nullable=False, default=False, server_default=false(), comment='倒排索引就绪标记：0未就绪/1已就绪'),
    Column('updated_at', EPOCH_FLOAT, nullable=True, comment='状态最后更新Unix时间戳(秒)'),
    *audit_columns(),
    UniqueConstraint('document_id', 'version', name='UK_AI_QA_VER_KEY'),
    comment='算法问答知识文档版本表',
)
chunks = Table(
    'icc_ai_qa_chunk', metadata,
    surrogate_pk('qa_chunk_id', '文档切片主键ID'),
    Column('document_id', String(128), nullable=False, comment='关联知识文档业务标识'),
    Column('version', Integer, nullable=False, comment='关联文档版本号'),
    Column('position', Integer, nullable=False, comment='切片在文档内的顺序序号（从0开始）'),
    Column('quote', LONG_TEXT, nullable=False, comment='切片原文正文内容'),
    Column('locator', JSON, nullable=False, comment='切片出处定位信息JSON（页码、章节、条款等）'),
    Column('terms', LONG_TEXT, nullable=False, comment='切片分词与检索词项串'),
    Column('embedding', JSON(none_as_null=True), nullable=True, comment='切片向量JSON数组（pgvector兼容保留）'),
    Column('embedding_blob', LONG_BLOB, nullable=True, comment='切片紧凑float32二进制向量数据'),
    *audit_columns(),
    UniqueConstraint('document_id', 'version', 'position', name='UK_AI_QA_CHK_KEY'),
    comment='算法问答知识文档切片表',
)
postings = Table(
    'icc_ai_qa_posting', metadata,
    surrogate_pk('qa_posting_id', '倒排记录主键ID'),
    Column(
        'term',
        String(64).with_variant(MYSQL_VARCHAR(64, collation='utf8mb4_bin'), 'mysql'),
        nullable=False,
        comment='倒排检索词项（MySQL二进制校对区分大小写）',
    ),
    Column('document_id', String(128), nullable=False, comment='关联知识文档业务标识'),
    Column('version', Integer, nullable=False, comment='关联文档版本号'),
    Column('position', Integer, nullable=False, comment='关联切片顺序序号'),
    Column('tf', Integer, nullable=False, default=1, server_default=text('1'), comment='词项在当前切片中的词频TF'),
    Column('in_section', Boolean, nullable=False, default=False, server_default=false(), comment='词项是否命中章节标题：0否/1是'),
    *audit_columns(),
    UniqueConstraint('term', 'document_id', 'version', 'position', name='UK_AI_QA_POST_KEY'),
    comment='算法问答关键词倒排索引表',
)
Index('IDX_AI_QA_POST_DOC_VER', postings.c.document_id, postings.c.version)
outbox = Table(
    'icc_ai_qa_outbox', metadata,
    surrogate_pk('qa_outbox_id', '文档回调发件箱主键ID'),
    Column('document_id', String(128), nullable=False, comment='关联知识文档业务标识'),
    Column('version', Integer, nullable=False, comment='关联文档版本号'),
    Column('status', String(16), nullable=False, comment='回调通知状态（processing处理中/completed已完成/failed失败）'),
    Column('payload', JSON, nullable=False, comment='回调通知请求体JSON'),
    Column('ready_at', EPOCH_FLOAT, nullable=True, comment='下次可发送Unix时间戳(秒)，NULL表示已送达或终止'),
    Column('attempts', Integer, nullable=False, default=0, server_default=text('0'), comment='累计投递尝试次数'),
    Column('lease', String(32), nullable=True, comment='当前发送Worker租约UUID'),
    Column('lease_until', EPOCH_FLOAT, nullable=True, comment='发送租约到期Unix时间戳(秒)'),
    *audit_columns(),
    UniqueConstraint('document_id', 'version', 'status', name='UK_AI_QA_OB_KEY'),
    comment='算法问答文档状态回调发件箱表',
)

_VER_DOC_ON = versions.c.document_id == documents.c.document_id
_CHK_VER_ON = (chunks.c.document_id == versions.c.document_id) & (chunks.c.version == versions.c.version)
_POSTING_UK = (postings.c.term, postings.c.document_id, postings.c.version, postings.c.position)
_OUTBOX_UK = (outbox.c.document_id, outbox.c.version, outbox.c.status)


def active_scope_query(*, include_workbench: bool = False):
    """Composable so a turn freezes document titles and the active FAQ set in one read."""
    del include_workbench
    title = func.coalesce(versions.c.display_name, versions.c.body['file_name'].as_string()).label('file_name')
    return select(versions.c.document_id, versions.c.version, title).join(documents, _VER_DOC_ON).where(
        documents.c.active_version == versions.c.version, documents.c.enabled, ~documents.c.deleted,
    ).order_by(versions.c.document_id)


_BM25_K1 = 1.5
_BM25_B = 0.75
_BM25_DELTA = 0.5
_PROXIMITY_MAX_GAP = 20
_TARGET_CHUNK_CHARS = 600
_BIGRAM_PREFIX = 'bg:'
_HEADER_PREFIX = 'hdr:'
_OVERLONG_NGRAM_PREFIX = 'ng:'
_BIGRAM_WEIGHT = 0.35
_HEADER_WEIGHT = 0.30
_OVERLONG_NGRAM_LEN = 32
_OVERLONG_NGRAM_STEP = 16
_OVERLONG_NGRAM_MAX = 8
_CLAUSE_REF = re.compile(r'(?<![a-z0-9.])\d+(?:\.\d+)+(?![a-z0-9]|\.[0-9])')
_CJK_RUN_RE = re.compile(r'[\u3400-\u9fff]+')
_FILE_EXT_RE = re.compile(r'\.(?:pdf|docx|doc|md|txt)$', re.IGNORECASE)


def _is_cjk(word: str) -> bool:
    return bool(word) and '\u3400' <= word[0] <= '\u9fff'


def _normalize_file_stem(file_name: str | None) -> str:
    if not file_name:
        return ''
    stem = _FILE_EXT_RE.sub('', str(file_name).strip())
    return normalize('NFKC', stem).casefold()


@lru_cache(maxsize=4096)
def _alnum_pattern(word: str):
    if '.' in word:
        return re.compile(r'(?<![a-z0-9.])' + re.escape(word) + r'(?![a-z0-9]|\.[0-9])')
    return re.compile(r'(?<![a-z0-9])' + re.escape(word) + r'(?![a-z0-9])')


def _get_cjk_tokenizer():
    """Lazily obtain the shared aviation jieba tokenizer so module import stays lightweight."""
    from preflight_ai.modules.qa.knowledge import _tokenizer

    return _tokenizer()


def _quote_cjk_token_stats(norm_quote: str) -> tuple[dict[str, int], dict[str, int]]:
    """Compute exact CJK token counts (including adjacent single-char 2-grams) and >=4-char subword counts."""
    exact_counts: dict[str, int] = {}
    subword_counts: dict[str, int] = {}
    if not norm_quote or not _CJK_RUN_RE.search(norm_quote):
        return exact_counts, subword_counts
    from preflight_ai.modules.qa.knowledge import _STOPWORDS

    tokenizer = _get_cjk_tokenizer()
    for match in _CJK_RUN_RE.finditer(norm_quote):
        run = match.group(0)
        singles: list[tuple[str, int, int]] = []
        for word, s, e in tokenizer.tokenize(run, mode='default', HMM=True):
            exact_counts[word] = exact_counts.get(word, 0) + 1
            if len(word) >= 4:
                for sub in tokenizer.cut_for_search(word):
                    if sub != word and len(sub) >= 2:
                        subword_counts[sub] = subword_counts.get(sub, 0) + 1
            elif len(word) == 1 and word not in _STOPWORDS:
                singles.append((word, s, e))
        for idx in range(len(singles) - 1):
            w1, _, e1 = singles[idx]
            w2, s2, _ = singles[idx + 1]
            if e1 == s2:
                gram = w1 + w2
                if gram not in _STOPWORDS:
                    exact_counts[gram] = exact_counts.get(gram, 0) + 1
    return exact_counts, subword_counts


def _term_spans(
    word: str,
    is_cjk: bool,
    pattern,
    norm_quote: str,
) -> list[tuple[int, int]]:
    if is_cjk:
        found: list[tuple[int, int]] = []
        start = 0
        wlen = len(word)
        while len(found) < 8:
            idx = norm_quote.find(word, start)
            if idx < 0:
                break
            found.append((idx, idx + wlen))
            start = idx + wlen
        return found
    return [(m.start(), m.end()) for m in pattern.finditer(norm_quote)]


def _min_span_gap(
    spans1: list[tuple[int, int]],
    spans2: list[tuple[int, int]],
) -> tuple[int | None, bool]:
    """Return (min_char_gap, in_query_order) between two span lists within _PROXIMITY_MAX_GAP."""
    best_gap: int | None = None
    best_ordered = False
    for s1, e1 in spans1:
        for s2, e2 in spans2:
            if s2 >= e1:
                gap = s2 - e1
                ordered = True
            elif s1 >= e2:
                gap = s1 - e2
                ordered = False
            else:
                continue
            if gap <= _PROXIMITY_MAX_GAP:
                if best_gap is None or gap < best_gap or (gap == best_gap and ordered and not best_ordered):
                    best_gap = gap
                    best_ordered = ordered
                    if gap == 0 and ordered:
                        return 0, True
    return best_gap, best_ordered


def _split_overlong_token(token: str) -> list[str]:
    """Split a >64-char token into bounded <=64-char n-grams so indexing and querying stay on the inverted index."""
    cleaned = token.strip()
    if not cleaned:
        return []
    if len(cleaned) <= _MAX_POSTING_TERM_LEN:
        return [cleaned]
    out: list[str] = []
    seen: set[str] = set()
    n = len(cleaned)
    for start in range(0, max(1, n - _OVERLONG_NGRAM_LEN + 1), _OVERLONG_NGRAM_STEP):
        gram = _OVERLONG_NGRAM_PREFIX + cleaned[start:start + _OVERLONG_NGRAM_LEN]
        if gram not in seen:
            seen.add(gram)
            out.append(gram)
            if len(out) >= _OVERLONG_NGRAM_MAX - 1:
                break
    tail = _OVERLONG_NGRAM_PREFIX + cleaned[-_OVERLONG_NGRAM_LEN:]
    if tail not in seen:
        out.append(tail)
    return out


def _normalize_query_terms(
    words,
    clause_refs=(),
    term_weights=None,
    fallback_parents=None,
) -> tuple[list[str], dict[str, float], dict[str, str]]:
    """Expand whitespace-containing or >64-char query words into posting-compatible terms."""
    weights_in = term_weights or {}
    parents_in = fallback_parents or {}
    out_words: list[str] = []
    seen: set[str] = set()
    out_weights: dict[str, float] = {}
    out_parents: dict[str, str] = {}

    for raw in (*words, *clause_refs):
        if not raw or not isinstance(raw, str):
            continue
        w_val = float(weights_in.get(raw, 1.0))
        p_val = parents_in.get(raw)
        pieces = raw.split() if ' ' in raw else [raw]
        for piece in pieces:
            expanded = _split_overlong_token(piece) if len(piece) > _MAX_POSTING_TERM_LEN else [piece]
            for tok in expanded:
                if not tok:
                    continue
                if tok not in seen:
                    seen.add(tok)
                    out_words.append(tok)
                    out_weights[tok] = w_val
                    if p_val:
                        out_parents[tok] = p_val
                elif w_val > out_weights.get(tok, 0.0):
                    out_weights[tok] = w_val
    return out_words, out_weights, out_parents


def _rank_sort_key(item):
    score, row = item[0], item[1]
    quality_dist = abs(len(row['quote']) - _TARGET_CHUNK_CHARS)
    return (-round(score, 9), quality_dist, row['document_id'], row['version'], row['position'])


def _select_bm25_candidates(
    active_terms: list[tuple[str, int]],
    postings_by_term: dict[str, list[tuple[object, int, bool]]],
    doc_count: int,
    *,
    clause_ref_set: set[str],
    term_weights: dict[str, float] | None,
    limit: int,
    tie_key_fn,
) -> tuple[list[object], dict[object, dict[str, int]]]:
    """Unified L1/L2 BM25 candidate selection function so cold postings and warm cache choose identical candidates."""
    weights_map = term_weights or {}
    has_header_terms = any(word.startswith(_HEADER_PREFIX) for word, _ in active_terms)
    candidate_scores: dict[object, float] = {}
    forced_keys: set[object] = set()

    for word, df in active_terms:
        idf = log((doc_count - df + 0.5) / (df + 0.5) + 1.0)
        if word.startswith(_HEADER_PREFIX):
            weight = float(weights_map.get(word, _HEADER_WEIGHT))
            for key, _tf, _in_sec in postings_by_term[word]:
                candidate_scores[key] = candidate_scores.get(key, 0.0) + weight * idf
            continue
        if word.startswith(_BIGRAM_PREFIX):
            weight = float(weights_map.get(word, _BIGRAM_WEIGHT))
            for key, tf, _in_sec in postings_by_term[word]:
                tf_val = max(int(tf), 1)
                term_score = weight * idf * (((tf_val * (_BM25_K1 + 1.0)) / (tf_val + _BM25_K1)) + _BM25_DELTA)
                candidate_scores[key] = candidate_scores.get(key, 0.0) + term_score
            continue
        is_cjk = _is_cjk(word)
        base_weight = (0.5 if len(word) == 1 else 1.0 + 0.1 * min(len(word) - 2, 4)) if is_cjk else 1.0
        weight = base_weight * float(weights_map.get(word, 1.0))
        is_clause = word in clause_ref_set
        for key, tf, in_sec in postings_by_term[word]:
            tf_val = max(int(tf), 1)
            term_score = weight * idf * (((tf_val * (_BM25_K1 + 1.0)) / (tf_val + _BM25_K1)) + _BM25_DELTA)
            if not has_header_terms and in_sec and (not is_cjk or len(word) >= 2):
                term_score += _HEADER_WEIGHT * idf
            if is_clause:
                term_score += 12.0
                forced_keys.add(key)
            candidate_scores[key] = candidate_scores.get(key, 0.0) + term_score

    candidate_limit = max(limit * 15, 150)
    if len(candidate_scores) > candidate_limit:
        top_items = nsmallest(
            candidate_limit,
            candidate_scores.items(),
            key=lambda item: (-round(item[1], 9), tie_key_fn(item[0])),
        )
        top_keys = list(dict.fromkeys([key for key, _ in top_items] + sorted(forced_keys, key=tie_key_fn)))
    else:
        top_keys = list(candidate_scores.keys())

    top_key_set = set(top_keys)
    tf_by_key: dict[object, dict[str, int]] = {}
    for word, _ in active_terms:
        for key, tf, _ in postings_by_term[word]:
            if key in top_key_set:
                tf_by_key.setdefault(key, {})[word] = int(tf)
    return top_keys, tf_by_key


def _bm25_rank(
    rows,
    doc_count,
    total_chars,
    active_terms,
    *,
    query_text=None,
    clause_refs=(),
    term_weights=None,
    fallback_parents=None,
    limit: int | None = None,
    return_scores: bool = False,
    capped_terms=(),
):
    avg_chars = max(total_chars / max(doc_count, 1), 1.0)
    weights_map = term_weights or {}
    parents_map = fallback_parents or {}
    active_word_set = {word for word, _ in active_terms}
    capped_terms_set = frozenset(capped_terms) if capped_terms else ()

    primary_specs = []
    fallback_specs = []
    bigram_specs = []
    header_specs = []
    idf_by_word: dict[str, float] = {}
    spec_by_word: dict[str, tuple[bool, object]] = {}

    for word, df in active_terms:
        idf = log((doc_count - df + 0.5) / (df + 0.5) + 1.0)
        idf_by_word[word] = idf
        padded = f' {word} '
        if word.startswith(_HEADER_PREFIX):
            weight = float(weights_map.get(word, _HEADER_WEIGHT))
            header_specs.append((word, idf, weight, padded))
            continue
        if word.startswith(_BIGRAM_PREFIX):
            weight = float(weights_map.get(word, _BIGRAM_WEIGHT))
            bigram_specs.append((word, word[len(_BIGRAM_PREFIX):], idf, weight, padded))
            continue
        is_ngram = word.startswith(_OVERLONG_NGRAM_PREFIX)
        is_cjk = False if is_ngram else _is_cjk(word)
        base_weight = (0.5 if len(word) == 1 else 1.0 + 0.1 * min(len(word) - 2, 4)) if is_cjk else 1.0
        mult = float(weights_map.get(word, 1.0))
        weight = base_weight * mult
        pattern = None if (is_cjk or is_ngram) else _alnum_pattern(word)
        spec_by_word[word] = (is_cjk, pattern)
        parent = parents_map.get(word)
        if parent:
            fallback_specs.append((word, is_cjk, pattern, idf, weight, parent, padded))
        else:
            primary_specs.append((word, is_cjk, pattern, idf, weight, padded))

    norm_query = normalize('NFKC', query_text).casefold() if query_text else ''
    if not clause_refs:
        if norm_query:
            clause_refs = tuple(dict.fromkeys(_CLAUSE_REF.findall(norm_query)))
        else:
            clause_refs = tuple(word for word, _ in active_terms if _CLAUSE_REF.fullmatch(word))

    from preflight_ai.modules.qa.text_utils import (
        extract_num_unit_pairs, is_pure_num_unit_query, num_unit_match_pattern,
    )
    # ponytail: exact num+unit matching runs inside _bm25_rank over candidate rows; if corpus exceeds 10k chunks with >450 co-occurring rows, add dedicated `nu:` postings.
    num_unit_specs = [
        (num, unit, num_unit_match_pattern(num, unit))
        for num, unit in (extract_num_unit_pairs(norm_query) if norm_query else ())
    ]
    pure_num_unit = bool(num_unit_specs) and is_pure_num_unit_query(norm_query)

    # Build adjacent primary concept pairs for exact phrase & proximity (<= 20 chars) boosting.
    primary_words = [spec[0] for spec in primary_specs if not spec[0].startswith(_OVERLONG_NGRAM_PREFIX)]
    concept_words = [
        w for w in primary_words
        if (not _is_cjk(w) or len(w) >= 2) and float(weights_map.get(w, 1.0)) >= 0.5
    ]
    concept_total = len(concept_words) + len({p for *_, p, _ in fallback_specs if p not in active_word_set})
    if concept_total <= 0:
        concept_total = len(primary_specs)

    phrase_pairs = []
    for i in range(len(primary_words) - 1):
        w1, w2 = primary_words[i], primary_words[i + 1]
        if (len(w1) < 2 and not w1.isdigit()) or len(w2) < 2 or w1 in w2 or w2 in w1:
            continue
        if float(weights_map.get(w1, 1.0)) < 0.5 or float(weights_map.get(w2, 1.0)) < 0.5:
            continue
        is_cjk1, pat1 = spec_by_word[w1]
        is_cjk2, pat2 = spec_by_word[w2]
        phrase_pairs.append((w1, is_cjk1, pat1, w2, is_cjk2, pat2, min(idf_by_word[w1], idf_by_word[w2])))

    has_header_specs = bool(header_specs)
    scored_raw: list[tuple[float, dict, str, set[str], bool]] = []
    for row in rows:
        quote = row['quote']
        norm_quote = row.get('_norm_quote')
        if norm_quote is None:
            norm_quote = normalize('NFKC', quote).casefold()
        posting_tf = row.get('_posting_tf')
        cjk_counts = None
        cjk_sub_counts = None
        if posting_tf is None:
            cjk_counts = row.get('_cjk_counts')
            cjk_sub_counts = row.get('_cjk_sub_counts')
            if cjk_counts is None or cjk_sub_counts is None:
                cjk_counts, cjk_sub_counts = _quote_cjk_token_stats(norm_quote)

        terms_set = row.get('_terms_set')
        terms_str = row['terms']
        dl_norm = _BM25_K1 * (1.0 - _BM25_B + _BM25_B * (max(len(quote), 1) / avg_chars))
        norm_section = row.get('_norm_section')
        norm_clause = row.get('_norm_clause')
        norm_title = row.get('_norm_file_name')
        if norm_section is None or norm_clause is None:
            locator = row['locator'] or {}
            norm_section = normalize('NFKC', str(locator.get('section') or '')).casefold()
            norm_clause = normalize('NFKC', str(locator.get('clause') or '')).strip().casefold()
        if norm_title is None:
            body = row.get('body') or {}
            norm_title = _normalize_file_stem(row.get('display_name') or body.get('file_name'))

        bm25_core = 0.0
        field_boost = 0.0
        matched_primaries: set[str] = set()
        matched_concepts = 0.0

        for word, is_cjk, pattern, idf, weight, padded in primary_specs:
            is_ngram = word.startswith(_OVERLONG_NGRAM_PREFIX)
            if posting_tf is not None:
                raw_tf = posting_tf.get(word)
                if raw_tf is None:
                    if not capped_terms_set or word not in capped_terms_set or padded not in terms_str:
                        continue
                    if is_ngram:
                        tf = norm_quote.count(word[len(_OVERLONG_NGRAM_PREFIX):])
                    else:
                        tf = norm_quote.count(word) if is_cjk else len(pattern.findall(norm_quote))
                    in_quote = tf > 0
                    eff_tf = tf if in_quote else 1
                else:
                    eff_tf = raw_tf if raw_tf > 1 else 1
                    if raw_tf > 1:
                        in_quote = True
                    elif is_ngram:
                        in_quote = word[len(_OVERLONG_NGRAM_PREFIX):] in norm_quote
                    elif (is_cjk and len(word) >= 3) or (not is_cjk and len(word) >= 4):
                        in_quote = (word in norm_quote) if is_cjk else bool(pattern.search(norm_quote))
                    else:
                        in_quote = False
            else:
                if terms_set is not None:
                    if word not in terms_set:
                        continue
                elif padded not in terms_str:
                    continue
                if is_ngram:
                    tf = norm_quote.count(word[len(_OVERLONG_NGRAM_PREFIX):])
                elif is_cjk:
                    tf = cjk_counts.get(word, 0)
                    if tf == 0:
                        tf = cjk_sub_counts.get(word, 0)
                else:
                    tf = len(pattern.findall(norm_quote))
                in_quote = tf > 0
                eff_tf = tf if in_quote else 1
            bm25_core += weight * idf * (((eff_tf * (_BM25_K1 + 1.0)) / (eff_tf + dl_norm)) + _BM25_DELTA)
            matched_primaries.add(word)
            if not is_ngram and (not is_cjk or len(word) >= 2) and float(weights_map.get(word, 1.0)) >= 0.5:
                matched_concepts += 1.0
            if not is_ngram and in_quote and ((is_cjk and len(word) >= 3) or (not is_cjk and len(word) >= 4)):
                field_boost += 0.4 * idf * min(len(word) / 4.0, 2.0)
            if not has_header_specs and not is_ngram and (not is_cjk or len(word) >= 2):
                matched_hdr = False
                if norm_section:
                    matched_hdr = (word in norm_section) if is_cjk else bool(pattern.search(norm_section))
                if not matched_hdr and norm_title:
                    matched_hdr = (word in norm_title) if is_cjk else bool(pattern.search(norm_title))
                if matched_hdr:
                    field_boost += _HEADER_WEIGHT * idf

        # Evaluate fallback subwords & synonyms ONLY when their parent concept did not match (prevents double stacking).
        best_fallback_by_parent: dict[str, tuple[float, float]] = {}
        for word, is_cjk, pattern, idf, weight, parent, padded in fallback_specs:
            if parent in matched_primaries:
                continue
            if posting_tf is not None:
                raw_tf = posting_tf.get(word)
                if raw_tf is None:
                    if not capped_terms_set or word not in capped_terms_set or padded not in terms_str:
                        continue
                    tf = norm_quote.count(word) if is_cjk else len(pattern.findall(norm_quote))
                    eff_tf = tf if tf > 0 else 1
                else:
                    eff_tf = raw_tf if raw_tf > 1 else 1
            else:
                if terms_set is not None:
                    if word not in terms_set:
                        continue
                elif padded not in terms_str:
                    continue
                if is_cjk:
                    tf = cjk_counts.get(word, 0) or cjk_sub_counts.get(word, 0)
                else:
                    tf = len(pattern.findall(norm_quote))
                eff_tf = tf if tf > 0 else 1
            sub_score = weight * idf * (((eff_tf * (_BM25_K1 + 1.0)) / (eff_tf + dl_norm)) + _BM25_DELTA)
            sub_field = 0.0
            if not has_header_specs and (not is_cjk or len(word) >= 2) and norm_section:
                in_section = (word in norm_section) if is_cjk else bool(pattern.search(norm_section))
                if in_section:
                    sub_field = _HEADER_WEIGHT * 0.5 * idf
            prev_best = best_fallback_by_parent.get(parent)
            if prev_best is None or (sub_score + sub_field) > (prev_best[0] + prev_best[1]):
                best_fallback_by_parent[parent] = (sub_score, sub_field)
        for sub_score, sub_field in best_fallback_by_parent.values():
            bm25_core += sub_score
            field_boost += sub_field
            matched_concepts += 0.75

        # Separate title/section heading matches (`hdr:` tokens, weight 0.30).
        for word, idf, weight, padded in header_specs:
            if posting_tf is not None:
                if word not in posting_tf:
                    if not capped_terms_set or word not in capped_terms_set or padded not in terms_str:
                        continue
            elif terms_set is not None:
                if word not in terms_set:
                    continue
            elif padded not in terms_str:
                continue
            field_boost += weight * idf
        # Exact section-title match (never filename) prioritizes the exact chapter/section requested by the user.
        if norm_section and norm_query and len(norm_query) >= 4 and norm_query in norm_section:
            field_boost += 2.5 * sum(idf_by_word.get(w, 0.0) for w in primary_words)

        # CJK bigram fallback channel (`bg:` tokens, weight 0.35) for OOV / segmentation recall.
        # Skip bigrams already covered inside an exact matched primary word so bigrams never double-stack exact hits.
        bg_score = 0.0
        if bigram_specs:
            matched_cjk_primaries = [w for w in matched_primaries if _is_cjk(w) and len(w) >= 2]
            for word, gram, idf, weight, padded in bigram_specs:
                if matched_cjk_primaries and any(gram in pw for pw in matched_cjk_primaries):
                    continue
                if posting_tf is not None:
                    raw_tf = posting_tf.get(word)
                    if raw_tf is None:
                        if not capped_terms_set or word not in capped_terms_set or padded not in terms_str:
                            continue
                        eff_tf = max(norm_quote.count(gram), 1)
                    else:
                        eff_tf = raw_tf if raw_tf > 1 else 1
                else:
                    if terms_set is not None:
                        if word not in terms_set:
                            continue
                    elif padded not in terms_str:
                        continue
                    eff_tf = max(norm_quote.count(gram), 1)
                bg_score += weight * idf * (((eff_tf * (_BM25_K1 + 1.0)) / (eff_tf + dl_norm)) + _BM25_DELTA)

        # Query Coordination Factor: reward chunks covering more distinct query concepts over single-term spam.
        if concept_total >= 2 and bm25_core > 0.0:
            coord = min(1.0, matched_concepts / concept_total)
            coord_mult = 0.50 + 0.50 * (coord ** 0.75)
            score = bm25_core * coord_mult + bg_score + field_boost
        else:
            score = bm25_core + bg_score + field_boost

        if clause_refs and norm_clause:
            clause_nums = set(_CLAUSE_REF.findall(norm_clause))
            for ref in clause_refs:
                if ref == norm_clause or ref in clause_nums:
                    score += 12.0
                elif any(num.startswith(ref + '.') for num in clause_nums):
                    score += 3.0
                elif any(ref.startswith(num + '.') for num in clause_nums):
                    score += 1.5

        matched_num_unit = False
        if num_unit_specs:
            for _num, _unit, nu_pat in num_unit_specs:
                if nu_pat.search(norm_quote):
                    score += 12.0
                    matched_num_unit = True

        scored_raw.append((score, row, norm_quote, matched_primaries, matched_num_unit))

    if pure_num_unit and any(item[4] for item in scored_raw):
        scored = [item[:4] for item in scored_raw if item[4]]
    else:
        scored = [item[:4] for item in scored_raw]
    scored.sort(key=_rank_sort_key)

    # Proximity & adjacent phrase boost: pure-C span lookup (zero jieba!) with exact upper-bound pruning.
    if phrase_pairs and scored:
        max_prox = sum(1.5 * pair[6] for pair in phrase_pairs)
        if limit is not None and limit > 0:
            prox_limit = max(limit * 4, 48)
            cutoff = scored[limit - 1][0] if len(scored) >= limit else float('-inf')
        else:
            prox_limit = 500
            cutoff = float('-inf')
        limit_idx = min(len(scored), prox_limit)
        boosted = False
        for i in range(limit_idx):
            score, row, norm_quote, matched_primaries = scored[i]
            if score + max_prox < cutoff:
                break
            active_pairs = [
                pair for pair in phrase_pairs
                if pair[0] in matched_primaries and pair[3] in matched_primaries
            ]
            if not active_pairs:
                continue
            if cutoff != float('-inf'):
                row_max_prox = sum(1.5 * pair[6] for pair in active_pairs)
                if score + row_max_prox < cutoff:
                    continue
            span_cache: dict[str, list[tuple[int, int]]] = {}
            prox_bonus = 0.0
            for w1, is_cjk1, pat1, w2, is_cjk2, pat2, pair_idf in active_pairs:
                spans1 = span_cache.get(w1)
                if spans1 is None:
                    spans1 = _term_spans(w1, is_cjk1, pat1, norm_quote)
                    span_cache[w1] = spans1
                if not spans1:
                    continue
                spans2 = span_cache.get(w2)
                if spans2 is None:
                    spans2 = _term_spans(w2, is_cjk2, pat2, norm_quote)
                    span_cache[w2] = spans2
                if not spans2:
                    continue
                min_gap, ordered = _min_span_gap(spans1, spans2)
                if min_gap is not None:
                    if min_gap <= 1 and ordered:
                        prox_bonus += 1.5 * pair_idf
                    else:
                        order_factor = 1.0 if ordered else 0.8
                        prox_bonus += order_factor * pair_idf * max(0.15, 1.0 - min_gap / 24.0)
            if prox_bonus:
                scored[i] = (score + prox_bonus, row, norm_quote, matched_primaries)
                boosted = True
        if boosted:
            scored.sort(key=_rank_sort_key)

    if return_scores:
        return [(item[0], item[1]) for item in scored]
    return [item[1] for item in scored]


_MAX_OUTBOX_ATTEMPTS = 20
_CHUNK_INSERT_BATCH = 256
_STAGE_COMMIT_BATCH = 100
_GC_DELETE_BATCH = 100
_POSTING_INSERT_BATCH = 1000
_EMBED_UPDATE_BATCH = 128
_EMBED_UPDATE_MAX_BYTES = 1_500_000
_PK_FETCH_BATCH = 500
_MAX_POSTING_TERM_LEN = 64
_POSTING_HIGH_DF_CORPUS_THRESHOLD = 1000
_POSTING_HIGH_DF_CAP = 2000
_VEC_CACHE_MAX_FLOATS = 64_000_000
_LEX_CACHE_MAX_CHUNKS = 12_000
_LEX_CACHE_MAX_POSTINGS = 5_000_000
_LOAD_LOCKS_PRUNE_THRESHOLD = 4096
_SCHEMA_CAPS_RECHECK_SECONDS = 5.0
_GC_DEADLOCK_MAX_RETRIES = 3


def _pack_embedding(vec) -> bytes | None:
    """Pack a numeric vector into little-endian IEEE-754 float32 bytes."""
    if vec is None or isinstance(vec, (str, bytes, bytearray, memoryview)):
        return None
    if len(vec) == 0:
        return None
    if np is not None:
        arr = np.asarray(vec, dtype='<f4')
        if arr.ndim != 1 or arr.size == 0:
            return None
        return arr.tobytes()
    return struct.pack(f'<{len(vec)}f', *vec)


def _unpack_embedding(blob, dims: int | None = None):
    """Unpack little-endian IEEE-754 float32 bytes with zero-copy numpy or stdlib struct fallback."""
    if blob is None:
        return None
    nbytes = len(blob)
    if dims is not None:
        if dims <= 0 or nbytes != dims * 4:
            return None
    elif nbytes == 0 or nbytes % 4 != 0:
        return None
    if np is not None:
        return np.frombuffer(blob, dtype='<f4')
    return list(struct.unpack(f'<{nbytes // 4}f', blob))


def _prepare_chunk_row(document_id, version, position, record, *, has_blob: bool, keep_json: bool) -> dict:
    row = dict(record, document_id=document_id, version=version, position=position)
    if has_blob:
        blob = _pack_embedding(row.get('embedding'))
        row['embedding_blob'] = blob
        if blob is not None and not keep_json:
            row['embedding'] = None
    return row


def _extract_chunk_posting_tuples(
    record: dict,
    *,
    norm_quote: str | None = None,
    cjk_counts: dict[str, int] | None = None,
    cjk_sub_counts: dict[str, int] | None = None,
    norm_section: str | None = None,
) -> list[tuple[str, int, bool]]:
    """Shared posting-tuple builder used identically by L2 DB postings and L1 in-memory lexical cache."""
    terms_text = record.get('terms') or ''
    tokens: set[str] = set()
    for raw_tok in terms_text.split():
        if not raw_tok:
            continue
        if len(raw_tok) <= _MAX_POSTING_TERM_LEN:
            tokens.add(raw_tok)
        else:
            tokens.update(_split_overlong_token(raw_tok))
    if not tokens:
        return []
    if norm_quote is None:
        norm_quote = normalize('NFKC', record.get('quote') or '').casefold()
    if cjk_counts is None or cjk_sub_counts is None:
        cjk_counts, cjk_sub_counts = _quote_cjk_token_stats(norm_quote)
    if norm_section is None:
        locator = record.get('locator') or {}
        norm_section = normalize('NFKC', str(locator.get('section') or '')).casefold()
    out: list[tuple[str, int, bool]] = []
    for token in sorted(tokens):
        if token.startswith(_HEADER_PREFIX):
            out.append((token, 1, True))
        elif token.startswith(_BIGRAM_PREFIX):
            gram = token[len(_BIGRAM_PREFIX):]
            tf = norm_quote.count(gram)
            out.append((token, max(int(tf), 1), False))
        elif token.startswith(_OVERLONG_NGRAM_PREFIX):
            seg = token[len(_OVERLONG_NGRAM_PREFIX):]
            tf = norm_quote.count(seg)
            in_sec = bool(norm_section and seg in norm_section)
            out.append((token, max(int(tf), 1), in_sec))
        else:
            is_cjk = _is_cjk(token)
            if is_cjk:
                tf = cjk_counts.get(token, 0) or cjk_sub_counts.get(token, 0)
                in_sec = bool(norm_section and len(token) >= 2 and token in norm_section)
            else:
                pattern = _alnum_pattern(token)
                tf = len(pattern.findall(norm_quote))
                in_sec = bool(norm_section and pattern.search(norm_section))
            out.append((token, max(int(tf), 1), in_sec))
    return out


def _build_posting_rows(document_id: str, version: int, records) -> list[dict]:
    """Extract deduplicated inverted-index posting rows with accurate token TF and section-hit flags."""
    rows: list[dict] = []
    for idx, record in enumerate(records):
        position = record['position'] if 'position' in record else idx
        for token, tf, in_sec in _extract_chunk_posting_tuples(record):
            rows.append({
                'term': token,
                'document_id': document_id,
                'version': version,
                'position': position,
                'tf': tf,
                'in_section': in_sec,
            })
    return rows


def _replace_postings(conn, document_id: str, version: int, records) -> None:
    conn.execute(postings.delete().where(*_key(postings, document_id, version)))
    posting_rows = _build_posting_rows(document_id, version, records)
    for offset in range(0, len(posting_rows), _POSTING_INSERT_BATCH):
        batch = posting_rows[offset:offset + _POSTING_INSERT_BATCH]
        if batch:
            conn.execute(insert_ignore(conn, postings, batch, index_elements=_POSTING_UK))


def _set_sqlite_busy_timeout(dbapi_conn, _record):
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute('PRAGMA busy_timeout=5000')
    finally:
        cursor.close()


def _public_row(row):
    return {
        'document_id': row['document_id'],
        'version': row['version'],
        'position': row['position'],
        'quote': row['quote'],
        'locator': deepcopy(row['locator']),
        'body': deepcopy(row['body']),
    }


def _build_lexical_version(raw_rows):
    entries = []
    postings_map: dict[str, list[tuple[int, int, bool]]] = {}
    total_chars = 0
    for idx, row in enumerate(raw_rows):
        quote = row['quote']
        total_chars += len(quote)
        locator = row['locator'] or {}
        body = row['body'] or {}
        norm_quote = normalize('NFKC', quote).casefold()
        norm_section = normalize('NFKC', str(locator.get('section') or '')).casefold()
        cjk_counts, cjk_sub_counts = _quote_cjk_token_stats(norm_quote)
        posting_tuples = _extract_chunk_posting_tuples(
            row,
            norm_quote=norm_quote,
            cjk_counts=cjk_counts,
            cjk_sub_counts=cjk_sub_counts,
            norm_section=norm_section,
        )
        terms_set = frozenset(tok for tok, _, _ in posting_tuples)
        entry = {
            'document_id': row['document_id'],
            'version': row['version'],
            'position': row['position'],
            'quote': quote,
            'locator': row['locator'],
            'body': row['body'],
            'terms': row['terms'],
            '_terms_set': terms_set,
            '_norm_quote': norm_quote,
            '_norm_section': norm_section,
            '_norm_clause': normalize('NFKC', str(locator.get('clause') or '')).strip().casefold(),
            '_norm_file_name': _normalize_file_stem(row.get('display_name') or body.get('file_name')),
            '_cjk_counts': cjk_counts,
            '_cjk_sub_counts': cjk_sub_counts,
        }
        entries.append(entry)
        for token, tf, in_sec in posting_tuples:
            postings_map.setdefault(token, []).append((idx, tf, in_sec))
    return {
        'count': len(entries),
        'posting_count': sum(len(v) for v in postings_map.values()),
        'total_chars': total_chars,
        'rows': tuple(entries),
        'postings': {k: tuple(v) for k, v in postings_map.items()},
    }


def _key(table, document_id, version):
    return (table.c.document_id == document_id, table.c.version == version)


def _version_key(table, row):
    pk_cols = list(table.primary_key.columns)
    if pk_cols and all(col.name in row and row[col.name] is not None for col in pk_cols):
        return [col == row[col.name] for col in pk_cols]
    if table is outbox:
        return [
            outbox.c.document_id == row['document_id'],
            outbox.c.version == row['version'],
            outbox.c.status == row['status'],
        ]
    return [table.c.document_id == row['document_id'], table.c.version == row['version']]


def _is_mysql_duplicate_column_error(exc: Exception) -> bool:
    orig = getattr(exc, 'orig', exc)
    args = getattr(orig, 'args', ())
    if args and args[0] == 1060:
        return True
    msg = str(orig).lower()
    return '1060' in msg and 'duplicate column name' in msg


def _is_mysql_table_exists_error(exc: Exception) -> bool:
    orig = getattr(exc, 'orig', exc)
    args = getattr(orig, 'args', ())
    if args and args[0] == 1050:
        return True
    msg = str(orig).lower()
    return '1050' in msg and 'already exists' in msg


def _is_mysql_deadlock_error(exc: Exception) -> bool:
    orig = getattr(exc, 'orig', exc)
    args = getattr(orig, 'args', ())
    if args and args[0] == 1213:
        return True
    msg = str(orig).lower()
    return '1213' in msg or 'deadlock' in msg


class IndexStore:
    max_outbox_attempts = _MAX_OUTBOX_ATTEMPTS

    def __init__(self, database_url, *, initialize=False, engine=None, role: str = 'default'):
        self._connection_lock = nullcontext()
        self._in_memory_sqlite = False
        self._owns_engine = False
        self._shared_engine = False
        self._created_engine = None
        if engine is not None:
            self.engine = engine
        else:
            normalized = normalize_database_url(database_url)
            url = make_url(normalized)
            self._in_memory_sqlite = url.get_backend_name() == 'sqlite' and url.database in (None, '', ':memory:')
            if self._in_memory_sqlite:
                # An in-memory database shares a single connection, including its transaction state.
                self._connection_lock = Lock()
                options = server_engine_kwargs(normalized, json_serializer=qa_sync_ledger.json_text)
                options.update(poolclass=StaticPool, connect_args={'check_same_thread': False})
                self.engine = create_engine(url, **options)
                self._owns_engine = True
            elif is_server_dialect(url):
                self.engine = shared_server_engine(
                    normalized, role=role, json_serializer=qa_sync_ledger.json_text,
                )
                self._owns_engine = True
                self._shared_engine = True
            else:
                options = server_engine_kwargs(normalized, json_serializer=qa_sync_ledger.json_text)
                self.engine = create_engine(url, **options)
                self._owns_engine = True
            self._created_engine = self.engine
        self.postgres, self.mysql, self.sqlite = dialect_flags(self.engine)
        self.server_db = self.postgres or self.mysql
        if self.sqlite and not self._in_memory_sqlite and self._owns_engine:
            event.listen(self.engine, 'connect', _set_sqlite_busy_timeout)
        self._init_runtime_state()
        if initialize:
            self.initialize()

    def _init_runtime_state(self):
        if not hasattr(self, '_schema_caps_lock'):
            self._schema_caps_lock = Lock()
            self._schema_caps = None
            self._schema_caps_checked_at = 0.0
        if not hasattr(self, '_schema_caps_checked_at'):
            self._schema_caps_checked_at = 0.0
        if not hasattr(self, '_cache_lock'):
            self._cache_lock = Lock()
            self._vec_cache = OrderedDict()
            self._vec_cache_floats = 0
            self._lex_cache = OrderedDict()
            self._lex_cache_chunks = 0
            self._lex_cache_postings = 0
            self._lex_epoch: dict[tuple[str, int], int] = {}
            self._lex_oversized: set[tuple[str, int]] = set()
            self._lex_ver_postings: dict[tuple[str, int], int] = {}
        if not hasattr(self, '_lex_cache_postings'):
            self._lex_cache_postings = 0
        if not hasattr(self, '_lex_epoch'):
            self._lex_epoch = {}
        if not hasattr(self, '_lex_oversized'):
            self._lex_oversized = set()
        if not hasattr(self, '_lex_ver_postings'):
            self._lex_ver_postings = {}
        if not hasattr(self, '_load_locks_guard'):
            self._load_locks_guard = Lock()
            self._load_locks: dict[tuple, Lock] = {}
        if not hasattr(self, '_lex_warm_lock'):
            self._lex_warm_lock = Lock()
            self._lex_warm_stop = Event()
            self._lex_warm_pending: OrderedDict[tuple[str, int], None] = OrderedDict()
            self._lex_warm_scopes: dict[tuple[str, int], frozenset[tuple[str, int]]] = {}
            self._lex_warm_thread: Thread | None = None
        if not hasattr(self, '_lex_warm_scopes'):
            self._lex_warm_scopes = {}

    def _prune_idle_load_locks(self, predicate=None) -> None:
        with self._load_locks_guard:
            for lock_key in list(self._load_locks):
                if predicate is not None and not predicate(lock_key):
                    continue
                lk = self._load_locks.get(lock_key)
                if lk is not None and lk.acquire(blocking=False):
                    try:
                        if self._load_locks.get(lock_key) is lk:
                            self._load_locks.pop(lock_key, None)
                    finally:
                        lk.release()

    def _version_load_lock(self, lock_key: tuple) -> Lock:
        self._init_runtime_state()
        with self._load_locks_guard:
            if len(self._load_locks) >= _LOAD_LOCKS_PRUNE_THRESHOLD and lock_key not in self._load_locks:
                for cand_key in list(self._load_locks):
                    lk = self._load_locks.get(cand_key)
                    if lk is not None and lk.acquire(blocking=False):
                        try:
                            if self._load_locks.get(cand_key) is lk:
                                self._load_locks.pop(cand_key, None)
                        finally:
                            lk.release()
            lock = self._load_locks.get(lock_key)
            if lock is None:
                lock = Lock()
                self._load_locks[lock_key] = lock
            return lock

    def initialize(self, *, backfill_postings: bool = True):
        if self.sqlite and not self._in_memory_sqlite:
            with self.engine.connect() as conn:
                conn.exec_driver_sql('PRAGMA journal_mode=WAL')
        with self._transaction() as conn:
            with schema_lock(conn, 'preflight_qa_index_schema', 1176505608):
                metadata.create_all(conn)
        self.ensure_schema(backfill_postings=backfill_postings)

    def ensure_schema(self, *, backfill_postings: bool = True):
        """Idempotently add postings, embedding_blob, stats columns, hot indexes, and optional pgvector."""
        with self._transaction() as conn:
            with schema_lock(conn, 'preflight_qa_index_schema', 1176505608):
                ensure_index(
                    conn,
                    versions.name,
                    'IDX_AI_QA_VER_QUEUE',
                    'status, lease_until, queued_at',
                    where_sql="status IN ('pending', 'processing')",
                    mysql_columns_sql='status, lease_until, queued_at',
                )
                ensure_index(
                    conn,
                    outbox.name,
                    'IDX_AI_QA_OB_PEND',
                    'ready_at, lease_until',
                    where_sql='ready_at IS NOT NULL',
                    mysql_columns_sql='ready_at, lease_until',
                )
                insp = inspect(conn)
                if not insp.has_table(postings.name):
                    try:
                        postings.create(conn, checkfirst=True)
                    except SQLAlchemyError as exc:
                        if not (self.mysql and _is_mysql_table_exists_error(exc)):
                            raise
                ensure_index(
                    conn,
                    postings.name,
                    'IDX_AI_QA_POST_DOC_VER',
                    'document_id, version',
                )
                ver_cols = {c['name'] for c in insp.get_columns(versions.name)}
                float_type = 'DOUBLE' if self.mysql else 'DOUBLE PRECISION'
                for col_name, col_type in (
                    ('chunk_count', 'INTEGER'),
                    ('total_chars', 'INTEGER'),
                    ('postings_ready', 'BOOLEAN'),
                    ('updated_at', float_type),
                ):
                    if col_name not in ver_cols:
                        try:
                            conn.execute(text(f'ALTER TABLE {versions.name} ADD COLUMN {col_name} {col_type}'))
                        except SQLAlchemyError as exc:
                            if not (self.mysql and _is_mysql_duplicate_column_error(exc)):
                                raise
                chunk_cols = {c['name'] for c in insp.get_columns(chunks.name)}
                blob_type = 'MEDIUMBLOB' if self.mysql else ('BYTEA' if self.postgres else 'BLOB')
                if 'embedding_blob' not in chunk_cols:
                    try:
                        conn.execute(text(f'ALTER TABLE {chunks.name} ADD COLUMN embedding_blob {blob_type}'))
                    except SQLAlchemyError as exc:
                        if not (self.mysql and _is_mysql_duplicate_column_error(exc)):
                            raise
                if self.postgres:
                    conn.execute(text(
                        f'UPDATE {versions.name} v '
                        'SET chunk_count = COALESCE(s.cnt, 0), total_chars = COALESCE(s.chars, 0) '
                        'FROM ('
                        '  SELECT document_id, version, COUNT(*) AS cnt, COALESCE(SUM(LENGTH(quote)), 0) AS chars '
                        f'  FROM {chunks.name} GROUP BY document_id, version'
                        ') s '
                        'WHERE v.document_id = s.document_id AND v.version = s.version '
                        "AND v.status = 'completed' AND (v.chunk_count IS NULL OR v.total_chars IS NULL)"
                    ))
                else:
                    len_fn = 'CHAR_LENGTH' if self.mysql else 'LENGTH'
                    missing_stats = conn.execute(text(
                        f'SELECT document_id, version FROM {versions.name} '
                        "WHERE status = 'completed' AND (chunk_count IS NULL OR total_chars IS NULL)"
                    )).all()
                    for doc_id, ver in missing_stats:
                        row = conn.execute(text(
                            f'SELECT COUNT(*), COALESCE(SUM({len_fn}(quote)), 0) FROM {chunks.name} '
                            'WHERE document_id = :d AND version = :v'
                        ), {'d': doc_id, 'v': ver}).one()
                        conn.execute(text(
                            f'UPDATE {versions.name} SET chunk_count = :c, total_chars = :t '
                            'WHERE document_id = :d AND version = :v'
                        ), {'c': int(row[0]), 't': int(row[1]), 'd': doc_id, 'v': ver})

                has_pgvector = False
                if self.postgres:
                    ext_installed = conn.scalar(text(
                        "SELECT 1 FROM pg_extension WHERE extname = 'vector'"
                    )) is not None
                    if not ext_installed:
                        ext_avail = conn.scalar(text(
                            "SELECT 1 FROM pg_available_extensions WHERE name = 'vector'"
                        )) is not None
                        if ext_avail:
                            try:
                                with conn.begin_nested():
                                    conn.execute(text('CREATE EXTENSION IF NOT EXISTS vector'))
                                ext_installed = True
                            except Exception:
                                ext_installed = False
                    if ext_installed:
                        if 'embedding_vec' not in chunk_cols:
                            conn.execute(text(f'ALTER TABLE {chunks.name} ADD COLUMN embedding_vec vector'))
                        has_pgvector = True

        # Per-version idempotent batched backfill of persistent inverted-index postings outside schema_lock.
        if backfill_postings:
            with self._transaction() as conn:
                missing_postings = conn.execute(text(
                    f'SELECT document_id, version FROM {versions.name} '
                    "WHERE status = 'completed' AND (postings_ready IS NULL OR postings_ready = FALSE)"
                )).all()
            backfill_batch = _STAGE_COMMIT_BATCH
            for doc_id, ver in missing_postings:
                last_pos = -1
                while True:
                    with self._transaction() as conn:
                        ver_row = conn.execute(
                            select(versions.c.status, versions.c.postings_ready)
                            .where(*_key(versions, doc_id, ver))
                            .with_for_update()
                        ).first()
                        if ver_row is None or ver_row[0] != 'completed' or bool(ver_row[1]):
                            break
                        chunk_stmt = (
                            select(chunks.c.position, chunks.c.quote, chunks.c.locator, chunks.c.terms)
                            .where(*_key(chunks, doc_id, ver))
                            .order_by(chunks.c.position)
                            .limit(backfill_batch + 1)
                        )
                        if last_pos >= 0:
                            chunk_stmt = chunk_stmt.where(chunks.c.position > last_pos)
                        fetched = conn.execute(chunk_stmt).mappings().all()
                        has_more = len(fetched) > backfill_batch
                        batch_chunks = fetched[:backfill_batch]
                        if last_pos < 0 and not has_more:
                            conn.execute(postings.delete().where(*_key(postings, doc_id, ver)))
                        elif last_pos < 0 and has_more:
                            hi_pos = int(batch_chunks[-1]['position'])
                            conn.execute(postings.delete().where(
                                *_key(postings, doc_id, ver), postings.c.position <= hi_pos,
                            ))
                        elif has_more:
                            hi_pos = int(batch_chunks[-1]['position'])
                            conn.execute(postings.delete().where(
                                *_key(postings, doc_id, ver),
                                postings.c.position > last_pos,
                                postings.c.position <= hi_pos,
                            ))
                        else:
                            conn.execute(postings.delete().where(
                                *_key(postings, doc_id, ver), postings.c.position > last_pos,
                            ))
                        if batch_chunks:
                            posting_rows = _build_posting_rows(doc_id, ver, batch_chunks)
                            for offset in range(0, len(posting_rows), _POSTING_INSERT_BATCH):
                                pbatch = posting_rows[offset:offset + _POSTING_INSERT_BATCH]
                                if pbatch:
                                    conn.execute(insert_ignore(conn, postings, pbatch, index_elements=_POSTING_UK))
                        if not has_more:
                            conn.execute(text(
                                f'UPDATE {versions.name} SET postings_ready = TRUE '
                                'WHERE document_id = :d AND version = :v'
                            ), {'d': doc_id, 'v': ver})
                            break
                        last_pos = int(batch_chunks[-1]['position'])

        if self.postgres and has_pgvector:
            while True:
                with self._transaction() as conn:
                    res = conn.execute(text(
                        f'UPDATE {chunks.name} SET embedding_vec = (embedding::text)::vector '
                        'WHERE ctid IN ('
                        f'  SELECT ctid FROM {chunks.name} '
                        "  WHERE (CASE WHEN embedding IS NOT NULL AND json_typeof(embedding::json) = 'array' "
                        '         THEN json_array_length(embedding::json) ELSE 0 END) > 0 '
                        '  AND embedding_vec IS NULL LIMIT 1000'
                        ')'
                    ))
                    if not res.rowcount:
                        break
        with self._schema_caps_lock:
            self._schema_caps = {
                'stats': True,
                'pgvector': has_pgvector,
                'postings': True,
                'embedding_blob': True,
                'updated_at': True,
            }
            self._schema_caps_checked_at = monotonic()

    def _caps(self, conn) -> dict[str, bool]:
        self._init_runtime_state()
        now = monotonic()
        with self._schema_caps_lock:
            cached = self._schema_caps
            if cached is not None and (
                all(cached.get(k) for k in ('stats', 'postings', 'embedding_blob', 'updated_at'))
                or (now - self._schema_caps_checked_at) < _SCHEMA_CAPS_RECHECK_SECONDS
            ):
                return cached
        insp = inspect(conn)
        ver_cols = {c['name'] for c in insp.get_columns(versions.name)} if insp.has_table(versions.name) else set()
        chunk_cols = {c['name'] for c in insp.get_columns(chunks.name)} if insp.has_table(chunks.name) else set()
        caps = {
            'stats': {'chunk_count', 'total_chars'} <= ver_cols,
            'pgvector': self.postgres and 'embedding_vec' in chunk_cols,
            'postings': insp.has_table(postings.name) and 'postings_ready' in ver_cols,
            'embedding_blob': 'embedding_blob' in chunk_cols,
            'updated_at': 'updated_at' in ver_cols,
        }
        with self._schema_caps_lock:
            self._schema_caps = caps
            self._schema_caps_checked_at = now
        return caps

    def close(self):
        self._init_runtime_state()
        with self._lex_warm_lock:
            self._lex_warm_stop.set()
            self._lex_warm_pending.clear()
            self._lex_warm_scopes.clear()
            warm_thread = self._lex_warm_thread
        if warm_thread is not None and warm_thread.is_alive():
            warm_thread.join(timeout=2.0)
        with self._connection_lock:
            if getattr(self, '_owns_engine', True):
                if getattr(self, '_shared_engine', False):
                    created = getattr(self, '_created_engine', None)
                    if created is not None:
                        release_shared_engine(created)
                        self._created_engine = None
                    if self.engine is not None and self.engine is not created and hasattr(self.engine, 'dispose'):
                        self.engine.dispose()
                elif self.engine is not None and hasattr(self.engine, 'dispose'):
                    self.engine.dispose()
        with self._cache_lock:
            self._vec_cache.clear()
            self._vec_cache_floats = 0
            self._lex_cache.clear()
            self._lex_cache_chunks = 0
            self._lex_cache_postings = 0
            self._lex_oversized.clear()
            self._lex_ver_postings.clear()
        self._prune_idle_load_locks()

    def _invalidate_version_cache(self, document_id, version, *, expected_pre_epoch: int | None = None):
        self._init_runtime_state()
        key = (document_id, version)
        with self._lex_warm_lock:
            self._lex_warm_pending.pop(key, None)
            self._lex_warm_scopes.pop(key, None)
        with self._cache_lock:
            prev_epoch = self._lex_epoch.get(key, 0)
            new_epoch = prev_epoch + 1
            self._lex_epoch[key] = new_epoch
            self._lex_oversized.discard(key)
            self._lex_ver_postings.pop(key, None)
            for vkey in [k for k in self._vec_cache if k[0] == document_id and k[1] == version]:
                _, _, num_floats = self._vec_cache.pop(vkey)
                self._vec_cache_floats -= num_floats
            lex = self._lex_cache.pop(key, None)
            if lex is not None:
                self._lex_cache_chunks = max(0, self._lex_cache_chunks - lex['count'])
                self._lex_cache_postings = max(0, self._lex_cache_postings - int(lex.get('posting_count', 0)))
        self._prune_idle_load_locks(
            lambda k: len(k) >= 3 and k[1] == document_id and k[2] == version
        )
        if expected_pre_epoch is not None and prev_epoch != expected_pre_epoch:
            return None
        return new_epoch

    def _invalidate_lexical_cache(self, document_id, version):
        self._init_runtime_state()
        key = (document_id, version)
        with self._lex_warm_lock:
            self._lex_warm_pending.pop(key, None)
            self._lex_warm_scopes.pop(key, None)
        with self._cache_lock:
            self._lex_epoch[key] = self._lex_epoch.get(key, 0) + 1
            self._lex_oversized.discard(key)
            self._lex_ver_postings.pop(key, None)
            lex = self._lex_cache.pop(key, None)
            if lex is not None:
                self._lex_cache_chunks = max(0, self._lex_cache_chunks - lex['count'])
                self._lex_cache_postings = max(0, self._lex_cache_postings - int(lex.get('posting_count', 0)))
        self._prune_idle_load_locks(
            lambda k: len(k) >= 3 and k[0] == 'lex' and k[1] == document_id and k[2] == version
        )

    def _schedule_lex_warmup(self, keys: list[tuple[str, int]]) -> None:
        """Enqueue cold versions for asynchronous L1 warming on a background thread using its own DB connection."""
        if not keys:
            return
        self._init_runtime_state()
        with self._lex_warm_lock:
            if self._lex_warm_stop.is_set():
                return
            for key in keys:
                if key not in self._lex_warm_pending:
                    self._lex_warm_pending[key] = None
            if self._lex_warm_thread is not None and self._lex_warm_thread.is_alive():
                return
            thread = Thread(target=self._run_lex_warmup, name='qa-lex-warmup', daemon=True)
            self._lex_warm_thread = thread
            thread.start()

    def _warm_one_lexical_version(
        self,
        key: tuple[str, int],
        *,
        stop: Event | None = None,
        protected_keys: set[tuple[str, int]] | frozenset[tuple[str, int]] | None = None,
    ) -> bool:
        """Load and populate L1 lexical cache for one version with epoch-guarded stale-write protection."""
        with self._version_load_lock(('lex', key[0], key[1])):
            if self._lex_warm_stop.is_set() or (stop is not None and stop.is_set()):
                return False
            with self._cache_lock:
                if key in self._lex_cache or key in self._lex_oversized:
                    return False
                epoch = self._lex_epoch.get(key, 0)
            with self._connection_lock, self.engine.connect() as conn:
                q = (
                    select(
                        chunks.c.document_id, chunks.c.version, chunks.c.position,
                        chunks.c.quote, chunks.c.locator, versions.c.body,
                        versions.c.display_name, chunks.c.terms,
                    )
                    .join(versions, _CHK_VER_ON)
                    .where(*_key(chunks, key[0], key[1]), versions.c.status == 'completed')
                    .order_by(chunks.c.position)
                )
                raw_rows = [dict(r) for r in conn.execute(q).mappings()]
            if not raw_rows or self._lex_warm_stop.is_set() or (stop is not None and stop.is_set()):
                return False
            built = _build_lexical_version(raw_rows)
            return self._put_lexical_cache(key, built, expected_epoch=epoch, protected_keys=protected_keys)

    def _run_lex_warmup(self) -> None:
        while not self._lex_warm_stop.is_set():
            with self._lex_warm_lock:
                if self._lex_warm_stop.is_set() or not self._lex_warm_pending:
                    self._lex_warm_thread = None
                    return
                key, _ = self._lex_warm_pending.popitem(last=False)
                scope_keys = self._lex_warm_scopes.pop(key, None)
            with self._cache_lock:
                if key in self._lex_cache or key in self._lex_oversized:
                    continue
                if scope_keys and (
                    any(k in self._lex_oversized for k in scope_keys)
                    or sum(self._lex_ver_postings.get(k, 0) for k in scope_keys) > _LEX_CACHE_MAX_POSTINGS
                ):
                    continue
            try:
                self._warm_one_lexical_version(key, protected_keys=scope_keys)
            except Exception as exc:
                _log.debug('qa_lex_warmup_error key=%s error=%s', key, type(exc).__name__, exc_info=True)
                if self._lex_warm_stop.is_set():
                    return

    def warm_active_lexical_cache(self, *, stop: Event | None = None) -> int:
        """Warm L1 lexical cache for currently active completed documents up to _LEX_CACHE_MAX_CHUNKS/POSTINGS."""
        self._init_runtime_state()
        if self._lex_warm_stop.is_set() or (stop is not None and stop.is_set()):
            return 0
        with self._connection_lock, self.engine.connect() as conn:
            caps = self._caps(conn)
            cols = [versions.c.document_id, versions.c.version]
            if caps.get('stats'):
                cols.append(versions.c.chunk_count)
            q = (
                select(*cols)
                .select_from(versions.join(documents, _VER_DOC_ON))
                .where(
                    documents.c.active_version == versions.c.version,
                    documents.c.enabled,
                    ~documents.c.deleted,
                    versions.c.status == 'completed',
                )
                .order_by(versions.c.document_id)
            )
            rows = conn.execute(q).all()
        if not rows:
            return 0
        active_keys = [(row[0], row[1]) for row in rows]
        total_chunks = sum(int(row[2]) if len(row) > 2 and row[2] is not None else 0 for row in rows)
        if total_chunks > _LEX_CACHE_MAX_CHUNKS:
            return 0
        active_set = frozenset(active_keys)
        with self._cache_lock:
            if (
                any(k in self._lex_oversized for k in active_keys)
                or sum(self._lex_ver_postings.get(k, 0) for k in active_keys) > _LEX_CACHE_MAX_POSTINGS
            ):
                return 0
            cached_keys = set(self._lex_cache.keys())
        to_warm = [k for k in active_keys if k not in cached_keys]
        warmed = 0
        for key in to_warm:
            if self._lex_warm_stop.is_set() or (stop is not None and stop.is_set()):
                break
            try:
                if self._warm_one_lexical_version(key, stop=stop, protected_keys=active_set):
                    warmed += 1
            except Exception as exc:
                _log.debug('qa_startup_lex_warmup_error key=%s error=%s', key, type(exc).__name__, exc_info=True)
                continue
            with self._cache_lock:
                active_cached_chunks = sum(
                    self._lex_cache[k]['count'] for k in active_keys if k in self._lex_cache
                )
                active_cached_postings = sum(
                    int(self._lex_cache[k].get('posting_count', 0)) for k in active_keys if k in self._lex_cache
                )
                if (
                    key in self._lex_oversized
                    or sum(self._lex_ver_postings.get(k, 0) for k in active_keys) > _LEX_CACHE_MAX_POSTINGS
                    or active_cached_chunks >= _LEX_CACHE_MAX_CHUNKS
                    or active_cached_postings >= _LEX_CACHE_MAX_POSTINGS
                ):
                    break
        return warmed

    def wait_lexical_warmup(self, timeout: float = 5.0) -> bool:
        """Wait for any pending asynchronous L1 lexical warm-up to finish (primarily for deterministic tests)."""
        self._init_runtime_state()
        with self._lex_warm_lock:
            thread = self._lex_warm_thread
        if thread is None:
            return True
        thread.join(timeout=timeout)
        return not thread.is_alive()

    def _put_lexical_cache(
        self,
        key,
        built,
        *,
        expected_epoch: int | None = None,
        protected_keys: set[tuple[str, int]] | frozenset[tuple[str, int]] | None = None,
    ) -> bool:
        self._init_runtime_state()
        posting_count = int(built.get('posting_count', 0))
        oversized = built['count'] > _LEX_CACHE_MAX_CHUNKS or posting_count > _LEX_CACHE_MAX_POSTINGS
        with self._cache_lock:
            if expected_epoch is not None and self._lex_epoch.get(key, 0) != expected_epoch:
                return False
            self._lex_ver_postings[key] = posting_count
            if oversized:
                self._lex_oversized.add(key)
                return False
            self._lex_oversized.discard(key)
            if not self._lex_cache:
                self._lex_cache_chunks = 0
                self._lex_cache_postings = 0
            if protected_keys:
                prot_chunks = sum(
                    v['count'] for k, v in self._lex_cache.items() if k in protected_keys and k != key
                ) + built['count']
                prot_postings = sum(
                    int(v.get('posting_count', 0))
                    for k, v in self._lex_cache.items()
                    if k in protected_keys and k != key
                ) + posting_count
                if prot_chunks > _LEX_CACHE_MAX_CHUNKS or prot_postings > _LEX_CACHE_MAX_POSTINGS:
                    return False
            if key in self._lex_cache:
                prev = self._lex_cache[key]
                self._lex_cache_chunks = max(0, self._lex_cache_chunks - prev['count'])
                self._lex_cache_postings = max(0, self._lex_cache_postings - int(prev.get('posting_count', 0)))
            self._lex_cache[key] = built
            self._lex_cache.move_to_end(key)
            self._lex_cache_chunks += built['count']
            self._lex_cache_postings += posting_count
            while (
                (self._lex_cache_chunks > _LEX_CACHE_MAX_CHUNKS or self._lex_cache_postings > _LEX_CACHE_MAX_POSTINGS)
                and len(self._lex_cache) > 1
            ):
                victim = None
                if protected_keys:
                    for cand in self._lex_cache:
                        if cand != key and cand not in protected_keys:
                            victim = cand
                            break
                    if victim is None:
                        break
                if victim is None:
                    _, evicted = self._lex_cache.popitem(last=False)
                else:
                    evicted = self._lex_cache.pop(victim)
                self._lex_cache_chunks = max(0, self._lex_cache_chunks - evicted['count'])
                self._lex_cache_postings = max(0, self._lex_cache_postings - int(evicted.get('posting_count', 0)))
        return True

    def _now(self, conn):
        return db_now(conn)

    @contextmanager
    def _transaction(self):
        with self._connection_lock, self.engine.begin() as conn:
            if self.sqlite:
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            yield conn

    def _document(self, conn, document_id, *, create=False):
        if create:
            conn.execute(insert_ignore(
                conn,
                documents,
                {'document_id': document_id, 'latest_version': 0, 'disabled_through': 0},
                index_elements=[documents.c.document_id],
            ))
        return conn.execute(select(documents).where(documents.c.document_id == document_id)
                            .with_for_update()).mappings().one()

    def sync_item(self, item, *, validate_new=None):
        wake_needed = False
        stale_lex: list[tuple[str, int]] = []
        try:
            with self._transaction() as conn:
                conn.info['qa_wake_index'] = False
                conn.info['qa_invalidate_lex'] = []
                res = qa_sync_ledger.apply_item(conn, item, 'document', self._apply_item, validate_new=validate_new)
                wake_needed = bool(conn.info.pop('qa_wake_index', False))
                stale_lex = list(conn.info.pop('qa_invalidate_lex', ()))
        except qa_sync_ledger.InvalidChange as exc:
            return {'document_id': item['document_id'], 'version': item['version'],
                    'result': 'error', 'message': str(exc)}
        for doc_id, ver in stale_lex:
            self._invalidate_lexical_cache(doc_id, ver)
        if wake_needed:
            notify_wakeup(TOPIC_QA_WORK, 'index')
        return res

    def sync_batch(self, items, apply_fn):
        """Apply a whole document sync batch in sorted document_id lock order so concurrent batches cannot deadlock."""
        ordered = sorted(
            enumerate(items),
            key=lambda pair: (
                0,
                pair[1]['document_id'],
                pair[0],
            ) if isinstance(pair[1], dict) and isinstance(pair[1].get('document_id'), str) else (1, '', pair[0]),
        )
        results = [None] * len(items)
        wake_needed = False
        stale_lex: list[tuple[str, int]] = []
        with self._transaction() as conn:
            conn.info['qa_wake_index'] = False
            conn.info['qa_invalidate_lex'] = []
            for orig_idx, item in ordered:
                results[orig_idx] = apply_fn(conn, item)
            wake_needed = bool(conn.info.pop('qa_wake_index', False))
            stale_lex = list(conn.info.pop('qa_invalidate_lex', ()))
        for doc_id, ver in stale_lex:
            self._invalidate_lexical_cache(doc_id, ver)
        if wake_needed:
            notify_wakeup(TOPIC_QA_WORK, 'index')
        return results

    def sync_item_in_tx(self, conn, item, *, validate_new=None):
        try:
            return qa_sync_ledger.apply_item(conn, item, 'document', self._apply_item, validate_new=validate_new)
        except qa_sync_ledger.InvalidChange as exc:
            return {'document_id': item['document_id'], 'version': item['version'],
                    'result': 'error', 'message': str(exc)}

    def _apply_item(self, conn, item, previous_item):
        document_id = item['document_id']
        operation = item['operation']
        version = int(item['version'][1:])
        document = documents.update().where(documents.c.document_id == document_id)
        if operation == 'create':
            existing = conn.scalar(select(documents.c.document_id).where(documents.c.document_id == document_id))
            if existing is not None:
                raise qa_sync_ledger.InvalidChange('存量文档需要先完成迁移。')
            conn.execute(insert(documents).values(document_id=document_id, latest_version=version,
                                                   disabled_through=0, enabled=False))
        else:
            head = self._document(conn, document_id)
            key = _key(versions, document_id, head['latest_version'])
            latest = conn.execute(select(versions).where(*key)).mappings().one()
            if operation == 'enable':
                if latest['status'] == 'completed':
                    active = head['latest_version']
                elif head['active_version'] is not None:
                    active = head['active_version']
                else:
                    active = conn.scalar(select(func.max(versions.c.version)).where(
                        versions.c.document_id == document_id,
                        versions.c.status == 'completed',
                        versions.c.version > head['disabled_through'],
                    ))
                conn.execute(document.values(enabled=True, active_version=active))
                return
            if operation in ('disable', 'delete'):
                conn.execute(document.values(enabled=False, deleted=operation == 'delete', active_version=None))
                if operation == 'delete':
                    self._supersede(conn, document_id, head['latest_version'])
                if self._caps(conn).get('updated_at'):
                    conn.execute(
                        update(versions)
                        .where(*_key(versions, document_id, head['latest_version']))
                        .values(updated_at=self._now(conn))
                    )
                return
            if item['file_url'] == latest['body']['file_url']:
                original_format = latest['body']['file_name'].rsplit('.', 1)[-1].lower()
                if item['file_name'].rsplit('.', 1)[-1].lower() != original_format:
                    raise qa_sync_ledger.InvalidChange('同一原件改名须保留原格式后缀。')
                visible_versions = {head['latest_version'], head['active_version']} - {None}
                conn.execute(update(versions).where(
                    versions.c.document_id == document_id, versions.c.version.in_(visible_versions),
                ).values(display_name=item['file_name'], category=item['category']))
                if hasattr(conn, 'info') and isinstance(conn.info, dict):
                    conn.info.setdefault('qa_invalidate_lex', []).extend(
                        (document_id, ver) for ver in visible_versions
                    )
                return
            self._supersede(conn, document_id, head['latest_version'])
            conn.execute(document.values(latest_version=version))
        conn.execute(insert(versions).values(
            document_id=document_id, version=version, body={k: item[k] for k in ('file_url', 'file_name')},
            display_name=item['file_name'], category=item['category'], status='pending', queued_at=self._now(conn),
        ))
        pg_notify(conn, WORKER_WAKE_CHANNEL, 'index')
        if hasattr(conn, 'info') and isinstance(conn.info, dict):
            conn.info['qa_wake_index'] = True

    def _supersede(self, conn, document_id, version):
        key = _key(versions, document_id, version)
        res = conn.execute(update(versions).where(*key, versions.c.status.in_(('pending', 'processing')))
                           .values(status='superseded', lease=None, lease_until=None))
        if res.rowcount:
            caps = self._caps(conn)
            if caps.get('updated_at'):
                conn.execute(update(versions).where(*key).values(updated_at=self._now(conn)))
            if caps.get('postings'):
                conn.execute(postings.delete().where(*_key(postings, document_id, version)))
            conn.execute(chunks.delete().where(*_key(chunks, document_id, version)))

    def submit(self, document_id, version, body):
        queued = False
        with self._transaction() as conn:
            head = self._document(conn, document_id, create=True)
            if version <= head['disabled_through'] or version < head['latest_version']:
                return 'conflict', None
            row = conn.execute(select(versions).where(*_key(versions, document_id, version))).mappings().first()
            if row is not None:
                return (row['status'], row['error']) if row['body'] == body else ('conflict', None)
            busy = conn.scalar(select(versions.c.version).where(
                versions.c.document_id == document_id, versions.c.status == 'processing',
            ).limit(1))
            if busy is not None:
                return 'busy', None
            conn.execute(insert(versions).values(document_id=document_id, version=version, body=body,
                                                 status='processing', queued_at=self._now(conn)))
            conn.execute(update(documents).where(documents.c.document_id == document_id)
                         .values(latest_version=version))
            pg_notify(conn, WORKER_WAKE_CHANNEL, 'index')
            queued = True
        if queued:
            notify_wakeup(TOPIC_QA_WORK, 'index')
        return 'processing', None

    def disable(self, document_id, version):
        with self._transaction() as conn:
            head = self._document(conn, document_id, create=True)
            if version <= head['disabled_through']:
                return
            active = head['active_version']
            conn.execute(update(documents).where(documents.c.document_id == document_id).values(
                disabled_through=version, active_version=active if active is not None and active > version else None,
            ))
            conn.execute(update(versions).where(
                versions.c.document_id == document_id, versions.c.version <= version,
                versions.c.status == 'processing',
            ).values(status='disabled', lease=None, lease_until=None))
            if self._caps(conn).get('updated_at'):
                conn.execute(
                    update(versions)
                    .where(*_key(versions, document_id, head['latest_version']))
                    .values(updated_at=self._now(conn))
                )

    def _claim(self, table, ready, order, lease_seconds):
        woke_callback = False
        inline_mysql_now = self.mysql and type(self)._now is IndexStore._now and '_now' not in self.__dict__
        with self._transaction() as conn:
            if inline_mysql_now:
                now_expr = func.unix_timestamp(func.now(6))
                row = conn.execute(select(table, now_expr.label('_db_now')).where(
                    ready(now_expr), or_(table.c.lease_until.is_(None), table.c.lease_until <= now_expr),
                ).order_by(order, table.c.document_id, table.c.version).limit(1)
                    .with_for_update(skip_locked=supports_skip_locked(conn))).mappings().first()
                if row is None:
                    return None
                now = float(row['_db_now'])
                row_data = {k: v for k, v in row.items() if k != '_db_now'}
            else:
                now = self._now(conn)
                row = conn.execute(select(table).where(
                    ready(now), or_(table.c.lease_until.is_(None), table.c.lease_until <= now),
                ).order_by(order, table.c.document_id, table.c.version).limit(1)
                    .with_for_update(skip_locked=supports_skip_locked(conn))).mappings().first()
                if row is None:
                    return None
                row_data = dict(row)
            lease = uuid4().hex
            values = {'lease': lease, 'lease_until': now + lease_seconds}
            if table is versions:
                values['status'] = 'processing'
                if row_data['category'] is not None:  # Legacy submissions expect only a terminal notification.
                    self._queue_notice(conn, row_data, 'processing', now)
                    woke_callback = True
            conn.execute(update(table).where(*_version_key(table, row_data)).values(**values))
            claimed = dict(row_data, **values)
        if woke_callback:
            notify_wakeup(TOPIC_QA_WORK, 'callback')
        return claimed

    def claim(self, lease_seconds):
        self._last_lease_seconds = max(1.0, float(lease_seconds))
        return self._claim(
            versions,
            lambda _: versions.c.status.in_(('pending', 'processing')),
            versions.c.queued_at,
            lease_seconds,
        )

    def claim_notice(self, lease_seconds):
        return self._claim(
            outbox,
            lambda now: outbox.c.ready_at <= now,
            outbox.c.ready_at,
            lease_seconds,
        )

    def _leased_row(self, conn, table, claim):
        row = conn.execute(select(table).where(*_version_key(table, claim))
                           .with_for_update()).mappings().one()
        now = self._now(conn)
        if row['lease'] != claim['lease'] or row['lease_until'] <= now:
            return None, now
        return row, now

    def _queue_notice(self, conn, row, status, now, error=None):
        doc, version = row['document_id'], row['version']
        payload = {'document_id': doc, 'version': f'v{version}', 'status': status}
        if error:
            payload['error'] = error
        conn.execute(insert_ignore(
            conn,
            outbox,
            {
                'document_id': doc,
                'version': version,
                'status': status,
                'payload': payload,
                'ready_at': now,
                'attempts': 0,
            },
            index_elements=_OUTBOX_UK,
        ))
        pg_notify(conn, WORKER_WAKE_CHANNEL, 'callback')

    def _renew_stage_lease_in_tx(self, conn, claim, lease_seconds: float) -> bool:
        """Atomically fence and extend an active processing lease at the start of a batch transaction."""
        now = self._now(conn)
        res = conn.execute(
            update(versions)
            .where(
                *_version_key(versions, claim),
                versions.c.status == 'processing',
                versions.c.lease == claim['lease'],
                versions.c.lease_until > now,
            )
            .values(lease_until=now + lease_seconds)
        )
        return bool(res.rowcount)

    def _renew_stage_lease_cas(self, claim, lease_seconds: float) -> bool:
        """Short CAS lease check & renewal without holding locks across external work."""
        with self._transaction() as conn:
            if self.postgres:
                timeout = f'{max(1, int(min(5.0, lease_seconds / 3) * 1000))}ms'
                conn.execute(select(func.set_config('lock_timeout', timeout, True),
                                    func.set_config('statement_timeout', timeout, True)))
            return self._renew_stage_lease_in_tx(conn, claim, lease_seconds)

    def _run_deadlock_retry_tx(self, fn, *, max_retries: int = _GC_DEADLOCK_MAX_RETRIES):
        """Run a short write transaction with bounded retry on transient MySQL/OceanBase deadlock (1213)."""
        for attempt in range(max_retries + 1):
            try:
                with self._transaction() as conn:
                    return fn(conn)
            except SQLAlchemyError as exc:
                if not _is_mysql_deadlock_error(exc) or attempt >= max_retries:
                    raise
                _log.warning(
                    'qa_index_delete_deadlock_retry attempt=%d/%d error=%s',
                    attempt + 1,
                    max_retries,
                    type(exc).__name__,
                )
                sleep(0.02 * (attempt + 1))

    def _delete_version_rows_batched(
        self,
        document_id: str,
        version: int,
        *,
        has_postings: bool,
        batch_size: int = _STAGE_COMMIT_BATCH,
        claim=None,
        lease_seconds: float | None = None,
    ) -> bool:
        """Delete chunks and postings for a version in small committed batches with strict versions->postings->chunks lock order."""
        eff_lease = max(1.0, float(lease_seconds if lease_seconds is not None else getattr(self, '_last_lease_seconds', 120.0)))

        def _delete_chunk_batch(conn) -> str:
            if claim is not None and not self._renew_stage_lease_in_tx(conn, claim, eff_lease):
                conn.rollback()
                return 'lost'
            pos_rows = conn.scalars(
                select(chunks.c.position)
                .where(*_key(chunks, document_id, version))
                .order_by(chunks.c.position)
                .limit(batch_size)
            ).all()
            if not pos_rows:
                return 'done'
            if has_postings:
                conn.execute(
                    postings.delete().where(
                        *_key(postings, document_id, version),
                        postings.c.position.in_(pos_rows),
                    )
                )
            conn.execute(
                chunks.delete().where(
                    *_key(chunks, document_id, version),
                    chunks.c.position.in_(pos_rows),
                )
            )
            return 'more'

        while True:
            state = self._run_deadlock_retry_tx(_delete_chunk_batch)
            if state == 'lost':
                return False
            if state == 'done':
                break

        if has_postings:
            def _delete_posting_batch(conn) -> str:
                if claim is not None and not self._renew_stage_lease_in_tx(conn, claim, eff_lease):
                    conn.rollback()
                    return 'lost'
                rem_positions = conn.scalars(
                    select(postings.c.position)
                    .where(*_key(postings, document_id, version))
                    .distinct()
                    .limit(batch_size)
                ).all()
                if not rem_positions:
                    return 'done'
                conn.execute(
                    postings.delete().where(
                        *_key(postings, document_id, version),
                        postings.c.position.in_(rem_positions),
                    )
                )
                return 'more'

            while True:
                state = self._run_deadlock_retry_tx(_delete_posting_batch)
                if state == 'lost':
                    return False
                if state == 'done':
                    break
        return True

    def _stage_chunks(
        self,
        claim,
        document_id,
        version,
        records,
        *,
        lease_seconds: float | None = None,
        batch_size: int = _STAGE_COMMIT_BATCH,
    ):
        """Write chunk & posting batches in short CAS-fenced transactions (lock order: versions -> postings -> chunks)."""
        eff_lease = float(lease_seconds) if lease_seconds is not None else float(getattr(self, '_last_lease_seconds', 120.0))
        eff_lease = max(1.0, eff_lease)
        commit_batch = max(1, min(int(batch_size), _STAGE_COMMIT_BATCH))

        # 1. Verify ownership and renew lease via CAS; inspect capabilities and stale partial rows.
        with self._transaction() as conn:
            if not self._renew_stage_lease_in_tx(conn, claim, eff_lease):
                conn.rollback()
                return False
            caps = self._caps(conn)
            has_postings = bool(caps.get('postings'))
            has_blob = bool(caps.get('embedding_blob'))
            keep_json = (not has_blob) or (self.postgres and bool(caps.get('pgvector')))
            has_stale = conn.scalar(select(chunks.c.position).where(*_key(chunks, document_id, version)).limit(1)) is not None
            if not has_stale and has_postings:
                has_stale = conn.scalar(select(postings.c.position).where(*_key(postings, document_id, version)).limit(1)) is not None

        # 2. Clean any partial chunks/postings left by an aborted or superseded staging attempt in CAS-fenced batches.
        if has_stale:
            if not self._delete_version_rows_batched(
                document_id,
                version,
                has_postings=has_postings,
                batch_size=commit_batch,
                claim=claim,
                lease_seconds=eff_lease,
            ):
                return False

        first_emb = next((r.get('embedding') for r in records if r.get('embedding') is not None), None)
        if first_emb is not None and len(first_emb) > 0:
            dims_est = len(first_emb)
            per_row = (dims_est * 4 if has_blob else 0) + (dims_est * 12 if keep_json else 0) + 1024
            insert_batch = max(1, min(_CHUNK_INSERT_BATCH, _EMBED_UPDATE_MAX_BYTES // max(per_row, 1)))
        else:
            insert_batch = _CHUNK_INSERT_BATCH

        # 3. Stage chunks + postings in bounded CAS-fenced transactions (versions -> postings -> chunks).
        for batch_start in range(0, len(records), commit_batch):
            batch_records = records[batch_start:batch_start + commit_batch]
            batch_end = batch_start + len(batch_records)
            with self._transaction() as conn:
                if not self._renew_stage_lease_in_tx(conn, claim, eff_lease):
                    conn.rollback()
                    return False
                # Idempotent range clear protects against residual partial rows from a racing worker retry.
                if has_postings:
                    conn.execute(
                        postings.delete().where(
                            *_key(postings, document_id, version),
                            postings.c.position >= batch_start,
                            postings.c.position < batch_end,
                        )
                    )
                conn.execute(
                    chunks.delete().where(
                        *_key(chunks, document_id, version),
                        chunks.c.position >= batch_start,
                        chunks.c.position < batch_end,
                    )
                )
                for offset in range(0, len(batch_records), insert_batch):
                    sub = batch_records[offset:offset + insert_batch]
                    batch_rows = [
                        _prepare_chunk_row(
                            document_id, version, batch_start + offset + idx, record,
                            has_blob=has_blob, keep_json=keep_json,
                        )
                        for idx, record in enumerate(sub)
                    ]
                    conn.execute(insert(chunks), batch_rows)
                if has_postings:
                    positioned = [
                        dict(rec, position=batch_start + idx)
                        for idx, rec in enumerate(batch_records)
                    ]
                    posting_rows = _build_posting_rows(document_id, version, positioned)
                    for offset in range(0, len(posting_rows), _POSTING_INSERT_BATCH):
                        pbatch = posting_rows[offset:offset + _POSTING_INSERT_BATCH]
                        if pbatch:
                            conn.execute(insert_ignore(conn, postings, pbatch, index_elements=_POSTING_UK))
                if self.postgres and caps.get('pgvector'):
                    conn.execute(text(
                        f'UPDATE {chunks.name} SET embedding_vec = (embedding::text)::vector '
                        'WHERE document_id = :d AND version = :v '
                        'AND position >= :lo AND position < :hi '
                        "AND (CASE WHEN embedding IS NOT NULL AND json_typeof(embedding::json) = 'array' "
                        '     THEN json_array_length(embedding::json) ELSE 0 END) > 0'
                    ), {'d': document_id, 'v': version, 'lo': batch_start, 'hi': batch_end})
        return True

    def finish(
        self,
        claim,
        *,
        records=(),
        error=None,
        embedding_id=None,
        dimensions=None,
        actual_format=None,
        lease_seconds: float | None = None,
    ):
        document_id, version = claim['document_id'], claim['version']
        staged = False
        if not error and records:
            if not self._stage_chunks(claim, document_id, version, records, lease_seconds=lease_seconds):
                return False
            staged = True
        version_body = None
        version_display_name = None
        aborted_stale = False
        woke_callback = False
        self._init_runtime_state()
        with self._cache_lock:
            pre_epoch = self._lex_epoch.get((document_id, version), 0)
        with self._transaction() as conn:
            head = self._document(conn, document_id)
            row, now = self._leased_row(conn, versions, claim)
            if row is None or row['status'] != 'processing':
                return False
            caps = self._caps(conn)
            has_postings = bool(caps.get('postings'))
            legacy_disabled = row['category'] is None and version <= head['disabled_through']
            if head['deleted'] or version != head['latest_version'] or legacy_disabled:
                stale_values = {
                    'status': 'disabled' if legacy_disabled else 'superseded',
                    'lease': None,
                    'lease_until': None,
                }
                if caps.get('updated_at'):
                    stale_values['updated_at'] = now
                conn.execute(update(versions).where(*_version_key(versions, row)).values(**stale_values))
                if has_postings:
                    conn.execute(postings.delete().where(*_key(postings, document_id, version)))
                conn.execute(chunks.delete().where(*_key(chunks, document_id, version)))
                aborted_stale = True
            else:
                status = 'failed' if error else 'completed'
                if not error:
                    if not staged and records:
                        has_blob = bool(caps.get('embedding_blob'))
                        keep_json = (not has_blob) or (self.postgres and bool(caps.get('pgvector')))
                        conn.execute(insert(chunks), [
                            _prepare_chunk_row(
                                document_id, version, position, record,
                                has_blob=has_blob, keep_json=keep_json,
                            )
                            for position, record in enumerate(records)
                        ])
                        if has_postings:
                            _replace_postings(conn, document_id, version, records)
                    if head['enabled']:
                        conn.execute(update(documents).where(documents.c.document_id == document_id)
                                     .values(active_version=version))
                else:
                    if has_postings:
                        conn.execute(postings.delete().where(*_key(postings, document_id, version)))
                    conn.execute(chunks.delete().where(*_key(chunks, document_id, version)))
                ver_values = {
                    'status': status,
                    'error': error,
                    'lease': None,
                    'lease_until': None,
                    'embedding_id': embedding_id,
                    'dimensions': dimensions,
                    'actual_format': actual_format,
                }
                if caps.get('updated_at'):
                    ver_values['updated_at'] = now
                if not error and caps.get('stats'):
                    ver_values['chunk_count'] = len(records)
                    ver_values['total_chars'] = sum(len(r['quote']) for r in records)
                if not error and has_postings:
                    ver_values['postings_ready'] = True
                conn.execute(update(versions).where(*_version_key(versions, row)).values(**ver_values))
                self._queue_notice(conn, row, status, now, error)
                woke_callback = True
                version_body = row['body']
                version_display_name = row['display_name']
        put_epoch = self._invalidate_version_cache(document_id, version, expected_pre_epoch=pre_epoch)
        if woke_callback:
            notify_wakeup(TOPIC_QA_WORK, 'callback')
        if aborted_stale:
            return False
        if not error and put_epoch is not None and len(records) <= _LEX_CACHE_MAX_CHUNKS:
            cached_body = deepcopy(version_body)
            raw_rows = [
                {
                    'document_id': document_id,
                    'version': version,
                    'position': pos,
                    'quote': rec['quote'],
                    'locator': deepcopy(rec['locator']),
                    'body': cached_body,
                    'display_name': version_display_name,
                    'terms': rec['terms'],
                }
                for pos, rec in enumerate(records)
            ]
            self._put_lexical_cache((document_id, version), _build_lexical_version(raw_rows), expected_epoch=put_epoch)
        return True

    def release(self, claim, *, delay, error):
        """Requeue a running version after a temporary failure. Its status and callbacks stay unchanged."""
        with self._transaction() as conn:
            row, now = self._leased_row(conn, versions, claim)
            if row is None or row['status'] != 'processing':
                return False
            conn.execute(update(versions).where(*_version_key(versions, row)).values(
                lease=None, lease_until=now + delay, error=error))
            return True

    def renew(self, claim, lease_seconds):
        """Extend a running version's lease via short CAS. False once another worker or newer change took the job."""
        return self._renew_stage_lease_cas(claim, float(lease_seconds))

    def gc_old_versions(
        self,
        *,
        min_age_seconds: float,
        batch_size: int = _GC_DELETE_BATCH,
        max_versions: int = 20,
        exclude_versions=(),
    ) -> int:
        """Reclaim old non-active, non-latest completed versions via two-phase 'deleting' state in bounded batches."""
        age = max(0.0, float(min_age_seconds))
        limit_versions = max(1, int(max_versions))
        del_batch = max(1, int(batch_size))
        excluded = {(str(doc_id), int(ver)) for doc_id, ver in (exclude_versions or ())}

        with self._connection_lock, self.engine.connect() as conn:
            caps = self._caps(conn)
            has_postings = bool(caps.get('postings'))
            has_updated_at = bool(caps.get('updated_at'))
            now = self._now(conn)
            cutoff = now - age

            # Resume any versions already marked 'deleting' by a prior interrupted GC pass.
            resumable = [
                (row[0], int(row[1]))
                for row in conn.execute(
                    select(versions.c.document_id, versions.c.version)
                    .where(versions.c.status == 'deleting')
                    .order_by(versions.c.queued_at, versions.c.document_id, versions.c.version)
                    .limit(limit_versions)
                ).all()
            ]
            candidates: list[tuple[str, int]] = list(resumable)
            remaining = limit_versions - len(candidates)
            if remaining > 0:
                latest_v = versions.alias('latest_v')
                newer_v = versions.alias('newer_v')
                pending_outbox = select(outbox.c.version).where(
                    outbox.c.document_id == versions.c.document_id,
                    outbox.c.version == versions.c.version,
                    outbox.c.ready_at.is_not(None),
                )
                has_newer_completed = select(newer_v.c.version).where(
                    newer_v.c.document_id == versions.c.document_id,
                    newer_v.c.status == 'completed',
                    newer_v.c.version > versions.c.version,
                )
                ver_ts = (
                    func.coalesce(versions.c.updated_at, versions.c.queued_at)
                    if has_updated_at
                    else versions.c.queued_at
                )
                latest_ts = (
                    func.coalesce(latest_v.c.updated_at, latest_v.c.queued_at)
                    if has_updated_at
                    else latest_v.c.queued_at
                )
                fetch_limit = remaining + len(excluded)
                completed_rows = conn.execute(
                    select(versions.c.document_id, versions.c.version)
                    .select_from(
                        versions.join(documents, versions.c.document_id == documents.c.document_id)
                        .outerjoin(
                            latest_v,
                            (documents.c.document_id == latest_v.c.document_id)
                            & (documents.c.latest_version == latest_v.c.version),
                        )
                    )
                    .where(
                        versions.c.status == 'completed',
                        versions.c.version != documents.c.latest_version,
                        or_(documents.c.active_version.is_(None), versions.c.version != documents.c.active_version),
                        or_(documents.c.deleted, has_newer_completed.exists()),
                        ver_ts <= cutoff,
                        or_(latest_v.c.queued_at.is_(None), latest_ts <= cutoff),
                        ~pending_outbox.exists(),
                    )
                    .order_by(versions.c.queued_at, versions.c.document_id, versions.c.version)
                    .limit(fetch_limit)
                ).all()
                seen_candidates = set(candidates)
                for doc_id, ver in completed_rows:
                    pair = (doc_id, int(ver))
                    if pair in excluded or pair in seen_candidates:
                        continue
                    candidates.append(pair)
                    seen_candidates.add(pair)
                    if len(candidates) >= limit_versions:
                        break

        cleaned = 0
        for doc_id, ver in candidates:
            # Phase 1: lock documents -> versions FOR UPDATE, re-verify all invariants, atomically mark 'deleting'.
            ready_to_delete = False
            marked_now = False
            with self._transaction() as conn:
                head = conn.execute(
                    select(documents).where(documents.c.document_id == doc_id).with_for_update()
                ).mappings().one_or_none()
                if head is None:
                    continue
                ver_cols = [versions.c.status, versions.c.queued_at]
                if has_updated_at:
                    ver_cols.append(versions.c.updated_at)
                ver_row = conn.execute(
                    select(*ver_cols)
                    .select_from(versions)
                    .where(*_key(versions, doc_id, ver))
                    .with_for_update()
                ).mappings().one_or_none()
                if ver_row is None:
                    continue
                if ver_row['status'] == 'deleting':
                    ready_to_delete = True
                elif ver_row['status'] == 'completed':
                    if (doc_id, ver) in excluded or ver == head['active_version'] or ver == head['latest_version']:
                        continue
                    if not head['deleted']:
                        max_completed = conn.scalar(
                            select(func.max(versions.c.version)).where(
                                versions.c.document_id == doc_id,
                                versions.c.status == 'completed',
                            )
                        )
                        if max_completed is None or ver >= max_completed:
                            continue
                    tx_now = self._now(conn)
                    tx_cutoff = tx_now - age
                    ver_eff_ts = (
                        ver_row['updated_at']
                        if (has_updated_at and ver_row.get('updated_at') is not None)
                        else ver_row['queued_at']
                    )
                    if ver_eff_ts > tx_cutoff:
                        continue
                    latest_cols = [versions.c.queued_at]
                    if has_updated_at:
                        latest_cols.append(versions.c.updated_at)
                    latest_row = conn.execute(
                        select(*latest_cols)
                        .select_from(versions)
                        .where(*_key(versions, doc_id, head['latest_version']))
                    ).mappings().one_or_none()
                    if latest_row is not None:
                        latest_eff_ts = (
                            latest_row['updated_at']
                            if (has_updated_at and latest_row.get('updated_at') is not None)
                            else latest_row['queued_at']
                        )
                        if latest_eff_ts > tx_cutoff:
                            continue
                    still_pending = conn.scalar(
                        select(outbox.c.version)
                        .where(*_key(outbox, doc_id, ver), outbox.c.ready_at.is_not(None))
                        .limit(1)
                    )
                    if still_pending is not None:
                        continue
                    conn.execute(
                        update(versions)
                        .where(*_key(versions, doc_id, ver), versions.c.status == 'completed')
                        .values(status='deleting', lease=None, lease_until=None)
                    )
                    ready_to_delete = True
                    marked_now = True
            if not ready_to_delete:
                continue
            if marked_now:
                self._invalidate_version_cache(doc_id, ver)

            # Phase 2: version is now unreachable ('deleting'); batch-delete postings -> chunks safely.
            self._delete_version_rows_batched(doc_id, ver, has_postings=has_postings, batch_size=del_batch)

            # Phase 3: finalize deletion of any residual rows, outbox, and version row.
            deleted_version = False
            with self._transaction() as conn:
                head = conn.execute(
                    select(documents).where(documents.c.document_id == doc_id).with_for_update()
                ).mappings().one_or_none()
                if head is None:
                    continue
                ver_status = conn.scalar(
                    select(versions.c.status).where(*_key(versions, doc_id, ver)).with_for_update()
                )
                if ver_status != 'deleting':
                    continue
                if has_postings:
                    conn.execute(postings.delete().where(*_key(postings, doc_id, ver)))
                conn.execute(chunks.delete().where(*_key(chunks, doc_id, ver)))
                conn.execute(outbox.delete().where(*_key(outbox, doc_id, ver)))
                res = conn.execute(
                    versions.delete().where(*_key(versions, doc_id, ver), versions.c.status == 'deleting')
                )
                deleted_version = bool(res.rowcount)
            if deleted_version:
                self._invalidate_version_cache(doc_id, ver)
                cleaned += 1
        if cleaned:
            _log.info('qa_index_gc_done cleaned_versions=%d min_age_s=%.1f', cleaned, age)
        return cleaned

    def readiness_stats(self) -> dict[str, int]:
        """Read-only document readiness counters for /api/v1/qa/readiness and diagnostics."""
        with self._connection_lock, self.engine.connect() as conn:
            active_docs = int(conn.scalar(
                select(func.count())
                .select_from(
                    documents.join(
                        versions,
                        (documents.c.document_id == versions.c.document_id)
                        & (documents.c.active_version == versions.c.version),
                    )
                )
                .where(documents.c.enabled, ~documents.c.deleted, versions.c.status == 'completed')
            ) or 0)
            processing_docs = int(conn.scalar(
                select(func.count())
                .select_from(
                    documents.join(
                        versions,
                        (documents.c.document_id == versions.c.document_id)
                        & (documents.c.latest_version == versions.c.version),
                    )
                )
                .where(~documents.c.deleted, versions.c.status.in_(('pending', 'processing')))
            ) or 0)
            failed_docs = int(conn.scalar(
                select(func.count())
                .select_from(
                    documents.join(
                        versions,
                        (documents.c.document_id == versions.c.document_id)
                        & (documents.c.latest_version == versions.c.version),
                    )
                )
                .where(~documents.c.deleted, versions.c.status == 'failed')
            ) or 0)
            total_docs = int(conn.scalar(
                select(func.count())
                .select_from(documents)
                .where(~documents.c.deleted)
            ) or 0)
        return {
            'active_doc_count': active_docs,
            'processing_doc_count': processing_docs,
            'failed_doc_count': failed_docs,
            'total_doc_count': total_docs,
        }

    def finish_notice(self, claim, *, delivered, max_attempts=None):
        limit = self.max_outbox_attempts if max_attempts is None else max_attempts
        with self._transaction() as conn:
            row, now = self._leased_row(conn, outbox, claim)
            if row is None:
                return
            next_attempts = row['attempts'] + 1
            delay = min(60, 2 ** min(row['attempts'], 6))
            dead_letter = (not delivered) and limit is not None and next_attempts >= limit
            conn.execute(update(outbox).where(*_version_key(outbox, row)).values(
                ready_at=None if (delivered or dead_letter) else now + delay,
                attempts=next_attempts,
                lease=None, lease_until=None,
            ))
            return next_attempts

    def snapshot(self):
        with self._connection_lock, self.engine.connect() as conn:
            return [list(row) for row in conn.execute(self.snapshot_query())] or None

    def snapshot_query(self):
        return active_scope_query()

    def _scoped_filter(self, scope):
        return (
            tuple_(chunks.c.document_id, chunks.c.version).in_(scope),
            versions.c.status == 'completed',
        )

    def _scoped_chunks(self, scope):
        return select(chunks.c.document_id, chunks.c.version, chunks.c.position, chunks.c.quote,
                      chunks.c.locator, versions.c.body).join(versions, _CHK_VER_ON).where(*self._scoped_filter(scope))

    def _eligible_versions(self, conn, scope, *, embedding_id=None, dimensions=None):
        query = select(versions.c.document_id, versions.c.version).where(
            tuple_(versions.c.document_id, versions.c.version).in_(scope),
            versions.c.status == 'completed',
        )
        if embedding_id is not None:
            query = query.where(versions.c.embedding_id == embedding_id)
        if dimensions is not None:
            query = query.where(versions.c.dimensions == dimensions)
        return [(row[0], row[1]) for row in conn.execute(query).all()]

    def _load_lexical_versions(self, conn, eligible, loaded, missing):
        if missing:
            sorted_missing = sorted(set(missing))
            with ExitStack() as stack:
                for key in sorted_missing:
                    stack.enter_context(self._version_load_lock(('lex', key[0], key[1])))
                still_missing = []
                epochs: dict[tuple[str, int], int] = {}
                with self._cache_lock:
                    for key in sorted_missing:
                        cached = self._lex_cache.get(key)
                        if cached is not None:
                            self._lex_cache.move_to_end(key)
                            loaded[key] = cached
                        else:
                            still_missing.append(key)
                            epochs[key] = self._lex_epoch.get(key, 0)
                if still_missing:
                    q = (
                        select(
                            chunks.c.document_id, chunks.c.version, chunks.c.position,
                            chunks.c.quote, chunks.c.locator, versions.c.body,
                            versions.c.display_name, chunks.c.terms,
                        )
                        .join(versions, _CHK_VER_ON)
                        .where(tuple_(chunks.c.document_id, chunks.c.version).in_(still_missing))
                        .order_by(chunks.c.document_id, chunks.c.version, chunks.c.position)
                    )
                    grouped: dict[tuple[str, int], list[dict]] = {key: [] for key in still_missing}
                    for row in conn.execute(q).mappings():
                        grouped[(row['document_id'], row['version'])].append(dict(row))
                    # Build lexical structures outside _cache_lock; acquire lock only for O(1) insertion.
                    for key, raw_rows in grouped.items():
                        built = _build_lexical_version(raw_rows)
                        loaded[key] = built
                        self._put_lexical_cache(key, built, expected_epoch=epochs[key])
        return [loaded[key] for key in eligible if key in loaded]

    def _get_lexical_versions(self, scope):
        self._init_runtime_state()
        with self._connection_lock, self.engine.connect() as conn:
            eligible = self._eligible_versions(conn, scope)
            if not eligible:
                return []
            loaded = {}
            missing = []
            with self._cache_lock:
                for key in eligible:
                    cached = self._lex_cache.get(key)
                    if cached is not None:
                        self._lex_cache.move_to_end(key)
                        loaded[key] = cached
                    else:
                        missing.append(key)
            return self._load_lexical_versions(conn, eligible, loaded, missing)

    def _rank_lexical_blocks(
        self,
        version_blocks,
        words,
        limit,
        *,
        query_text=None,
        clause_refs=(),
        term_weights=None,
        fallback_parents=None,
        include_scores: bool = False,
    ):
        doc_count = sum(block['count'] for block in version_blocks)
        if doc_count <= 0:
            return []
        total_chars = sum(block['total_chars'] for block in version_blocks)
        all_words, norm_weights, norm_parents = _normalize_query_terms(
            words, clause_refs, term_weights, fallback_parents,
        )
        if not all_words:
            return []
        active_terms = []
        postings_by_term: dict[str, list[tuple[tuple[int, int], int, bool]]] = {}
        for word in all_words:
            term_hits: list[tuple[tuple[int, int], int, bool]] = []
            for b_idx, block in enumerate(version_blocks):
                for r_idx, tf, in_sec in block['postings'].get(word, ()):
                    term_hits.append(((b_idx, r_idx), tf, in_sec))
            if term_hits:
                active_terms.append((word, len(term_hits)))
                postings_by_term[word] = term_hits
        if not active_terms:
            return []
        clause_ref_set = set(clause_refs)
        top_pairs, tf_by_pair = _select_bm25_candidates(
            active_terms,
            postings_by_term,
            doc_count,
            clause_ref_set=clause_ref_set,
            term_weights=norm_weights,
            limit=limit,
            tie_key_fn=lambda pair: (
                version_blocks[pair[0]]['rows'][pair[1]]['document_id'],
                version_blocks[pair[0]]['rows'][pair[1]]['version'],
                version_blocks[pair[0]]['rows'][pair[1]]['position'],
            ),
        )
        rows = []
        for pair in top_pairs:
            base = version_blocks[pair[0]]['rows'][pair[1]]
            row = dict(base)
            row['_posting_tf'] = tf_by_pair.get(pair, {})
            rows.append(row)
        ranked = _bm25_rank(
            rows,
            doc_count,
            total_chars,
            active_terms,
            query_text=query_text,
            clause_refs=clause_refs,
            term_weights=norm_weights,
            fallback_parents=norm_parents,
            limit=limit,
            return_scores=include_scores,
        )
        if include_scores:
            out = []
            for score, r in ranked[:limit]:
                pub = _public_row(r)
                pub['_score'] = float(score)
                out.append(pub)
            return out
        return [_public_row(r) for r in ranked[:limit]]

    def _postings_version_meta(self, conn, eligible):
        """Fetch per-version stats/readiness metadata for L2 postings search (reusable across batch sub-queries)."""
        caps = self._caps(conn)
        if not (caps.get('postings') and caps.get('stats')):
            return None
        ver_rows = []
        for offset in range(0, len(eligible), _PK_FETCH_BATCH):
            scope_batch = eligible[offset:offset + _PK_FETCH_BATCH]
            ver_q = (
                select(
                    versions.c.document_id,
                    versions.c.version,
                    versions.c.chunk_count,
                    versions.c.total_chars,
                    versions.c.postings_ready,
                )
                .where(tuple_(versions.c.document_id, versions.c.version).in_(scope_batch))
            )
            ver_rows.extend(conn.execute(ver_q).mappings().all())
        if len(ver_rows) != len(eligible):
            return None
        if not all(
            bool(r['postings_ready']) and r['chunk_count'] is not None and r['total_chars'] is not None
            for r in ver_rows
        ):
            return None
        doc_count = sum(int(r['chunk_count']) for r in ver_rows)
        total_chars = sum(int(r['total_chars']) for r in ver_rows)
        ver_chunk_counts = {(r['document_id'], r['version']): int(r['chunk_count']) for r in ver_rows}
        return doc_count, total_chars, ver_chunk_counts

    def _schedule_missing_warmup(self, public_hits, missing, ver_chunk_counts) -> None:
        if not public_hits or not missing:
            return
        if sum(ver_chunk_counts.values()) > _LEX_CACHE_MAX_CHUNKS:
            return
        with self._cache_lock:
            if any(k in self._lex_oversized for k in ver_chunk_counts):
                return
            if sum(self._lex_ver_postings.get(k, 0) for k in ver_chunk_counts) > _LEX_CACHE_MAX_POSTINGS:
                return
        missing_set = set(missing)
        hit_versions = [
            k for k in dict.fromkeys((h['document_id'], h['version']) for h in public_hits)
            if k in missing_set
        ]
        ordered_candidates = hit_versions + [k for k in missing if k not in set(hit_versions)]
        to_warm: list[tuple[str, int]] = []
        warm_chunks = 0
        for k in ordered_candidates:
            cnt = ver_chunk_counts.get(k, _LEX_CACHE_MAX_CHUNKS + 1)
            if cnt <= _LEX_CACHE_MAX_CHUNKS and warm_chunks + cnt <= _LEX_CACHE_MAX_CHUNKS:
                to_warm.append(k)
                warm_chunks += cnt
        if to_warm:
            self._init_runtime_state()
            scope_set = frozenset(ver_chunk_counts)
            with self._lex_warm_lock:
                for k in to_warm:
                    prev_scope = self._lex_warm_scopes.get(k)
                    if prev_scope is None or len(scope_set) < len(prev_scope):
                        self._lex_warm_scopes[k] = scope_set
            self._schedule_lex_warmup(to_warm)

    def _lexical_via_postings(
        self,
        conn,
        eligible,
        words,
        limit,
        *,
        query_text=None,
        clause_refs=(),
        term_weights=None,
        fallback_parents=None,
        missing=None,
        include_scores: bool = False,
        schedule_warmup: bool = True,
        version_meta=None,
    ):
        """L2 persistent B-Tree inverted-index search with posting TF passthrough, DF guard, and async L1 warm-up."""
        if version_meta is None:
            version_meta = self._postings_version_meta(conn, eligible)
            if version_meta is None:
                return None
        all_query_words, norm_weights, norm_parents = _normalize_query_terms(
            words, clause_refs, term_weights, fallback_parents,
        )
        if not all_query_words:
            return []

        doc_count, total_chars, ver_chunk_counts = version_meta
        if doc_count <= 0:
            return []

        clause_ref_set = set(clause_refs)
        true_df: dict[str, int] = {}
        high_df_terms: set[str] = set()
        if doc_count > _POSTING_HIGH_DF_CORPUS_THRESHOLD:
            for offset in range(0, len(eligible), _PK_FETCH_BATCH):
                scope_batch = eligible[offset:offset + _PK_FETCH_BATCH]
                df_q = (
                    select(postings.c.term, func.count().label('df'))
                    .where(
                        postings.c.term.in_(all_query_words),
                        tuple_(postings.c.document_id, postings.c.version).in_(scope_batch),
                    )
                    .group_by(postings.c.term)
                )
                for term, cnt in conn.execute(df_q).all():
                    true_df[term] = true_df.get(term, 0) + int(cnt)
            selective = [
                t for t, df in true_df.items()
                if 0 < df <= _POSTING_HIGH_DF_CAP or t in clause_ref_set
            ]
            if selective:
                high_df_terms = {
                    t for t, df in true_df.items()
                    if df > _POSTING_HIGH_DF_CAP and t not in clause_ref_set
                }

        by_term: dict[str, list[tuple[str, int, int, int, bool]]] = {}
        normal_terms = [t for t in all_query_words if t not in high_df_terms]
        if normal_terms:
            for offset in range(0, len(eligible), _PK_FETCH_BATCH):
                scope_batch = eligible[offset:offset + _PK_FETCH_BATCH]
                posting_q = (
                    select(
                        postings.c.term,
                        postings.c.document_id,
                        postings.c.version,
                        postings.c.position,
                        postings.c.tf,
                        postings.c.in_section,
                    )
                    .where(
                        postings.c.term.in_(normal_terms),
                        tuple_(postings.c.document_id, postings.c.version).in_(scope_batch),
                    )
                )
                for term, doc_id, ver, pos, tf, in_sec in conn.execute(posting_q).all():
                    by_term.setdefault(term, []).append((doc_id, ver, pos, int(tf or 1), bool(in_sec)))

        # Cap ultra-high-DF generic terms on large corpora to avoid transferring massive posting lists.
        for term in high_df_terms:
            collected: list[tuple[str, int, int, int, bool]] = []
            for offset in range(0, len(eligible), _PK_FETCH_BATCH):
                scope_batch = eligible[offset:offset + _PK_FETCH_BATCH]
                capped_q = (
                    select(
                        postings.c.document_id,
                        postings.c.version,
                        postings.c.position,
                        postings.c.tf,
                        postings.c.in_section,
                    )
                    .where(
                        postings.c.term == term,
                        tuple_(postings.c.document_id, postings.c.version).in_(scope_batch),
                    )
                    .order_by(postings.c.in_section.desc(), postings.c.tf.desc(), postings.c.document_id, postings.c.version, postings.c.position)
                    .limit(_POSTING_HIGH_DF_CAP)
                )
                for doc_id, ver, pos, tf, in_sec in conn.execute(capped_q).all():
                    collected.append((doc_id, ver, pos, int(tf or 1), bool(in_sec)))
            if len(collected) > _POSTING_HIGH_DF_CAP:
                collected.sort(key=lambda r: (not r[4], -r[3], r[0], r[1], r[2]))
                collected = collected[:_POSTING_HIGH_DF_CAP]
            if collected:
                by_term.setdefault(term, []).extend(collected)

        active_terms = []
        for word in all_query_words:
            hits = by_term.get(word)
            if hits:
                df = true_df.get(word, len(hits))
                active_terms.append((word, df))
        if not active_terms:
            return []

        postings_by_term: dict[str, list[tuple[tuple[str, int, int], int, bool]]] = {
            word: [((doc_id, ver, pos), tf, in_sec) for doc_id, ver, pos, tf, in_sec in by_term[word]]
            for word, _ in active_terms
        }
        top_keys, tf_by_chunk = _select_bm25_candidates(
            active_terms,
            postings_by_term,
            doc_count,
            clause_ref_set=clause_ref_set,
            term_weights=norm_weights,
            limit=limit,
            tie_key_fn=lambda key: key,
        )

        rows = []
        for offset in range(0, len(top_keys), _PK_FETCH_BATCH):
            key_batch = top_keys[offset:offset + _PK_FETCH_BATCH]
            chunk_q = (
                select(
                    chunks.c.document_id, chunks.c.version, chunks.c.position,
                    chunks.c.quote, chunks.c.locator, versions.c.body,
                    versions.c.display_name, chunks.c.terms,
                )
                .join(versions, _CHK_VER_ON)
                .where(tuple_(chunks.c.document_id, chunks.c.version, chunks.c.position).in_(key_batch))
            )
            for r in conn.execute(chunk_q).mappings():
                row = dict(r)
                row['_posting_tf'] = tf_by_chunk.get((row['document_id'], row['version'], row['position']), {})
                rows.append(row)

        ranked = _bm25_rank(
            rows,
            doc_count,
            total_chars,
            active_terms,
            query_text=query_text,
            clause_refs=clause_refs,
            term_weights=norm_weights,
            fallback_parents=norm_parents,
            limit=limit,
            return_scores=include_scores,
            capped_terms=high_df_terms,
        )
        if include_scores:
            public_hits = []
            for score, r in ranked[:limit]:
                pub = _public_row(r)
                pub['_score'] = float(score)
                public_hits.append(pub)
        else:
            public_hits = [_public_row(r) for r in ranked[:limit]]

        if schedule_warmup and public_hits and missing:
            self._schedule_missing_warmup(public_hits, missing, ver_chunk_counts)

        return public_hits

    def lexical(
        self,
        scope,
        words,
        limit,
        *,
        query_text=None,
        clause_refs=(),
        term_weights=None,
        fallback_parents=None,
        include_scores: bool = False,
    ):
        if not scope or (not words and not clause_refs) or limit <= 0:
            return []
        self._init_runtime_state()
        with self._connection_lock, self.engine.connect() as conn:
            eligible = self._eligible_versions(conn, scope)
            if not eligible:
                return []
            loaded = {}
            missing = []
            with self._cache_lock:
                for key in eligible:
                    cached = self._lex_cache.get(key)
                    if cached is not None:
                        self._lex_cache.move_to_end(key)
                        loaded[key] = cached
                    else:
                        missing.append(key)
            if not missing:
                version_blocks = [loaded[key] for key in eligible]
            else:
                l2_hits = self._lexical_via_postings(
                    conn,
                    eligible,
                    words,
                    limit,
                    query_text=query_text,
                    clause_refs=clause_refs,
                    term_weights=term_weights,
                    fallback_parents=fallback_parents,
                    missing=missing,
                    include_scores=include_scores,
                )
                if l2_hits is not None:
                    return l2_hits
                version_blocks = self._load_lexical_versions(conn, eligible, loaded, missing)
        if not version_blocks:
            return []
        return self._rank_lexical_blocks(
            version_blocks,
            words,
            limit,
            query_text=query_text,
            clause_refs=clause_refs,
            term_weights=term_weights,
            fallback_parents=fallback_parents,
            include_scores=include_scores,
        )

    def lexical_batch(
        self,
        scope,
        queries,
        limit,
        *,
        include_scores: bool = False,
    ) -> list[list[dict]]:
        """Execute multiple lexical sub-queries sharing a single _eligible_versions round-trip and L1/L2 setup."""
        if not queries:
            return []
        if not scope or limit <= 0:
            return [[] for _ in queries]
        self._init_runtime_state()
        results: list[list[dict] | None] = [None] * len(queries)
        version_blocks = None
        pending_indices: list[int] = []
        with self._connection_lock, self.engine.connect() as conn:
            eligible = self._eligible_versions(conn, scope)
            if not eligible:
                return [[] for _ in queries]
            loaded = {}
            missing = []
            with self._cache_lock:
                for key in eligible:
                    cached = self._lex_cache.get(key)
                    if cached is not None:
                        self._lex_cache.move_to_end(key)
                        loaded[key] = cached
                    else:
                        missing.append(key)
            if not missing:
                version_blocks = [loaded[key] for key in eligible]
                pending_indices = list(range(len(queries)))
            else:
                version_meta = self._postings_version_meta(conn, eligible)
                all_l2_hits: list[dict] = []
                if version_meta is not None:
                    for idx, spec in enumerate(queries):
                        words = spec.get('words') or ()
                        clause_refs = spec.get('clause_refs') or ()
                        if not words and not clause_refs:
                            results[idx] = []
                            continue
                        hits = self._lexical_via_postings(
                            conn,
                            eligible,
                            words,
                            limit,
                            query_text=spec.get('query_text'),
                            clause_refs=clause_refs,
                            term_weights=spec.get('term_weights'),
                            fallback_parents=spec.get('fallback_parents'),
                            missing=missing,
                            include_scores=include_scores,
                            schedule_warmup=False,
                            version_meta=version_meta,
                        )
                        if hits is None:
                            pending_indices.append(idx)
                        else:
                            results[idx] = hits
                            if hits:
                                all_l2_hits.extend(hits)
                    if not pending_indices:
                        if all_l2_hits:
                            self._schedule_missing_warmup(all_l2_hits, missing, version_meta[2])
                        return [r or [] for r in results]
                else:
                    pending_indices = list(range(len(queries)))
                version_blocks = self._load_lexical_versions(conn, eligible, loaded, missing)

        if version_blocks:
            for idx in pending_indices:
                spec = queries[idx]
                words = spec.get('words') or ()
                clause_refs = spec.get('clause_refs') or ()
                if not words and not clause_refs:
                    results[idx] = []
                    continue
                results[idx] = self._rank_lexical_blocks(
                    version_blocks,
                    words,
                    limit,
                    query_text=spec.get('query_text'),
                    clause_refs=clause_refs,
                    term_weights=spec.get('term_weights'),
                    fallback_parents=spec.get('fallback_parents'),
                    include_scores=include_scores,
                )
        return [r or [] for r in results]

    def section_neighbors(
        self,
        seeds: list[dict],
        *,
        exclude_keys: set[tuple[str, int, int]],
        max_extra: int,
        window: int = 6,
    ) -> list[dict]:
        """Return adjacent/same-parent-clause chunks from L1 cache or narrow PK lookup for pure-lexical backfill."""
        if not seeds or max_extra <= 0:
            return []
        self._init_runtime_state()

        def _parent_clause(clause_val: str | None) -> str | None:
            if not clause_val:
                return None
            first = clause_val.split(',', 1)[0].strip()
            parts = first.split('.')
            if len(parts) >= 4:
                return '.'.join(parts[:3])
            if len(parts) == 3:
                return '.'.join(parts[:2])
            return None

        def _row_matches_seed(cand_row: dict, seed_pos: int, seed_section: str, seed_parent: str | None) -> bool:
            loc = cand_row.get('locator') or {}
            cand_clause = str(loc.get('clause') or '').strip()
            cand_section = str(loc.get('section') or '').strip()
            if seed_parent and cand_clause:
                cand_parts = [c.strip() for c in cand_clause.split(',') if c.strip()]
                if any(c == seed_parent or c.startswith(seed_parent + '.') for c in cand_parts):
                    return True
            if abs(cand_row['position'] - seed_pos) == 1 and seed_section and cand_section == seed_section:
                return True
            return False

        # Group seeds by (doc_id, ver) and collect candidate rows from L1 cache first; DB PK fetch only for cold docs.
        cold_keys_needed: set[tuple[str, int, int]] = set()
        cached_blocks: dict[tuple[str, int], dict] = {}
        seed_specs: list[tuple[tuple[str, int], int, str, str | None]] = []
        with self._cache_lock:
            for seed in seeds:
                loc = seed.get('locator') or {}
                seed_section = str(loc.get('section') or '').strip()
                seed_parent = _parent_clause(loc.get('clause'))
                if not seed_section and not seed_parent:
                    continue
                ver_key = (seed['document_id'], seed['version'])
                seed_pos = int(seed['position'])
                seed_specs.append((ver_key, seed_pos, seed_section, seed_parent))
                block = self._lex_cache.get(ver_key)
                if block is not None:
                    cached_blocks[ver_key] = block
                else:
                    span = window if seed_parent else 1
                    for pos in range(max(0, seed_pos - span), seed_pos + span + 1):
                        if pos != seed_pos and (ver_key[0], ver_key[1], pos) not in exclude_keys:
                            cold_keys_needed.add((ver_key[0], ver_key[1], pos))

        if not seed_specs:
            return []

        cold_by_key: dict[tuple[str, int, int], dict] = {}
        if cold_keys_needed:
            sorted_cold = sorted(cold_keys_needed)
            with self._connection_lock, self.engine.connect() as conn:
                for offset in range(0, len(sorted_cold), _PK_FETCH_BATCH):
                    batch = sorted_cold[offset:offset + _PK_FETCH_BATCH]
                    q = (
                        select(
                            chunks.c.document_id, chunks.c.version, chunks.c.position,
                            chunks.c.quote, chunks.c.locator, versions.c.body,
                        )
                        .join(versions, _CHK_VER_ON)
                        .where(
                            tuple_(chunks.c.document_id, chunks.c.version, chunks.c.position).in_(batch),
                            versions.c.status == 'completed',
                        )
                    )
                    for r in conn.execute(q).mappings():
                        row = dict(r)
                        cold_by_key[(row['document_id'], row['version'], row['position'])] = row

        extras: list[dict] = []
        seen = set(exclude_keys)
        for ver_key, seed_pos, seed_section, seed_parent in seed_specs:
            if len(extras) >= max_extra:
                break
            span = window if seed_parent else 1
            offsets = []
            for d in range(1, span + 1):
                offsets.append(-d)
                offsets.append(d)
            block = cached_blocks.get(ver_key)
            if block is not None:
                rows_tuple = block['rows']
                total = len(rows_tuple)
                for d in offsets:
                    if len(extras) >= max_extra:
                        break
                    pos = seed_pos + d
                    if pos < 0 or pos >= total:
                        continue
                    cand = rows_tuple[pos]
                    if cand['position'] != pos:
                        continue
                    ckey = (ver_key[0], ver_key[1], pos)
                    if ckey in seen:
                        continue
                    if _row_matches_seed(cand, seed_pos, seed_section, seed_parent):
                        seen.add(ckey)
                        extras.append(_public_row(cand))
            else:
                for d in offsets:
                    if len(extras) >= max_extra:
                        break
                    pos = seed_pos + d
                    if pos < 0:
                        continue
                    ckey = (ver_key[0], ver_key[1], pos)
                    if ckey in seen:
                        continue
                    cand = cold_by_key.get(ckey)
                    if cand is not None and _row_matches_seed(cand, seed_pos, seed_section, seed_parent):
                        seen.add(ckey)
                        extras.append(_public_row(cand))
        return extras

    def has_vectors(self, scope, embedding_id):
        query = select(versions.c.version).where(
            tuple_(versions.c.document_id, versions.c.version).in_(scope),
            versions.c.status == 'completed', versions.c.embedding_id == embedding_id,
        ).limit(1)
        with self._connection_lock, self.engine.connect() as conn:
            return conn.scalar(query) is not None

    def vector_search(self, scope, embedding_id, query_vector, limit):
        """Exact cosine search using immutable per-version float32 matrix cache with per-version singleflight."""
        if not scope or not query_vector or limit <= 0:
            return []
        self._init_runtime_state()
        dims = len(query_vector)
        use_np = np is not None
        q_vec = np.asarray(query_vector, dtype=np.float32) if use_np else array('f', query_vector)
        with self._connection_lock, self.engine.connect() as conn:
            eligible = self._eligible_versions(conn, scope, embedding_id=embedding_id, dimensions=dims)
            if not eligible:
                return []
            loaded: dict[tuple[str, int], tuple[object, tuple[dict, ...], int]] = {}
            missing = []
            with self._cache_lock:
                for doc_id, ver in eligible:
                    cache_key = (doc_id, ver, embedding_id, dims)
                    cached = self._vec_cache.get(cache_key)
                    if cached is not None and (isinstance(cached[0], tuple) != use_np):
                        self._vec_cache.move_to_end(cache_key)
                        loaded[(doc_id, ver)] = cached
                    else:
                        missing.append((doc_id, ver))
            if missing:
                sorted_missing = sorted(set(missing))
                with ExitStack() as stack:
                    for doc_id, ver in sorted_missing:
                        stack.enter_context(self._version_load_lock(('vec', doc_id, ver, embedding_id, dims)))
                    still_missing = []
                    with self._cache_lock:
                        for doc_id, ver in sorted_missing:
                            cache_key = (doc_id, ver, embedding_id, dims)
                            cached = self._vec_cache.get(cache_key)
                            if cached is not None and (isinstance(cached[0], tuple) != use_np):
                                self._vec_cache.move_to_end(cache_key)
                                loaded[(doc_id, ver)] = cached
                            else:
                                still_missing.append((doc_id, ver))

                    if still_missing:
                        has_blob = bool(self._caps(conn).get('embedding_blob'))
                        expected_bytes = dims * 4
                        select_cols = [
                            chunks.c.document_id, chunks.c.version, chunks.c.position,
                            chunks.c.quote, chunks.c.locator, versions.c.body, chunks.c.embedding,
                        ]
                        if has_blob:
                            select_cols.append(chunks.c.embedding_blob)
                        q = (
                            select(*select_cols)
                            .join(versions, _CHK_VER_ON)
                            .where(
                                tuple_(chunks.c.document_id, chunks.c.version).in_(still_missing),
                                versions.c.embedding_id == embedding_id,
                                versions.c.dimensions == dims,
                            )
                            .order_by(chunks.c.document_id, chunks.c.version, chunks.c.position)
                        )
                        grouped_blobs: dict[tuple[str, int], list] = {k: [] for k in still_missing}
                        grouped_vecs: dict[tuple[str, int], list] = {k: [] for k in still_missing}
                        grouped_rows: dict[tuple[str, int], list[dict]] = {k: [] for k in still_missing}
                        for row in conn.execute(q).mappings():
                            key = (row['document_id'], row['version'])
                            blob = row['embedding_blob'] if has_blob else None
                            if blob is not None and len(blob) == expected_bytes:
                                if use_np:
                                    if grouped_vecs[key]:
                                        grouped_vecs[key].append(np.frombuffer(blob, dtype='<f4'))
                                    else:
                                        grouped_blobs[key].append(blob)
                                else:
                                    grouped_vecs[key].append(array('f', _unpack_embedding(blob, dims)))
                                grouped_rows[key].append(_public_row(row))
                                continue
                            emb = row['embedding']
                            if emb is None or len(emb) != dims:
                                continue
                            if use_np:
                                if grouped_blobs[key]:
                                    prefix = np.frombuffer(b''.join(grouped_blobs[key]), dtype='<f4').reshape(-1, dims)
                                    grouped_vecs[key].extend(prefix)
                                    grouped_blobs[key].clear()
                                grouped_vecs[key].append(emb)
                            else:
                                grouped_vecs[key].append(array('f', emb))
                            grouped_rows[key].append(_public_row(row))

                        # Perform expensive blob concatenation & numpy conversion completely OUTSIDE _cache_lock.
                        built_entries: dict[tuple[str, int], tuple[object, tuple[dict, ...], int]] = {}
                        for key in still_missing:
                            blobs = grouped_blobs[key]
                            vecs = grouped_vecs[key]
                            if use_np:
                                if blobs:
                                    mat = np.frombuffer(
                                        b''.join(blobs), dtype='<f4',
                                    ).reshape(-1, dims).astype(np.float32, copy=False)
                                    num_floats = int(mat.size)
                                    rows_tuple = tuple(grouped_rows[key])
                                elif vecs:
                                    mat = np.asarray(vecs, dtype=np.float32)
                                    num_floats = int(mat.size)
                                    rows_tuple = tuple(grouped_rows[key])
                                else:
                                    mat = np.empty((0, dims), dtype=np.float32)
                                    rows_tuple = ()
                                    num_floats = 0
                            else:
                                if vecs:
                                    mat = tuple(vecs)
                                    num_floats = len(vecs) * dims
                                    rows_tuple = tuple(grouped_rows[key])
                                else:
                                    mat = ()
                                    rows_tuple = ()
                                    num_floats = 0
                            built_entries[key] = (mat, rows_tuple, num_floats)

                        with self._cache_lock:
                            for key, entry in built_entries.items():
                                loaded[key] = entry
                                num_floats = entry[2]
                                if num_floats <= _VEC_CACHE_MAX_FLOATS:
                                    cache_key = (key[0], key[1], embedding_id, dims)
                                    if cache_key in self._vec_cache:
                                        self._vec_cache_floats -= self._vec_cache[cache_key][2]
                                    self._vec_cache[cache_key] = entry
                                    self._vec_cache.move_to_end(cache_key)
                                    self._vec_cache_floats += num_floats
                                    while self._vec_cache_floats > _VEC_CACHE_MAX_FLOATS and len(self._vec_cache) > 1:
                                        _, (_, _, evicted_floats) = self._vec_cache.popitem(last=False)
                                        self._vec_cache_floats -= evicted_floats

        candidates = []
        for key in eligible:
            entry = loaded.get(key)
            if entry is None:
                continue
            mat, rows_tuple, _ = entry
            if not rows_tuple:
                continue
            if use_np:
                scores = mat @ q_vec
                pos_indices = np.flatnonzero(scores > 0.0)
                if pos_indices.size == 0:
                    continue
                if pos_indices.size > limit:
                    pos_scores = scores[pos_indices]
                    top_local = np.argpartition(pos_scores, -limit)[-limit:]
                    selected = pos_indices[top_local]
                else:
                    selected = pos_indices
                for idx in selected:
                    i = int(idx)
                    candidates.append((float(scores[i]), rows_tuple[i]))
            else:
                ver_hits = []
                for vec, row in zip(mat, rows_tuple):
                    score = float(_dot(vec, q_vec))
                    if score > 0.0:
                        ver_hits.append((score, row))
                if len(ver_hits) > limit:
                    ver_hits = nsmallest(
                        limit,
                        ver_hits,
                        key=lambda hit: (-hit[0], hit[1]['document_id'], hit[1]['version'], hit[1]['position']),
                    )
                candidates.extend(ver_hits)
        hits = nsmallest(
            limit,
            candidates,
            key=lambda hit: (-hit[0], hit[1]['document_id'], hit[1]['version'], hit[1]['position']),
        )
        return [row for _, row in hits]

    @contextmanager
    def vectors(self, scope, embedding_id, dimensions):
        with self._connection_lock, self.engine.connect() as conn:
            has_blob = bool(self._caps(conn).get('embedding_blob'))
            extra_cols = (chunks.c.embedding, chunks.c.embedding_blob) if has_blob else (chunks.c.embedding,)
            query = self._scoped_chunks(scope).add_columns(*extra_cols).where(
                versions.c.embedding_id == embedding_id, versions.c.dimensions == dimensions,
            )
            result = conn.execution_options(yield_per=64).execute(query).mappings()

            def _iter_rows():
                for row in result:
                    emb = None
                    if has_blob:
                        unpacked = _unpack_embedding(row['embedding_blob'], dimensions)
                        if unpacked is not None:
                            emb = unpacked.tolist() if hasattr(unpacked, 'tolist') else unpacked
                    if emb is None:
                        emb = row['embedding']
                    if emb is None or len(emb) != dimensions:
                        continue
                    out = _public_row(row)
                    out['embedding'] = emb
                    yield out

            yield _iter_rows()

    def embedding_backlog(self, embedding_id):
        """Completed versions that new turns may search but that lack vectors from this embedding model."""
        query = self._embedding_backlog_query(embedding_id).add_columns(
            versions.c.version, versions.c.embedding_id).order_by(versions.c.document_id, versions.c.version)
        with self._connection_lock, self.engine.connect() as conn:
            return [tuple(row) for row in conn.execute(query)]

    def embedding_backlog_count(self, embedding_id):
        query = select(func.count()).select_from(self._embedding_backlog_query(embedding_id).subquery())
        with self._connection_lock, self.engine.connect() as conn:
            return conn.scalar(query)

    @staticmethod
    def _embedding_backlog_query(embedding_id):
        return select(versions.c.document_id).join(documents, _VER_DOC_ON).where(
            versions.c.status == 'completed', ~documents.c.deleted,
            or_(versions.c.version == documents.c.active_version, versions.c.version == documents.c.latest_version),
            or_(versions.c.embedding_id.is_(None), versions.c.embedding_id != embedding_id),
        )

    def chunk_quotes(self, document_id, version):
        query = select(chunks.c.position, chunks.c.quote).where(*_key(chunks, document_id, version)).order_by(
            chunks.c.position)
        with self._connection_lock, self.engine.connect() as conn:
            return [tuple(row) for row in conn.execute(query)]

    def chunk_contexts(self, document_id, version):
        """Return (position, quote, locator, file_name) for Contextual Retrieval embedding backfill."""
        title = func.coalesce(versions.c.display_name, versions.c.body['file_name'].as_string())
        query = (
            select(chunks.c.position, chunks.c.quote, chunks.c.locator, title)
            .join(versions, _CHK_VER_ON)
            .where(*_key(chunks, document_id, version))
            .order_by(chunks.c.position)
        )
        with self._connection_lock, self.engine.connect() as conn:
            return [(row[0], row[1], row[2] or {}, row[3] or '') for row in conn.execute(query)]

    def set_embeddings(self, document_id, version, previous, embedding_id, vectors):
        """Swap the vectors of an immutable completed version atomically using byte-bounded CASE WHEN batches."""
        if not vectors or any(vec is None for _, vec in vectors):
            return False
        valid = list(vectors)
        dims = len(valid[0][1])
        if dims <= 0 or any(len(vec) != dims for _, vec in valid):
            return False
        unique_positions = {pos for pos, _ in valid}
        with self._transaction() as conn:
            row = conn.execute(select(versions.c.status, versions.c.embedding_id).where(
                *_key(versions, document_id, version)).with_for_update()).first()
            if row is None or row.status != 'completed' or row.embedding_id != previous:
                return False
            total_chunks = int(conn.scalar(
                select(func.count()).select_from(chunks).where(*_key(chunks, document_id, version))
            ) or 0)
            if total_chunks <= 0 or len(unique_positions) < total_chunks:
                return False
            caps = self._caps(conn)
            has_blob = bool(caps.get('embedding_blob'))
            keep_json = (not has_blob) or (self.postgres and bool(caps.get('pgvector')))
            per_row_bytes = (dims * 4 if has_blob else 0) + (dims * 12 if keep_json else 0) + 64
            batch_size = max(1, min(_EMBED_UPDATE_BATCH, _EMBED_UPDATE_MAX_BYTES // max(per_row_bytes, 1)))
            for offset in range(0, len(valid), batch_size):
                batch = valid[offset:offset + batch_size]
                positions = [pos for pos, _ in batch]
                if has_blob:
                    blob_whens = [
                        (chunks.c.position == pos, bindparam(f'b_{idx}', value=_pack_embedding(vec), type_=LONG_BLOB))
                        for idx, (pos, vec) in enumerate(batch)
                    ]
                    blob_case = case(*blob_whens)
                    if keep_json:
                        emb_whens = [
                            (chunks.c.position == pos, bindparam(f'e_{idx}', value=vec, type_=chunks.c.embedding.type))
                            for idx, (pos, vec) in enumerate(batch)
                        ]
                        update_values = {'embedding': case(*emb_whens), 'embedding_blob': blob_case}
                    else:
                        update_values = {'embedding': None, 'embedding_blob': blob_case}
                else:
                    emb_whens = [
                        (chunks.c.position == pos, bindparam(f'e_{idx}', value=vec, type_=chunks.c.embedding.type))
                        for idx, (pos, vec) in enumerate(batch)
                    ]
                    update_values = {'embedding': case(*emb_whens)}
                conn.execute(
                    update(chunks)
                    .where(*_key(chunks, document_id, version), chunks.c.position.in_(positions))
                    .values(**update_values)
                )
            if self.postgres and caps.get('pgvector'):
                conn.execute(text(
                    f'UPDATE {chunks.name} SET embedding_vec = (embedding::text)::vector '
                    'WHERE document_id = :d AND version = :v '
                    "AND (CASE WHEN embedding IS NOT NULL AND json_typeof(embedding::json) = 'array' "
                    '     THEN json_array_length(embedding::json) ELSE 0 END) > 0'
                ), {'d': document_id, 'v': version})
            conn.execute(update(versions).where(*_key(versions, document_id, version)).values(
                embedding_id=embedding_id, dimensions=dims))
        self._invalidate_version_cache(document_id, version)
        return True
