from contextlib import contextmanager, nullcontext
from math import log
import re
from threading import Lock
from time import time
from unicodedata import normalize
from uuid import uuid4

from sqlalchemy import (
    JSON, Boolean, Column, Float, ForeignKey, ForeignKeyConstraint, Index, Integer, MetaData,
    String, Table, Text, bindparam, case, create_engine, extract, false, func, insert, or_, select, true, tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import make_url
from sqlalchemy.pool import StaticPool

from preflight_ai.platform import qa_sync_ledger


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
    Column('queued_at', Float, nullable=False),
    Column('lease', String(32)),
    Column('lease_until', Float),
    Column('embedding_id', String),
    Column('dimensions', Integer),
)
Index('ix_qa_index_versions_queue', versions.c.status, versions.c.queued_at)
chunks = Table(
    'qa_index_chunks', metadata,
    Column('document_id', String(128), primary_key=True),
    Column('version', Integer, primary_key=True),
    Column('position', Integer, primary_key=True),
    Column('quote', Text, nullable=False),
    Column('locator', JSON, nullable=False),
    Column('terms', Text, nullable=False),
    Column('embedding', JSON),
    ForeignKeyConstraint(['document_id', 'version'], [versions.c.document_id, versions.c.version]),
)
outbox = Table(
    'qa_index_outbox', metadata,
    Column('document_id', String(128), primary_key=True),
    Column('version', Integer, primary_key=True),
    Column('status', String(16), primary_key=True),
    Column('payload', JSON, nullable=False),
    Column('ready_at', Float),
    Column('attempts', Integer, nullable=False),
    Column('lease', String(32)),
    Column('lease_until', Float),
    ForeignKeyConstraint(['document_id', 'version'], [versions.c.document_id, versions.c.version]),
)
Index('ix_qa_index_outbox_ready', outbox.c.ready_at)


def _formal_source():
    return ~versions.c.body['file_url'].as_string().startswith(WORKBENCH_FILE_ORIGIN + '/', autoescape=True)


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
        norm_quote = normalize('NFKC', quote).casefold()
        terms_str = row['terms']
        dl_norm = _BM25_K1 * (1.0 - _BM25_B + _BM25_B * (max(len(quote), 1) / avg_chars))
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


def _key(table, document_id, version):
    return (table.c.document_id == document_id, table.c.version == version)


def _version_key(table, row):
    return [col == row[col.name] for col in table.primary_key.columns]


class IndexStore:
    include_workbench = False

    def __init__(self, database_url, *, initialize=False):
        url = make_url(database_url)
        options = {'pool_pre_ping': True, 'hide_parameters': True, 'json_serializer': qa_sync_ledger.json_text}
        self._connection_lock = nullcontext()
        if url.get_backend_name() == 'sqlite' and url.database in (None, '', ':memory:'):
            # An in-memory database shares a single connection, including its transaction state.
            self._connection_lock = Lock()
            options.update(poolclass=StaticPool, connect_args={'check_same_thread': False})
        self.engine = create_engine(url, **options)
        self.postgres = self.engine.dialect.name == 'postgresql'
        if initialize:
            self.initialize()

    def initialize(self):
        with self._connection_lock:
            metadata.create_all(self.engine)

    def close(self):
        with self._connection_lock:
            self.engine.dispose()

    def _now(self, conn):
        if self.postgres:
            return float(conn.scalar(select(extract('epoch', func.clock_timestamp()))))
        return time()

    @contextmanager
    def _transaction(self):
        with self._connection_lock, self.engine.begin() as conn:
            if not self.postgres:
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            yield conn

    def _document(self, conn, document_id, *, create=False):
        if create:
            statement = (postgres_insert if self.postgres else sqlite_insert)(documents)
            conn.execute(statement.values(document_id=document_id, latest_version=0, disabled_through=0)
                         .on_conflict_do_nothing(index_elements=[documents.c.document_id]))
        return conn.execute(select(documents).where(documents.c.document_id == document_id)
                            .with_for_update()).mappings().one()

    def sync_item(self, item, *, validate_new=None):
        try:
            with self._transaction() as conn:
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
                # A redundant enable during replacement keeps the already-visible fallback.
                active = head['latest_version'] if latest['status'] == 'completed' else head['active_version']
                conn.execute(document.values(enabled=True, active_version=active))
                return
            if operation in ('disable', 'delete'):
                conn.execute(document.values(enabled=False, deleted=operation == 'delete', active_version=None))
                if operation == 'delete':
                    self._supersede(conn, key)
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
            self._supersede(conn, key)
            conn.execute(document.values(latest_version=version))
        conn.execute(insert(versions).values(
            document_id=document_id, version=version, body={k: item[k] for k in ('file_url', 'file_name')},
            display_name=item['file_name'], category=item['category'], status='pending', queued_at=self._now(conn),
        ))

    @staticmethod
    def _supersede(conn, key):
        conn.execute(update(versions).where(*key, versions.c.status.in_(('pending', 'processing')))
                     .values(status='superseded', lease=None, lease_until=None))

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
        statement = (postgres_insert if self.postgres else sqlite_insert)(outbox)
        conn.execute(statement.values(document_id=doc, version=version, status=status, payload=payload,
                                      ready_at=now, attempts=0).on_conflict_do_nothing())

    def finish(self, claim, *, records=(), error=None, embedding_id=None, dimensions=None, actual_format=None):
        document_id, version = claim['document_id'], claim['version']
        with self._transaction() as conn:
            head = self._document(conn, document_id)
            row, now = self._leased_row(conn, versions, claim)
            if row is None or row['status'] != 'processing':
                return False
            legacy_disabled = row['category'] is None and version <= head['disabled_through']
            if head['deleted'] or version != head['latest_version'] or legacy_disabled:
                # This content can no longer become current. End the job so that it is not claimed again.
                conn.execute(update(versions).where(*_version_key(versions, row)).values(
                    status='disabled' if legacy_disabled else 'superseded', lease=None, lease_until=None))
                return False
            status = 'failed' if error else 'completed'
            if not error:
                conn.execute(insert(chunks), [dict(record, document_id=document_id, version=version,
                                                  position=position) for position, record in enumerate(records)])
                if head['enabled']:
                    conn.execute(update(documents).where(documents.c.document_id == document_id)
                                 .values(active_version=version))
            conn.execute(update(versions).where(*_version_key(versions, row)).values(
                status=status, error=error, lease=None, lease_until=None,
                embedding_id=embedding_id, dimensions=dimensions, actual_format=actual_format,
            ))
            self._queue_notice(conn, row, status, now, error)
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
                timeout = f'{max(1, int(min(1.0, lease_seconds / 3) * 1000))}ms'
                conn.execute(select(func.set_config('lock_timeout', timeout, True),
                                    func.set_config('statement_timeout', timeout, True)))
            row, now = self._leased_row(conn, versions, claim)
            if row is None or row['status'] != 'processing':
                return False
            conn.execute(update(versions).where(*_version_key(versions, row)).values(lease_until=now + lease_seconds))
            return True

    def finish_notice(self, claim, *, delivered):
        with self._transaction() as conn:
            row, now = self._leased_row(conn, outbox, claim)
            if row is None:
                return
            delay = min(60, 2 ** min(row['attempts'], 6))
            conn.execute(update(outbox).where(*_version_key(outbox, row)).values(
                ready_at=None if delivered else now + delay, attempts=row['attempts'] + 1,
                lease=None, lease_until=None,
            ))
            return row['attempts'] + 1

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

    def lexical(self, scope, words, limit, *, query_text=None, clause_refs=()):
        if not scope or not words or limit <= 0:
            return []
        matches = [chunks.c.terms.contains(f' {word} ', autoescape=True) for word in words]
        stats_columns = [
            func.count().label('doc_count'),
            func.coalesce(func.sum(func.length(chunks.c.quote)), 0).label('total_chars'),
            *(func.coalesce(func.sum(case((match, 1), else_=0)), 0).label(f'df_{idx}')
              for idx, match in enumerate(matches)),
        ]
        stats_query = select(*stats_columns).select_from(chunks.join(versions)).where(*self._scoped_filter(scope))
        with self._connection_lock, self.engine.connect() as conn:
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
        return ranked[:limit]

    def has_vectors(self, scope, embedding_id):
        query = select(versions.c.version).where(
            tuple_(versions.c.document_id, versions.c.version).in_(scope),
            versions.c.status == 'completed', versions.c.embedding_id == embedding_id,
            true() if self.include_workbench else _formal_source(),
        ).limit(1)
        with self._connection_lock, self.engine.connect() as conn:
            return conn.scalar(query) is not None

    @contextmanager
    def vectors(self, scope, embedding_id, dimensions):
        query = self._scoped_chunks(scope).add_columns(chunks.c.embedding).where(
            versions.c.embedding_id == embedding_id, versions.c.dimensions == dimensions,
        )
        with self._connection_lock, self.engine.connect() as conn:
            yield conn.execution_options(yield_per=64).execute(query).mappings()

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
            conn.execute(update(chunks).where(*_key(chunks, document_id, version), chunks.c.position == bindparam('p'))
                         .values(embedding=bindparam('vector', type_=JSON)),
                         [{'p': position, 'vector': vector} for position, vector in vectors])
            conn.execute(update(versions).where(*_key(versions, document_id, version)).values(
                embedding_id=embedding_id, dimensions=len(vectors[0][1])))
            return True
