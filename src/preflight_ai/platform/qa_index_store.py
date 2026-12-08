from array import array
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from functools import lru_cache
from heapq import nsmallest
import math
from math import log
import re
import struct
from threading import Lock
from unicodedata import normalize
from uuid import uuid4

try:
    import numpy as np
except ImportError:
    np = None

_dot = getattr(math, 'sumprod', lambda a, b: sum(x * y for x, y in zip(a, b)))
from sqlalchemy import (
    JSON, Boolean, Column, ForeignKey, ForeignKeyConstraint, Index, Integer, MetaData,
    String, Table, Text, bindparam, case, column, create_engine, event, false, func,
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
    char_length_expr,
    db_now,
    dialect_flags,
    ensure_index,
    insert_ignore,
    normalize_database_url,
    schema_lock,
    server_engine_kwargs,
)
from preflight_ai.platform.qa_sync_ledger import WORKER_WAKE_CHANNEL, pg_notify


metadata = MetaData()
qa_sync_ledger.prepare(metadata)
WORKBENCH_FILE_ORIGIN = 'https://qa-workbench-originals.invalid'
documents = Table(
    'qa_index_documents', metadata,
    Column('document_id', String(128), primary_key=True),
    Column('latest_version', Integer, nullable=False),
    Column('disabled_through', Integer, nullable=False),
    Column('active_version', Integer),
    Column('enabled', Boolean, nullable=False, server_default=true()),
    Column('deleted', Boolean, nullable=False, server_default=false()),
)
versions = Table(
    'qa_index_versions', metadata,
    Column('document_id', ForeignKey(documents.c.document_id), primary_key=True),
    Column('version', Integer, primary_key=True),
    Column('body', JSON, nullable=False),  # Immutable original name, URL and optional legacy digest.
    Column('display_name', Text),
    Column('category', Text),
    Column('actual_format', String(8)),
    Column('status', String(16), nullable=False),
    Column('error', JSON),
    Column('queued_at', EPOCH_FLOAT, nullable=False),
    Column('lease', String(32)),
    Column('lease_until', EPOCH_FLOAT),
    Column('embedding_id', String(512)),
    Column('dimensions', Integer),
)
Index('ix_qa_index_versions_queue', versions.c.status, versions.c.queued_at)
chunks = Table(
    'qa_index_chunks', metadata,
    Column('document_id', String(128), primary_key=True),
    Column('version', Integer, primary_key=True),
    Column('position', Integer, primary_key=True),
    Column('quote', LONG_TEXT, nullable=False),
    Column('locator', JSON, nullable=False),
    Column('terms', LONG_TEXT, nullable=False),
    Column('embedding', JSON(none_as_null=True)),
    Column('embedding_blob', LONG_BLOB),
    ForeignKeyConstraint(['document_id', 'version'], [versions.c.document_id, versions.c.version]),
)
postings = Table(
    'qa_index_postings', metadata,
    Column(
        'term',
        String(64).with_variant(MYSQL_VARCHAR(64, collation='utf8mb4_bin'), 'mysql'),
        primary_key=True,
    ),
    Column('document_id', String(128), primary_key=True),
    Column('version', Integer, primary_key=True),
    Column('position', Integer, primary_key=True),
    Column('tf', Integer, nullable=False, default=1),
    Column('in_section', Boolean, nullable=False, server_default=false()),
)
Index('ix_qa_index_postings_doc_ver', postings.c.document_id, postings.c.version)
outbox = Table(
    'qa_index_outbox', metadata,
    Column('document_id', String(128), primary_key=True),
    Column('version', Integer, primary_key=True),
    Column('status', String(16), primary_key=True),
    Column('payload', JSON, nullable=False),
    Column('ready_at', EPOCH_FLOAT),
    Column('attempts', Integer, nullable=False),
    Column('lease', String(32)),
    Column('lease_until', EPOCH_FLOAT),
    ForeignKeyConstraint(['document_id', 'version'], [versions.c.document_id, versions.c.version]),
)
Index('ix_qa_index_outbox_ready', outbox.c.ready_at)


def _formal_source():
    return ~func.coalesce(versions.c.body['file_url'].as_string(), '').startswith(
        WORKBENCH_FILE_ORIGIN + '/', autoescape=True,
    )


def active_scope_query(*, include_workbench=False):
    """Composable so a turn freezes document titles and the active FAQ set in one read."""
    title = func.coalesce(versions.c.display_name, versions.c.body['file_name'].as_string()).label('file_name')
    return select(versions.c.document_id, versions.c.version, title).join(documents).where(
        documents.c.active_version == versions.c.version, documents.c.enabled, ~documents.c.deleted,
        true() if include_workbench else _formal_source(),
    ).order_by(versions.c.document_id)


_BM25_K1 = 1.5
_BM25_B = 0.75
_CLAUSE_REF = re.compile(r'(?<![a-z0-9.])\d+(?:\.\d+)+(?![a-z0-9]|\.[0-9])')


def _is_cjk(word):
    return bool(word) and '\u3400' <= word[0] <= '\u9fff'


@lru_cache(maxsize=4096)
def _alnum_pattern(word):
    if '.' in word:
        return re.compile(r'(?<![a-z0-9.])' + re.escape(word) + r'(?![a-z0-9]|\.[0-9])')
    return re.compile(r'(?<![a-z0-9])' + re.escape(word) + r'(?![a-z0-9])')


def _bm25_rank(rows, doc_count, total_chars, active_terms, *, query_text=None, clause_refs=()):
    avg_chars = max(total_chars / max(doc_count, 1), 1.0)
    term_specs = []
    idf_by_word = {}
    for word, df in active_terms:
        idf = log((doc_count - df + 0.5) / (df + 0.5) + 1.0)
        idf_by_word[word] = idf
        is_cjk = _is_cjk(word)
        weight = (0.5 if len(word) == 1 else 1.0 + 0.1 * min(len(word) - 2, 4)) if is_cjk else 1.0
        pattern = None if is_cjk else _alnum_pattern(word)
        term_specs.append((word, is_cjk, pattern, idf, weight))

    norm_query = normalize('NFKC', query_text).casefold() if query_text else ''
    if not clause_refs:
        if norm_query:
            clause_refs = tuple(dict.fromkeys(_CLAUSE_REF.findall(norm_query)))
        else:
            clause_refs = tuple(word for word, _ in active_terms if _CLAUSE_REF.fullmatch(word))

    phrase_pairs = []
    active_words = [word for word, _ in active_terms]
    for i in range(len(active_words) - 1):
        w1, w2 = active_words[i], active_words[i + 1]
        if len(w1) < 2 or len(w2) < 2 or w1 in w2 or w2 in w1:
            continue
        if not norm_query or f'{w1}{w2}' in norm_query or f'{w1} {w2}' in norm_query:
            phrase_pairs.append((w1, w2, 1.5 * min(idf_by_word[w1], idf_by_word[w2])))

    scored = []
    for row in rows:
        quote = row['quote']
        norm_quote = row.get('_norm_quote')
        if norm_quote is None:
            norm_quote = normalize('NFKC', quote).casefold()
        terms_str = row['terms']
        dl_norm = _BM25_K1 * (1.0 - _BM25_B + _BM25_B * (max(len(quote), 1) / avg_chars))
        norm_section = row.get('_norm_section')
        norm_clause = row.get('_norm_clause')
        if norm_section is None or norm_clause is None:
            locator = row['locator'] or {}
            norm_section = normalize('NFKC', str(locator.get('section') or '')).casefold()
            norm_clause = normalize('NFKC', str(locator.get('clause') or '')).strip().casefold()

        score = 0.0
        for word, is_cjk, pattern, idf, weight in term_specs:
            if f' {word} ' not in terms_str:
                continue
            tf = norm_quote.count(word) if is_cjk else len(pattern.findall(norm_quote))
            in_quote = tf > 0
            if not in_quote:
                tf = 1
            score += weight * idf * (tf * (_BM25_K1 + 1.0)) / (tf + dl_norm)
            if in_quote and ((is_cjk and len(word) >= 3) or (not is_cjk and len(word) >= 4)):
                score += 0.5 * idf * min(len(word) / 4.0, 2.0)
            if norm_section and (not is_cjk or len(word) >= 2):
                in_section = (word in norm_section) if is_cjk else bool(pattern.search(norm_section))
                if in_section:
                    score += 1.5 * idf

        for w1, w2, boost in phrase_pairs:
            if f'{w1}{w2}' in norm_quote or f'{w1} {w2}' in norm_quote:
                score += boost

        if clause_refs and norm_clause:
            clause_nums = set(_CLAUSE_REF.findall(norm_clause))
            for ref in clause_refs:
                if ref == norm_clause or ref in clause_nums:
                    score += 12.0
                elif any(num.startswith(ref + '.') for num in clause_nums):
                    score += 3.0

        scored.append((score, row))

    scored.sort(key=lambda item: (-item[0], item[1]['document_id'], item[1]['version'], item[1]['position']))
    return [row for _, row in scored]


_MAX_OUTBOX_ATTEMPTS = 20
_CHUNK_INSERT_BATCH = 256
_POSTING_INSERT_BATCH = 1000
_PK_FETCH_BATCH = 500
_MAX_POSTING_TERM_LEN = 64
_VEC_CACHE_MAX_FLOATS = 64_000_000
_LEX_CACHE_MAX_CHUNKS = 60_000
_TS_QUERY_SAFE = re.compile(r'[\u3400-\u9fffa-z0-9._-]+', re.I)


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


def _build_posting_rows(document_id: str, version: int, records) -> list[dict]:
    """Extract deduplicated inverted-index posting rows with term frequency and section-hit flags."""
    rows: list[dict] = []
    for idx, record in enumerate(records):
        position = record['position'] if 'position' in record else idx
        terms_text = record.get('terms') or ''
        tokens = {tok for tok in terms_text.split() if tok and len(tok) <= _MAX_POSTING_TERM_LEN}
        if not tokens:
            continue
        quote = record.get('quote') or ''
        norm_quote = normalize('NFKC', quote).casefold()
        locator = record.get('locator') or {}
        norm_section = normalize('NFKC', str(locator.get('section') or '')).casefold()
        for token in sorted(tokens):
            is_cjk = _is_cjk(token)
            if is_cjk:
                tf = norm_quote.count(token)
                in_sec = bool(norm_section and len(token) >= 2 and token in norm_section)
            else:
                pattern = _alnum_pattern(token)
                tf = len(pattern.findall(norm_quote))
                in_sec = bool(norm_section and pattern.search(norm_section))
            rows.append({
                'term': token,
                'document_id': document_id,
                'version': version,
                'position': position,
                'tf': max(int(tf), 1),
                'in_section': in_sec,
            })
    return rows


def _replace_postings(conn, document_id: str, version: int, records) -> None:
    conn.execute(postings.delete().where(*_key(postings, document_id, version)))
    posting_rows = _build_posting_rows(document_id, version, records)
    for offset in range(0, len(posting_rows), _POSTING_INSERT_BATCH):
        batch = posting_rows[offset:offset + _POSTING_INSERT_BATCH]
        if batch:
            conn.execute(insert_ignore(conn, postings, batch))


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
    postings: dict[str, list[int]] = {}
    total_chars = 0
    for idx, row in enumerate(raw_rows):
        quote = row['quote']
        total_chars += len(quote)
        locator = row['locator'] or {}
        entry = {
            'document_id': row['document_id'],
            'version': row['version'],
            'position': row['position'],
            'quote': quote,
            'locator': row['locator'],
            'body': row['body'],
            'terms': row['terms'],
            '_norm_quote': normalize('NFKC', quote).casefold(),
            '_norm_section': normalize('NFKC', str(locator.get('section') or '')).casefold(),
            '_norm_clause': normalize('NFKC', str(locator.get('clause') or '')).strip().casefold(),
        }
        entries.append(entry)
        for token in set(row['terms'].split()):
            postings.setdefault(token, []).append(idx)
    return {
        'count': len(entries),
        'total_chars': total_chars,
        'rows': tuple(entries),
        'postings': {k: tuple(v) for k, v in postings.items()},
    }


def _pg_tsquery_expr(words):
    """Build a safe OR tsquery string for PostgreSQL 'simple' configuration."""
    parts = []
    for word in words:
        cleaned = word.replace("'", '').strip()
        if cleaned and _TS_QUERY_SAFE.fullmatch(cleaned):
            parts.append(f"'{cleaned}'")
    return ' | '.join(parts)


def _key(table, document_id, version):
    return (table.c.document_id == document_id, table.c.version == version)


def _version_key(table, row):
    return [col == row[col.name] for col in table.primary_key.columns]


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


class IndexStore:
    include_workbench = False
    max_outbox_attempts = _MAX_OUTBOX_ATTEMPTS

    def __init__(self, database_url, *, initialize=False):
        normalized = normalize_database_url(database_url)
        url = make_url(normalized)
        options = server_engine_kwargs(normalized, json_serializer=qa_sync_ledger.json_text)
        self._connection_lock = nullcontext()
        self._in_memory_sqlite = url.get_backend_name() == 'sqlite' and url.database in (None, '', ':memory:')
        if self._in_memory_sqlite:
            # An in-memory database shares a single connection, including its transaction state.
            self._connection_lock = Lock()
            options.update(poolclass=StaticPool, connect_args={'check_same_thread': False})
        self.engine = create_engine(url, **options)
        self.postgres, self.mysql, self.sqlite = dialect_flags(self.engine)
        self.server_db = self.postgres or self.mysql
        if self.sqlite and not self._in_memory_sqlite:
            event.listen(self.engine, 'connect', _set_sqlite_busy_timeout)
        self._init_runtime_state()
        if initialize:
            self.initialize()

    def _init_runtime_state(self):
        if not hasattr(self, '_schema_caps_lock'):
            self._schema_caps_lock = Lock()
            self._schema_caps = None
        if not hasattr(self, '_cache_lock'):
            self._cache_lock = Lock()
            self._vec_cache = OrderedDict()
            self._vec_cache_floats = 0
            self._lex_cache = OrderedDict()
            self._lex_cache_chunks = 0

    def initialize(self):
        if self.sqlite and not self._in_memory_sqlite:
            with self.engine.connect() as conn:
                conn.exec_driver_sql('PRAGMA journal_mode=WAL')
        with self._transaction() as conn:
            with schema_lock(conn, 'preflight_qa_index_schema', 1176505608):
                metadata.create_all(conn)
        self.ensure_schema()

    def ensure_schema(self):
        """Idempotently add postings, embedding_blob, stats columns, hot indexes, PG terms_tsv+GIN, and optional pgvector."""
        with self._transaction() as conn:
            with schema_lock(conn, 'preflight_qa_index_schema', 1176505608):
                ensure_index(
                    conn,
                    versions.name,
                    'ix_qa_index_versions_active_queue',
                    'queued_at, lease_until',
                    where_sql="status IN ('pending', 'processing')",
                    mysql_columns_sql='status, queued_at, lease_until',
                )
                ensure_index(
                    conn,
                    outbox.name,
                    'ix_qa_index_outbox_pending',
                    'ready_at, lease_until',
                    where_sql='ready_at IS NOT NULL',
                    mysql_columns_sql='ready_at, lease_until',
                )
                insp = inspect(conn)
                # Persistent inverted-index postings table & (document_id, version) cleanup index.
                if not insp.has_table(postings.name):
                    try:
                        postings.create(conn, checkfirst=True)
                    except SQLAlchemyError as exc:
                        if not (self.mysql and _is_mysql_table_exists_error(exc)):
                            raise
                ensure_index(
                    conn,
                    postings.name,
                    'ix_qa_index_postings_doc_ver',
                    'document_id, version',
                )
                # Precomputed chunk_count, total_chars & postings_ready on qa_index_versions.
                ver_cols = {c['name'] for c in insp.get_columns(versions.name)}
                for col_name, col_type in (
                    ('chunk_count', 'INTEGER'),
                    ('total_chars', 'INTEGER'),
                    ('postings_ready', 'BOOLEAN'),
                ):
                    if col_name not in ver_cols:
                        try:
                            conn.execute(text(f'ALTER TABLE qa_index_versions ADD COLUMN {col_name} {col_type}'))
                        except SQLAlchemyError as exc:
                            if not (self.mysql and _is_mysql_duplicate_column_error(exc)):
                                raise
                # Compact float32 binary embedding column on qa_index_chunks.
                chunk_cols = {c['name'] for c in insp.get_columns(chunks.name)}
                blob_type = 'MEDIUMBLOB' if self.mysql else ('BYTEA' if self.postgres else 'BLOB')
                if 'embedding_blob' not in chunk_cols:
                    try:
                        conn.execute(text(f'ALTER TABLE qa_index_chunks ADD COLUMN embedding_blob {blob_type}'))
                    except SQLAlchemyError as exc:
                        if not (self.mysql and _is_mysql_duplicate_column_error(exc)):
                            raise
                # Backfill stats for existing completed versions (idempotent).
                if self.postgres:
                    conn.execute(text(
                        'UPDATE qa_index_versions v '
                        'SET chunk_count = COALESCE(s.cnt, 0), total_chars = COALESCE(s.chars, 0) '
                        'FROM ('
                        '  SELECT document_id, version, COUNT(*) AS cnt, COALESCE(SUM(LENGTH(quote)), 0) AS chars '
                        '  FROM qa_index_chunks GROUP BY document_id, version'
                        ') s '
                        'WHERE v.document_id = s.document_id AND v.version = s.version '
                        "AND v.status = 'completed' AND (v.chunk_count IS NULL OR v.total_chars IS NULL)"
                    ))
                else:
                    len_fn = 'CHAR_LENGTH' if self.mysql else 'LENGTH'
                    missing_stats = conn.execute(text(
                        'SELECT document_id, version FROM qa_index_versions '
                        "WHERE status = 'completed' AND (chunk_count IS NULL OR total_chars IS NULL)"
                    )).all()
                    for doc_id, ver in missing_stats:
                        row = conn.execute(text(
                            f'SELECT COUNT(*), COALESCE(SUM({len_fn}(quote)), 0) FROM qa_index_chunks '
                            'WHERE document_id = :d AND version = :v'
                        ), {'d': doc_id, 'v': ver}).one()
                        conn.execute(text(
                            'UPDATE qa_index_versions SET chunk_count = :c, total_chars = :t '
                            'WHERE document_id = :d AND version = :v'
                        ), {'c': int(row[0]), 't': int(row[1]), 'd': doc_id, 'v': ver})

                has_tsv = False
                has_pgvector = False
                if self.postgres:
                    if 'terms_tsv' not in chunk_cols:
                        conn.execute(text('ALTER TABLE qa_index_chunks ADD COLUMN terms_tsv tsvector'))
                    conn.execute(text(
                        'CREATE INDEX IF NOT EXISTS ix_qa_index_chunks_terms_tsv_gin '
                        'ON qa_index_chunks USING gin (terms_tsv)'
                    ))
                    has_tsv = True

                    # Check pgvector extension availability without ever failing if absent.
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
                            conn.execute(text('ALTER TABLE qa_index_chunks ADD COLUMN embedding_vec vector'))
                        has_pgvector = True

        # Per-version idempotent backfill of persistent inverted-index postings outside schema_lock.
        with self._transaction() as conn:
            missing_postings = conn.execute(text(
                'SELECT document_id, version FROM qa_index_versions '
                "WHERE status = 'completed' AND (postings_ready IS NULL OR postings_ready = FALSE)"
            )).all()
        for doc_id, ver in missing_postings:
            with self._transaction() as conn:
                ver_row = conn.execute(
                    select(versions.c.status, column('postings_ready'))
                    .select_from(versions)
                    .where(*_key(versions, doc_id, ver))
                    .with_for_update()
                ).first()
                if ver_row is None or ver_row[0] != 'completed' or bool(ver_row[1]):
                    continue
                chunk_rows = conn.execute(
                    select(chunks.c.position, chunks.c.quote, chunks.c.locator, chunks.c.terms)
                    .where(*_key(chunks, doc_id, ver))
                    .order_by(chunks.c.position)
                ).mappings().all()
                _replace_postings(conn, doc_id, ver, chunk_rows)
                conn.execute(text(
                    'UPDATE qa_index_versions SET postings_ready = TRUE '
                    'WHERE document_id = :d AND version = :v'
                ), {'d': doc_id, 'v': ver})

        # Incremental batched backfill of terms_tsv on PG outside the schema advisory lock.
        if self.postgres and has_tsv:
            while True:
                with self._transaction() as conn:
                    res = conn.execute(text(
                        "UPDATE qa_index_chunks SET terms_tsv = to_tsvector('simple', terms) "
                        'WHERE ctid IN (SELECT ctid FROM qa_index_chunks WHERE terms_tsv IS NULL LIMIT 2000)'
                    ))
                    if not res.rowcount:
                        break
        if self.postgres and has_pgvector:
            while True:
                with self._transaction() as conn:
                    res = conn.execute(text(
                        "UPDATE qa_index_chunks SET embedding_vec = (embedding::text)::vector "
                        'WHERE ctid IN ('
                        '  SELECT ctid FROM qa_index_chunks '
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
                'tsv': has_tsv,
                'pgvector': has_pgvector,
                'postings': True,
                'embedding_blob': True,
            }

    def _caps(self, conn) -> dict[str, bool]:
        self._init_runtime_state()
        with self._schema_caps_lock:
            if self._schema_caps is not None:
                return self._schema_caps
        insp = inspect(conn)
        ver_cols = {c['name'] for c in insp.get_columns(versions.name)} if insp.has_table(versions.name) else set()
        chunk_cols = {c['name'] for c in insp.get_columns(chunks.name)} if insp.has_table(chunks.name) else set()
        caps = {
            'stats': {'chunk_count', 'total_chars'} <= ver_cols,
            'tsv': self.postgres and 'terms_tsv' in chunk_cols,
            'pgvector': self.postgres and 'embedding_vec' in chunk_cols,
            'postings': insp.has_table(postings.name) and 'postings_ready' in ver_cols,
            'embedding_blob': 'embedding_blob' in chunk_cols,
        }
        with self._schema_caps_lock:
            self._schema_caps = caps
        return caps

    def close(self):
        with self._connection_lock:
            self.engine.dispose()
        with self._cache_lock:
            self._vec_cache.clear()
            self._vec_cache_floats = 0
            self._lex_cache.clear()
            self._lex_cache_chunks = 0

    def _invalidate_version_cache(self, document_id, version):
        self._init_runtime_state()
        with self._cache_lock:
            for key in [k for k in self._vec_cache if k[0] == document_id and k[1] == version]:
                _, _, num_floats = self._vec_cache.pop(key)
                self._vec_cache_floats -= num_floats
            lex = self._lex_cache.pop((document_id, version), None)
            if lex is not None:
                self._lex_cache_chunks -= lex['count']

    def _put_lexical_cache(self, key, built):
        self._init_runtime_state()
        if built['count'] > _LEX_CACHE_MAX_CHUNKS:
            return
        with self._cache_lock:
            if key in self._lex_cache:
                self._lex_cache_chunks -= self._lex_cache[key]['count']
            self._lex_cache[key] = built
            self._lex_cache.move_to_end(key)
            self._lex_cache_chunks += built['count']
            while self._lex_cache_chunks > _LEX_CACHE_MAX_CHUNKS and len(self._lex_cache) > 1:
                _, evicted = self._lex_cache.popitem(last=False)
                self._lex_cache_chunks -= evicted['count']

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
        try:
            with self._transaction() as conn:
                return qa_sync_ledger.apply_item(conn, item, 'document', self._apply_item, validate_new=validate_new)
        except qa_sync_ledger.InvalidChange as exc:
            return {'document_id': item['document_id'], 'version': item['version'],
                    'result': 'error', 'message': str(exc)}

    def sync_batch(self, items, apply_fn):
        """Apply a whole document sync batch in a single transaction so mid-batch 503s roll back atomically."""
        with self._transaction() as conn:
            return [apply_fn(conn, item) for item in items]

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
                # Restore the latest completed version when re-enabling after update(pending/failed) -> disable -> enable.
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
                return
            if item['file_url'] == latest['body']['file_url']:
                original_format = latest['body']['file_name'].rsplit('.', 1)[-1].lower()
                if item['file_name'].rsplit('.', 1)[-1].lower() != original_format:
                    raise qa_sync_ledger.InvalidChange('同一原件改名须保留原格式后缀。')
                visible_versions = {head['latest_version'], head['active_version']} - {None}
                conn.execute(update(versions).where(
                    versions.c.document_id == document_id, versions.c.version.in_(visible_versions),
                ).values(display_name=item['file_name'], category=item['category']))
                return
            self._supersede(conn, document_id, head['latest_version'])
            conn.execute(document.values(latest_version=version))
        conn.execute(insert(versions).values(
            document_id=document_id, version=version, body={k: item[k] for k in ('file_url', 'file_name')},
            display_name=item['file_name'], category=item['category'], status='pending', queued_at=self._now(conn),
        ))
        pg_notify(conn, WORKER_WAKE_CHANNEL, 'index')

    def _supersede(self, conn, document_id, version):
        key = _key(versions, document_id, version)
        res = conn.execute(update(versions).where(*key, versions.c.status.in_(('pending', 'processing')))
                           .values(status='superseded', lease=None, lease_until=None))
        if res.rowcount:
            # Remove any unpublished chunks and postings pre-written for the superseded version.
            if self._caps(conn).get('postings'):
                conn.execute(postings.delete().where(*_key(postings, document_id, version)))
            conn.execute(chunks.delete().where(*_key(chunks, document_id, version)))

    def submit(self, document_id, version, body):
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

    def _claim(self, table, ready, order, lease_seconds):
        with self._transaction() as conn:
            now = self._now(conn)
            row = conn.execute(select(table).where(
                ready(now), or_(table.c.lease_until.is_(None), table.c.lease_until <= now),
            ).order_by(order, table.c.document_id, table.c.version).limit(1)
                .with_for_update(skip_locked=True)).mappings().first()
            if row is None:
                return None
            lease = uuid4().hex
            values = {'lease': lease, 'lease_until': now + lease_seconds}
            if table is versions:
                values['status'] = 'processing'
                if row['category'] is not None:  # Legacy submissions expect only a terminal notification.
                    self._queue_notice(conn, row, 'processing', now)
            conn.execute(update(table).where(*_version_key(table, row)).values(**values))
            return dict(row, **values)

    def claim(self, lease_seconds):
        return self._claim(versions, lambda _: _formal_source() & versions.c.status.in_(('pending', 'processing')),
                           versions.c.queued_at, lease_seconds)

    def claim_notice(self, lease_seconds):
        formal_source = select(versions.c.version).where(
            versions.c.document_id == outbox.c.document_id, versions.c.version == outbox.c.version,
            _formal_source(),
        ).exists()
        return self._claim(outbox, lambda now: formal_source & (outbox.c.ready_at <= now), outbox.c.ready_at,
                           lease_seconds)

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
        ))
        pg_notify(conn, WORKER_WAKE_CHANNEL, 'callback')

    def _stage_chunks(self, claim, document_id, version, records):
        """Write chunk & posting batches without holding the qa_index_documents row lock."""
        with self._transaction() as conn:
            row, _ = self._leased_row(conn, versions, claim)
            if row is None or row['status'] != 'processing':
                return False
            caps = self._caps(conn)
            has_postings = bool(caps.get('postings'))
            has_blob = bool(caps.get('embedding_blob'))
            keep_json = (not has_blob) or (self.postgres and bool(caps.get('pgvector')))
            if has_postings:
                conn.execute(postings.delete().where(*_key(postings, document_id, version)))
            conn.execute(chunks.delete().where(*_key(chunks, document_id, version)))
            for offset in range(0, len(records), _CHUNK_INSERT_BATCH):
                batch = [
                    _prepare_chunk_row(
                        document_id, version, offset + idx, record,
                        has_blob=has_blob, keep_json=keep_json,
                    )
                    for idx, record in enumerate(records[offset:offset + _CHUNK_INSERT_BATCH])
                ]
                conn.execute(insert(chunks), batch)
            if has_postings:
                posting_rows = _build_posting_rows(document_id, version, records)
                for offset in range(0, len(posting_rows), _POSTING_INSERT_BATCH):
                    batch = posting_rows[offset:offset + _POSTING_INSERT_BATCH]
                    if batch:
                        conn.execute(insert_ignore(conn, postings, batch))
            if self.postgres and caps.get('tsv'):
                conn.execute(text(
                    "UPDATE qa_index_chunks SET terms_tsv = to_tsvector('simple', terms) "
                    'WHERE document_id = :d AND version = :v'
                ), {'d': document_id, 'v': version})
            if self.postgres and caps.get('pgvector'):
                conn.execute(text(
                    'UPDATE qa_index_chunks SET embedding_vec = (embedding::text)::vector '
                    'WHERE document_id = :d AND version = :v '
                    "AND (CASE WHEN embedding IS NOT NULL AND json_typeof(embedding::json) = 'array' "
                    '     THEN json_array_length(embedding::json) ELSE 0 END) > 0'
                ), {'d': document_id, 'v': version})
            return True

    def finish(self, claim, *, records=(), error=None, embedding_id=None, dimensions=None, actual_format=None):
        document_id, version = claim['document_id'], claim['version']
        staged = False
        if not error and records:
            if not self._stage_chunks(claim, document_id, version, records):
                return False
            staged = True
        version_body = None
        aborted_stale = False
        with self._transaction() as conn:
            head = self._document(conn, document_id)
            row, now = self._leased_row(conn, versions, claim)
            if row is None or row['status'] != 'processing':
                return False
            caps = self._caps(conn)
            has_postings = bool(caps.get('postings'))
            legacy_disabled = row['category'] is None and version <= head['disabled_through']
            if head['deleted'] or version != head['latest_version'] or legacy_disabled:
                # This content can no longer become current. End the job and remove any unused chunks & postings.
                conn.execute(update(versions).where(*_version_key(versions, row)).values(
                    status='disabled' if legacy_disabled else 'superseded', lease=None, lease_until=None))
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
                conn.execute(update(versions).where(*_version_key(versions, row)).values(
                    status=status, error=error, lease=None, lease_until=None,
                    embedding_id=embedding_id, dimensions=dimensions, actual_format=actual_format,
                ))
                if not error and caps.get('stats'):
                    conn.execute(text(
                        'UPDATE qa_index_versions SET chunk_count = :c, total_chars = :t '
                        'WHERE document_id = :d AND version = :v'
                    ), {
                        'c': len(records),
                        't': sum(len(r['quote']) for r in records),
                        'd': document_id,
                        'v': version,
                    })
                if not error and has_postings:
                    conn.execute(text(
                        'UPDATE qa_index_versions SET postings_ready = TRUE '
                        'WHERE document_id = :d AND version = :v'
                    ), {'d': document_id, 'v': version})
                self._queue_notice(conn, row, status, now, error)
                version_body = row['body']
        self._invalidate_version_cache(document_id, version)
        if aborted_stale:
            return False
        if not error and len(records) <= _LEX_CACHE_MAX_CHUNKS:
            cached_body = deepcopy(version_body)
            raw_rows = [
                {
                    'document_id': document_id,
                    'version': version,
                    'position': pos,
                    'quote': rec['quote'],
                    'locator': deepcopy(rec['locator']),
                    'body': cached_body,
                    'terms': rec['terms'],
                }
                for pos, rec in enumerate(records)
            ]
            self._put_lexical_cache((document_id, version), _build_lexical_version(raw_rows))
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
        """Extend a running version's lease. False once another worker or a newer change took the job."""
        with self._transaction() as conn:
            if self.postgres:
                timeout = f'{max(1, int(min(5.0, lease_seconds / 3) * 1000))}ms'
                conn.execute(select(func.set_config('lock_timeout', timeout, True),
                                    func.set_config('statement_timeout', timeout, True)))
            row, now = self._leased_row(conn, versions, claim)
            if row is None or row['status'] != 'processing':
                return False
            conn.execute(update(versions).where(*_version_key(versions, row)).values(lease_until=now + lease_seconds))
            return True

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
        return active_scope_query(include_workbench=self.include_workbench)

    def _scoped_filter(self, scope):
        return (
            tuple_(chunks.c.document_id, chunks.c.version).in_(scope),
            versions.c.status == 'completed',
            true() if self.include_workbench else _formal_source(),
        )

    def _scoped_chunks(self, scope):
        return select(chunks.c.document_id, chunks.c.version, chunks.c.position, chunks.c.quote,
                      chunks.c.locator, versions.c.body).join(versions).where(*self._scoped_filter(scope))

    def _eligible_versions(self, conn, scope, *, embedding_id=None, dimensions=None):
        query = select(versions.c.document_id, versions.c.version).where(
            tuple_(versions.c.document_id, versions.c.version).in_(scope),
            versions.c.status == 'completed',
            true() if self.include_workbench else _formal_source(),
        )
        if embedding_id is not None:
            query = query.where(versions.c.embedding_id == embedding_id)
        if dimensions is not None:
            query = query.where(versions.c.dimensions == dimensions)
        return [(row[0], row[1]) for row in conn.execute(query).all()]

    def _load_lexical_versions(self, conn, eligible, loaded, missing):
        if missing:
            q = (
                select(
                    chunks.c.document_id, chunks.c.version, chunks.c.position,
                    chunks.c.quote, chunks.c.locator, versions.c.body, chunks.c.terms,
                )
                .join(versions)
                .where(tuple_(chunks.c.document_id, chunks.c.version).in_(missing))
                .order_by(chunks.c.document_id, chunks.c.version, chunks.c.position)
            )
            grouped: dict[tuple[str, int], list[dict]] = {key: [] for key in missing}
            for row in conn.execute(q).mappings():
                grouped[(row['document_id'], row['version'])].append(dict(row))
            for key, raw_rows in grouped.items():
                built = _build_lexical_version(raw_rows)
                loaded[key] = built
                self._put_lexical_cache(key, built)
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

    def _rank_lexical_blocks(self, version_blocks, words, limit, *, query_text=None, clause_refs=()):
        doc_count = sum(block['count'] for block in version_blocks)
        if doc_count <= 0:
            return []
        total_chars = sum(block['total_chars'] for block in version_blocks)
        active_terms = []
        for word in words:
            df = sum(len(block['postings'].get(word, ())) for block in version_blocks)
            if df > 0:
                active_terms.append((word, df))
        if not active_terms:
            return []
        candidate_scores: dict[tuple[int, int], float] = {}
        for word, df in active_terms:
            idf = log((doc_count - df + 0.5) / (df + 0.5) + 1.0)
            for b_idx, block in enumerate(version_blocks):
                for r_idx in block['postings'].get(word, ()):
                    pair = (b_idx, r_idx)
                    candidate_scores[pair] = candidate_scores.get(pair, 0.0) + idf
        candidate_limit = max(limit * 50, 500)
        if len(candidate_scores) > candidate_limit:
            top_pairs = nsmallest(
                candidate_limit,
                candidate_scores.items(),
                key=lambda item: (
                    -item[1],
                    version_blocks[item[0][0]]['rows'][item[0][1]]['document_id'],
                    version_blocks[item[0][0]]['rows'][item[0][1]]['version'],
                    version_blocks[item[0][0]]['rows'][item[0][1]]['position'],
                ),
            )
            rows = [version_blocks[b_idx]['rows'][r_idx] for (b_idx, r_idx), _ in top_pairs]
        else:
            rows = [version_blocks[b_idx]['rows'][r_idx] for (b_idx, r_idx) in candidate_scores]
        ranked = _bm25_rank(
            rows, doc_count, total_chars, active_terms, query_text=query_text, clause_refs=clause_refs,
        )
        return [_public_row(r) for r in ranked[:limit]]

    def _lexical_via_postings(self, conn, eligible, words, limit, *, query_text=None, clause_refs=()):
        """L2 persistent B-Tree inverted-index search without full-table chunk scans."""
        caps = self._caps(conn)
        if not (caps.get('postings') and caps.get('stats')):
            return None
        query_terms = [w for w in dict.fromkeys(words) if w]
        if not query_terms:
            return []
        if any(' ' in w or len(w) > _MAX_POSTING_TERM_LEN for w in query_terms):
            return None

        ver_rows = []
        for offset in range(0, len(eligible), _PK_FETCH_BATCH):
            scope_batch = eligible[offset:offset + _PK_FETCH_BATCH]
            ver_q = (
                select(
                    versions.c.document_id,
                    versions.c.version,
                    column('chunk_count'),
                    column('total_chars'),
                    column('postings_ready'),
                )
                .select_from(versions)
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
        if doc_count <= 0:
            return []
        total_chars = sum(int(r['total_chars']) for r in ver_rows)

        by_term: dict[str, list[tuple[str, int, int, int, bool]]] = {}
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
                    postings.c.term.in_(query_terms),
                    tuple_(postings.c.document_id, postings.c.version).in_(scope_batch),
                )
            )
            for term, doc_id, ver, pos, tf, in_sec in conn.execute(posting_q).all():
                by_term.setdefault(term, []).append((doc_id, ver, pos, int(tf or 1), bool(in_sec)))

        active_terms = []
        for word in words:
            hits = by_term.get(word)
            if hits:
                active_terms.append((word, len(hits)))
        if not active_terms:
            return []

        candidate_scores: dict[tuple[str, int, int], float] = {}
        for word, df in active_terms:
            idf = log((doc_count - df + 0.5) / (df + 0.5) + 1.0)
            is_cjk = _is_cjk(word)
            weight = (0.5 if len(word) == 1 else 1.0 + 0.1 * min(len(word) - 2, 4)) if is_cjk else 1.0
            for doc_id, ver, pos, tf, in_sec in by_term[word]:
                key = (doc_id, ver, pos)
                tf_val = max(tf, 1)
                term_score = weight * idf * (tf_val * (_BM25_K1 + 1.0)) / (tf_val + _BM25_K1)
                if in_sec and (not is_cjk or len(word) >= 2):
                    term_score += 1.5 * idf
                candidate_scores[key] = candidate_scores.get(key, 0.0) + term_score

        candidate_limit = max(limit * 50, 500)
        if len(candidate_scores) > candidate_limit:
            top_items = nsmallest(
                candidate_limit,
                candidate_scores.items(),
                key=lambda item: (-item[1], item[0][0], item[0][1], item[0][2]),
            )
            top_keys = [key for key, _ in top_items]
        else:
            top_keys = list(candidate_scores.keys())

        rows = []
        for offset in range(0, len(top_keys), _PK_FETCH_BATCH):
            key_batch = top_keys[offset:offset + _PK_FETCH_BATCH]
            chunk_q = (
                select(
                    chunks.c.document_id, chunks.c.version, chunks.c.position,
                    chunks.c.quote, chunks.c.locator, versions.c.body, chunks.c.terms,
                )
                .join(versions)
                .where(tuple_(chunks.c.document_id, chunks.c.version, chunks.c.position).in_(key_batch))
            )
            rows.extend(dict(r) for r in conn.execute(chunk_q).mappings())

        ranked = _bm25_rank(
            rows, doc_count, total_chars, active_terms, query_text=query_text, clause_refs=clause_refs,
        )
        return [_public_row(r) for r in ranked[:limit]]

    def _lexical_pg_gin(self, conn, scope, words, limit, *, query_text=None, clause_refs=()):
        ts_expr = _pg_tsquery_expr(words)
        if not ts_expr:
            return None
        caps = self._caps(conn)
        doc_count = 0
        total_chars = 0
        if caps['stats']:
            stat_rows = conn.execute(text(
                'SELECT COALESCE(SUM(chunk_count), 0), COALESCE(SUM(total_chars), 0), '
                'SUM(CASE WHEN chunk_count IS NULL THEN 1 ELSE 0 END) '
                'FROM qa_index_versions '
                'WHERE (document_id, version) IN :pairs AND status = \'completed\''
            ).bindparams(bindparam('pairs', expanding=True)), {'pairs': [tuple(s) for s in scope]}).one()
            if int(stat_rows[2] or 0) == 0:
                doc_count, total_chars = int(stat_rows[0] or 0), int(stat_rows[1] or 0)
        if doc_count <= 0:
            stats = conn.execute(
                select(func.count(), func.coalesce(func.sum(func.length(chunks.c.quote)), 0))
                .select_from(chunks.join(versions)).where(*self._scoped_filter(scope))
            ).one()
            doc_count, total_chars = int(stats[0] or 0), int(stats[1] or 0)
        if doc_count <= 0:
            return []
        candidate_limit = max(limit * 50, 500)
        candidates_query = (
            self._scoped_chunks(scope)
            .add_columns(chunks.c.terms)
            .where(text("qa_index_chunks.terms_tsv @@ to_tsquery('simple', :tsq)").bindparams(tsq=ts_expr))
            .order_by(
                text("ts_rank_cd(qa_index_chunks.terms_tsv, to_tsquery('simple', :tsq)) DESC").bindparams(tsq=ts_expr),
                chunks.c.document_id, chunks.c.version, chunks.c.position,
            )
            .limit(candidate_limit)
        )
        rows = conn.execute(candidates_query).mappings().all()
        if not rows:
            return []
        active_terms = []
        for word in words:
            needle = f' {word} '
            df = sum(1 for row in rows if needle in row['terms'])
            if df > 0:
                active_terms.append((word, df))
        if not active_terms:
            return []
        ranked = _bm25_rank(rows, doc_count, total_chars, active_terms, query_text=query_text, clause_refs=clause_refs)
        return [_public_row(r) for r in ranked[:limit]]

    def lexical(self, scope, words, limit, *, query_text=None, clause_refs=()):
        if not scope or not words or limit <= 0:
            return []
        # Fast L1 (in-memory posting cache) + L2 (persistent qa_index_postings B-Tree) path.
        if not any(' ' in word for word in words):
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
                        conn, eligible, words, limit, query_text=query_text, clause_refs=clause_refs,
                    )
                    if l2_hits is not None:
                        return l2_hits
                    version_blocks = self._load_lexical_versions(conn, eligible, loaded, missing)
            if not version_blocks:
                return []
            return self._rank_lexical_blocks(
                version_blocks, words, limit, query_text=query_text, clause_refs=clause_refs,
            )

        # Fallback SQL path (handles unusual whitespace terms or PG GIN when needed).
        with self._connection_lock, self.engine.connect() as conn:
            caps = self._caps(conn)
            if self.postgres and caps.get('tsv'):
                gin_res = self._lexical_pg_gin(conn, scope, words, limit, query_text=query_text, clause_refs=clause_refs)
                if gin_res is not None:
                    return gin_res
            matches = [chunks.c.terms.contains(f' {word} ', autoescape=True) for word in words]
            stats_columns = [
                func.count().label('doc_count'),
                func.coalesce(func.sum(char_length_expr(conn.dialect.name, chunks.c.quote)), 0).label('total_chars'),
                *(func.coalesce(func.sum(case((match, 1), else_=0)), 0).label(f'df_{idx}')
                  for idx, match in enumerate(matches)),
            ]
            stats_query = select(*stats_columns).select_from(chunks.join(versions)).where(*self._scoped_filter(scope))
            stats = conn.execute(stats_query).mappings().one()
            doc_count = int(stats['doc_count'] or 0)
            if doc_count <= 0:
                return []
            total_chars = int(stats['total_chars'] or 0)
            active_terms = []
            active_clauses = []
            score_exprs = []
            for idx, (word, match) in enumerate(zip(words, matches)):
                df = int(stats[f'df_{idx}'] or 0)
                if df > 0:
                    active_terms.append((word, df))
                    active_clauses.append(match)
                    idf = log((doc_count - df + 0.5) / (df + 0.5) + 1.0)
                    score_exprs.append(case((match, idf), else_=0.0))
            if not active_terms:
                return []
            sql_score = score_exprs[0]
            for expr in score_exprs[1:]:
                sql_score = sql_score + expr
            candidate_limit = max(limit * 50, 500)
            candidates_query = (
                self._scoped_chunks(scope)
                .add_columns(chunks.c.terms)
                .where(or_(*active_clauses))
                .order_by(sql_score.desc(), chunks.c.document_id, chunks.c.version, chunks.c.position)
                .limit(candidate_limit)
            )
            rows = conn.execute(candidates_query).mappings().all()
        ranked = _bm25_rank(
            rows, doc_count, total_chars, active_terms, query_text=query_text, clause_refs=clause_refs,
        )
        return [_public_row(r) for r in ranked[:limit]]

    def has_vectors(self, scope, embedding_id):
        query = select(versions.c.version).where(
            tuple_(versions.c.document_id, versions.c.version).in_(scope),
            versions.c.status == 'completed', versions.c.embedding_id == embedding_id,
            true() if self.include_workbench else _formal_source(),
        ).limit(1)
        with self._connection_lock, self.engine.connect() as conn:
            return conn.scalar(query) is not None

    def vector_search(self, scope, embedding_id, query_vector, limit):
        """Exact cosine search using immutable per-version float32 matrix cache (numpy or stdlib array('f') fallback)."""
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
                    .join(versions)
                    .where(
                        tuple_(chunks.c.document_id, chunks.c.version).in_(missing),
                        versions.c.embedding_id == embedding_id,
                        versions.c.dimensions == dims,
                    )
                    .order_by(chunks.c.document_id, chunks.c.version, chunks.c.position)
                )
                grouped_blobs: dict[tuple[str, int], list] = {k: [] for k in missing}
                grouped_vecs: dict[tuple[str, int], list] = {k: [] for k in missing}
                grouped_rows: dict[tuple[str, int], list[dict]] = {k: [] for k in missing}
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
                with self._cache_lock:
                    for key in missing:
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
                        entry = (mat, rows_tuple, num_floats)
                        loaded[key] = entry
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
        return select(versions.c.document_id).join(documents).where(
            versions.c.status == 'completed', ~documents.c.deleted,
            _formal_source(),
            or_(versions.c.version == documents.c.active_version, versions.c.version == documents.c.latest_version),
            or_(versions.c.embedding_id.is_(None), versions.c.embedding_id != embedding_id),
        )

    def chunk_quotes(self, document_id, version):
        query = select(chunks.c.position, chunks.c.quote).where(*_key(chunks, document_id, version)).order_by(
            chunks.c.position)
        with self._connection_lock, self.engine.connect() as conn:
            return [tuple(row) for row in conn.execute(query)]

    def set_embeddings(self, document_id, version, previous, embedding_id, vectors):
        """Swap the vectors of an immutable completed version. Text, parse state and callbacks stay unchanged."""
        with self._transaction() as conn:
            row = conn.execute(select(versions.c.status, versions.c.embedding_id).where(
                *_key(versions, document_id, version)).with_for_update()).first()
            if row is None or row.status != 'completed' or row.embedding_id != previous:
                return False
            caps = self._caps(conn)
            has_blob = bool(caps.get('embedding_blob'))
            keep_json = (not has_blob) or (self.postgres and bool(caps.get('pgvector')))
            if has_blob:
                conn.execute(
                    update(chunks)
                    .where(*_key(chunks, document_id, version), chunks.c.position == bindparam('p'))
                    .values(
                        embedding=bindparam('vector', type_=chunks.c.embedding.type),
                        embedding_blob=bindparam('vector_blob', type_=LONG_BLOB),
                    ),
                    [
                        {
                            'p': position,
                            'vector': vector if keep_json else None,
                            'vector_blob': _pack_embedding(vector),
                        }
                        for position, vector in vectors
                    ],
                )
            else:
                conn.execute(
                    update(chunks)
                    .where(*_key(chunks, document_id, version), chunks.c.position == bindparam('p'))
                    .values(embedding=bindparam('vector', type_=chunks.c.embedding.type)),
                    [{'p': position, 'vector': vector} for position, vector in vectors],
                )
            if self.postgres and caps.get('pgvector'):
                conn.execute(text(
                    'UPDATE qa_index_chunks SET embedding_vec = (embedding::text)::vector '
                    'WHERE document_id = :d AND version = :v '
                    "AND (CASE WHEN embedding IS NOT NULL AND json_typeof(embedding::json) = 'array' "
                    '     THEN json_array_length(embedding::json) ELSE 0 END) > 0'
                ), {'d': document_id, 'v': version})
            conn.execute(update(versions).where(*_key(versions, document_id, version)).values(
                embedding_id=embedding_id, dimensions=len(vectors[0][1])))
        self._invalidate_version_cache(document_id, version)
        return True
