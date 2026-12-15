"""Automated v2.1.0 database specification compliance gate for all 21 `icc_ai_*` tables."""

from __future__ import annotations

import ast
from pathlib import Path
import re

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    Integer,
    String,
    TIMESTAMP,
    UniqueConstraint,
    create_engine,
    inspect,
)
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateIndex, CreateTable

from preflight_ai.platform import (
    qa_index_store,
    qa_sync_ledger,
    qa_turn_store,
    risk_store,
    sop_v07_store,
)
from preflight_ai.platform.db_compat import AUDIT_COLUMN_NAMES

EXPECTED_21_TABLES: frozenset[str] = frozenset(
    {
        # SOP (7)
        'icc_ai_sop_meeting',
        'icc_ai_sop_segment',
        'icc_ai_sop_batch',
        'icc_ai_sop_task',
        'icc_ai_sop_artifact',
        'icc_ai_sop_attempt',
        'icc_ai_sop_outbox',
        # QA (13)
        'icc_ai_qa_document',
        'icc_ai_qa_version',
        'icc_ai_qa_chunk',
        'icc_ai_qa_posting',
        'icc_ai_qa_outbox',
        'icc_ai_qa_faq_snapshot',
        'icc_ai_qa_faq_head',
        'icc_ai_qa_faq_current',
        'icc_ai_qa_session',
        'icc_ai_qa_index_snapshot',
        'icc_ai_qa_turn',
        'icc_ai_qa_sync_head',
        'icc_ai_qa_sync_receipt',
        # Risk (1)
        'icc_ai_risk_run',
    }
)

FORBIDDEN_PREFIXES: tuple[str, ...] = ('cabin', 'core', 'common', 'mobile', 'crew', 'qrtz', 'ads')
_LOWER_SNAKE_RE = re.compile(r'^[a-z][a-z0-9_]*$')
_CJK_RE = re.compile(r'[\u4e00-\u9fff]')
_INNODB_UTF8MB4_MAX_INDEX_BYTES = 3072


def _column_utf8mb4_index_bytes(col) -> int:
    """Compute conservative MySQL/OceanBase InnoDB utf8mb4 index key byte length for a column."""
    col_type = col.type
    null_byte = 1 if col.nullable else 0
    if isinstance(col_type, String):
        assert col_type.length is not None and col_type.length > 0, (
            f'indexed VARCHAR column {col.table.name}.{col.name} must define explicit length'
        )
        data_bytes = 4 * int(col_type.length)
        len_prefix = 1 if data_bytes <= 255 else 2
        return data_bytes + len_prefix + null_byte
    if isinstance(col_type, Boolean):
        return 1 + null_byte
    if isinstance(col_type, BigInteger):
        return 8 + null_byte
    if isinstance(col_type, Integer):
        return 4 + null_byte
    if isinstance(col_type, Float):
        return 8 + null_byte
    if isinstance(col_type, DateTime):
        return 8 + null_byte
    raise AssertionError(f'unsupported indexed column type on {col.table.name}.{col.name}: {col_type!r}')


def _parse_index_col_names(columns_sql: str) -> list[str]:
    names: list[str] = []
    for part in columns_sql.split(','):
        token = part.strip().split()[0].strip('`"')
        if '(' in token:
            token = token.split('(', 1)[0]
        assert token, f'empty column token in index columns_sql: {columns_sql!r}'
        names.append(token)
    return names


def _collect_all_tables() -> dict[str, object]:
    tables: dict[str, object] = {}
    for mod in (sop_v07_store, qa_index_store, qa_turn_store, qa_sync_ledger, risk_store):
        for name, tbl in mod.metadata.tables.items():
            if name not in tables:
                tables[name] = tbl
    return tables


def test_exactly_21_icc_ai_tables_with_naming_and_chinese_comments():
    tables = _collect_all_tables()
    assert len(tables) == 21
    assert set(tables.keys()) == EXPECTED_21_TABLES

    for name, tbl in sorted(tables.items()):
        assert name.startswith('icc_ai_'), f'table {name} missing icc_ai_ prefix'
        assert _LOWER_SNAKE_RE.fullmatch(name), f'table {name} must be lowercase snake_case'
        for forbidden in FORBIDDEN_PREFIXES:
            assert not name.startswith(forbidden), f'table {name} uses forbidden prefix {forbidden}'
        assert isinstance(tbl.comment, str) and tbl.comment.strip(), f'table {name} missing comment'
        assert _CJK_RE.search(tbl.comment), f'table {name} comment must contain Chinese: {tbl.comment!r}'


def test_every_table_has_single_bigint_surrogate_pk_and_zero_bare_id_columns():
    tables = _collect_all_tables()
    for name, tbl in sorted(tables.items()):
        pk_cols = list(tbl.primary_key.columns)
        assert len(pk_cols) == 1, f'table {name} must have a single-column PK, got {[c.name for c in pk_cols]}'
        pk_col = pk_cols[0]
        assert pk_col.name.endswith('_id'), f'table {name} PK {pk_col.name!r} must end with _id'
        assert pk_col.name != 'id', f'table {name} PK must not be bare id'
        assert isinstance(pk_col.type, BigInteger), f'table {name} PK {pk_col.name} must be BigInteger'
        assert pk_col.autoincrement is True, f'table {name} PK {pk_col.name} must enable autoincrement'
        assert pk_col.nullable is False, f'table {name} PK {pk_col.name} must be NOT NULL'

        for col in tbl.columns:
            assert col.name != 'id', f'table {name} still contains bare column named id'
            if isinstance(col.type, String):
                assert col.name != 'id', f'table {name} contains VARCHAR column named id'


def test_all_columns_naming_chinese_comments_audit_fields_and_no_timestamp():
    tables = _collect_all_tables()
    audit_set = set(AUDIT_COLUMN_NAMES)
    for name, tbl in sorted(tables.items()):
        col_names = {c.name for c in tbl.columns}
        missing_audit = audit_set - col_names
        assert not missing_audit, f'table {name} missing audit columns: {sorted(missing_audit)}'

        # Assert exact types and NOT NULL on all 7 audit columns across all 21 tables.
        for staff_col in ('creator_staff_num', 'creator_staff_name', 'update_staff_num', 'update_staff_name'):
            col = tbl.c[staff_col]
            assert isinstance(col.type, String) and col.type.length == 50, (
                f'{name}.{staff_col} must be String(50), got {col.type!r}'
            )
            assert col.nullable is False, f'{name}.{staff_col} must be NOT NULL'
        for time_col in ('create_time', 'update_time'):
            col = tbl.c[time_col]
            assert isinstance(col.type, DateTime), f'{name}.{time_col} must be DateTime, got {col.type!r}'
            assert col.nullable is False, f'{name}.{time_col} must be NOT NULL'
        del_col = tbl.c['deleted']
        assert isinstance(del_col.type, Boolean), f'{name}.deleted must be Boolean, got {del_col.type!r}'
        assert del_col.nullable is False, f'{name}.deleted must be NOT NULL'

        for col in tbl.columns:
            assert _LOWER_SNAKE_RE.fullmatch(col.name), f'{name}.{col.name} must be lowercase snake_case'
            assert isinstance(col.comment, str) and col.comment.strip(), f'{name}.{col.name} missing comment'
            assert _CJK_RE.search(col.comment), f'{name}.{col.name} comment must contain Chinese: {col.comment!r}'
            assert not isinstance(col.type, TIMESTAMP), f'{name}.{col.name} must not use TIMESTAMP'
            assert 'TIMESTAMP' not in type(col.type).__name__.upper(), f'{name}.{col.name} uses TIMESTAMP type'


def test_all_indexes_unique_constraints_named_and_zero_foreign_keys():
    tables = _collect_all_tables()
    seen_index_names: set[str] = set()
    seen_uk_names: set[str] = set()

    for name, tbl in sorted(tables.items()):
        assert len(tbl.foreign_keys) == 0, f'table {name} has physical ForeignKey(s): {tbl.foreign_keys}'
        for cons in tbl.constraints:
            assert cons.__class__.__name__ != 'ForeignKeyConstraint', (
                f'table {name} has physical ForeignKeyConstraint: {cons}'
            )
            if isinstance(cons, UniqueConstraint):
                assert cons.name, f'table {name} has unnamed UniqueConstraint on {[c.name for c in cons.columns]}'
                assert cons.name.startswith('UK_AI_'), f'table {name} UK {cons.name!r} must start with UK_AI_'
                assert len(cons.name) <= 64, f'table {name} UK {cons.name!r} exceeds 64 chars'
                assert cons.name not in seen_uk_names, f'duplicate UK name {cons.name!r}'
                seen_uk_names.add(cons.name)
                key_bytes = sum(_column_utf8mb4_index_bytes(c) for c in cons.columns)
                assert key_bytes <= _INNODB_UTF8MB4_MAX_INDEX_BYTES, (
                    f'{name}.{cons.name} utf8mb4 key length {key_bytes}B exceeds {_INNODB_UTF8MB4_MAX_INDEX_BYTES}B'
                )

        for idx in tbl.indexes:
            assert idx.name, f'table {name} has unnamed Index'
            assert idx.name.startswith('IDX_AI_'), f'table {name} index {idx.name!r} must start with IDX_AI_'
            assert len(idx.name) <= 64, f'table {name} index {idx.name!r} exceeds 64 chars'
            assert idx.name not in seen_index_names, f'duplicate index name {idx.name!r}'
            seen_index_names.add(idx.name)
            key_bytes = sum(_column_utf8mb4_index_bytes(c) for c in idx.columns)
            assert key_bytes <= _INNODB_UTF8MB4_MAX_INDEX_BYTES, (
                f'{name}.{idx.name} utf8mb4 key length {key_bytes}B exceeds {_INNODB_UTF8MB4_MAX_INDEX_BYTES}B'
            )

        # Every table must have at least one business UniqueConstraint (since surrogate PK replaced business PK).
        uks = [c for c in tbl.constraints if isinstance(c, UniqueConstraint)]
        assert len(uks) >= 1, f'table {name} must define at least one UK_AI_* business unique constraint'


def test_compiled_mysql_oceanbase_ddl_compliance_for_all_21_tables():
    mysql_dialect = mysql.dialect()
    tables = _collect_all_tables()

    for name, tbl in sorted(tables.items()):
        ddl = str(CreateTable(tbl).compile(dialect=mysql_dialect))
        assert 'BIGINT NOT NULL AUTO_INCREMENT' in ddl, f'{name} MySQL DDL missing BIGINT NOT NULL AUTO_INCREMENT:\n{ddl}'
        assert 'DEFAULT CHARSET=utf8mb4' in ddl, f'{name} MySQL DDL missing DEFAULT CHARSET=utf8mb4:\n{ddl}'
        assert 'COMMENT=' in ddl, f'{name} MySQL DDL missing table COMMENT=:\n{ddl}'
        assert 'FOREIGN KEY' not in ddl.upper(), f'{name} MySQL DDL must not contain FOREIGN KEY:\n{ddl}'
        ddl_no_cur_ts = re.sub(r'\bCURRENT_TIMESTAMP\b', '', ddl, flags=re.IGNORECASE)
        assert not re.search(r'\bTIMESTAMP\b', ddl_no_cur_ts, re.IGNORECASE), (
            f'{name} MySQL DDL must not use TIMESTAMP column type:\n{ddl}'
        )
        assert not re.search(r'\bVARCHAR\b(?!\s*\()', ddl, re.IGNORECASE), (
            f'{name} MySQL DDL has bare VARCHAR without length:\n{ddl}'
        )

        for idx in tbl.indexes:
            idx_ddl = str(CreateIndex(idx).compile(dialect=mysql_dialect))
            assert idx.name in idx_ddl
            assert 'IF NOT EXISTS' not in idx_ddl.upper()
            assert ' WHERE ' not in idx_ddl.upper()


def test_runtime_ensure_index_names_start_with_idx_ai_across_all_stores(tmp_path):
    # 1. Static AST audit of every `ensure_index(...)` call in platform store modules.
    store_modules = [
        (Path('src/preflight_ai/platform/sop_v07_store.py'), sop_v07_store),
        (Path('src/preflight_ai/platform/qa_index_store.py'), qa_index_store),
        (Path('src/preflight_ai/platform/qa_turn_store.py'), qa_turn_store),
        (Path('src/preflight_ai/platform/qa_sync_ledger.py'), qa_sync_ledger),
        (Path('src/preflight_ai/platform/risk_store.py'), risk_store),
    ]
    all_tables = _collect_all_tables()
    checked_calls = 0
    for path, mod in store_modules:
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func_name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, 'attr', '')
                if func_name == 'ensure_index':
                    assert len(node.args) >= 4, f'{path}:{node.lineno} ensure_index missing table/index/columns args'
                    tbl_arg = node.args[1]
                    if isinstance(tbl_arg, ast.Attribute) and tbl_arg.attr == 'name' and isinstance(tbl_arg.value, ast.Name):
                        tbl_obj = getattr(mod, tbl_arg.value.id)
                    elif isinstance(tbl_arg, ast.Constant) and isinstance(tbl_arg.value, str):
                        tbl_obj = all_tables[tbl_arg.value]
                    else:
                        raise AssertionError(f'{path}:{node.lineno} unrecognized ensure_index table arg: {ast.dump(tbl_arg)}')

                    idx_arg = node.args[2]
                    assert isinstance(idx_arg, ast.Constant) and isinstance(idx_arg.value, str), (
                        f'{path}:{node.lineno} ensure_index index_name must be a constant string'
                    )
                    idx_name = idx_arg.value
                    assert idx_name.startswith('IDX_AI_'), (
                        f'{path}:{node.lineno} runtime index {idx_name!r} must start with IDX_AI_'
                    )
                    assert len(idx_name) <= 64

                    cols_arg = node.args[3]
                    assert isinstance(cols_arg, ast.Constant) and isinstance(cols_arg.value, str)
                    col_specs_to_check = [cols_arg.value]
                    for kw in node.keywords:
                        if kw.arg == 'mysql_columns_sql':
                            assert isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str)
                            col_specs_to_check.append(kw.value.value)
                    for cols_sql in col_specs_to_check:
                        col_names = _parse_index_col_names(cols_sql)
                        key_bytes = sum(_column_utf8mb4_index_bytes(tbl_obj.c[cname]) for cname in col_names)
                        assert key_bytes <= _INNODB_UTF8MB4_MAX_INDEX_BYTES, (
                            f'{path}:{node.lineno} runtime index {tbl_obj.name}.{idx_name} ({cols_sql}) '
                            f'utf8mb4 key length {key_bytes}B exceeds {_INNODB_UTF8MB4_MAX_INDEX_BYTES}B'
                        )
                    checked_calls += 1
    assert checked_calls >= 7

    # 2. Live initialization check: initialize all 4 stores on a fresh SQLite DB and verify all 21 tables & indexes.
    db_file = tmp_path / 'spec_gate.sqlite'
    dsn = f'sqlite:///{db_file.as_posix()}'
    sop = sop_v07_store.Store(dsn)
    turn = qa_turn_store.TurnStore(dsn)
    idx_store = qa_index_store.IndexStore(dsn)
    engine = create_engine(dsn)
    risk = risk_store.RiskRunStore(engine, dedicated_pool=False)
    try:
        sop.setup()
        turn.initialize()
        turn.ensure_schema()
        idx_store.initialize()
        risk.setup()

        with engine.connect() as conn:
            insp = inspect(conn)
            created_tables = set(insp.get_table_names())
            assert created_tables == EXPECTED_21_TABLES
            for tbl_name in sorted(created_tables):
                assert insp.get_foreign_keys(tbl_name) == []
                for idx in insp.get_indexes(tbl_name):
                    idx_name = idx.get('name') or ''
                    assert idx_name.startswith(('IDX_AI_', 'UK_AI_')), (
                        f'runtime index {idx_name!r} on {tbl_name} violates IDX_AI_/UK_AI_ naming'
                    )
    finally:
        risk.close()
        idx_store.close()
        turn.close()
        sop.close()
        engine.dispose()


def test_all_nullable_json_columns_use_none_as_null_and_store_sql_null(tmp_path):
    """R3: Every nullable JSON column across all 21 tables must store SQL NULL rather than JSON 'null'."""
    from sqlalchemy import JSON as SA_JSON, text

    tables = _collect_all_tables()
    nullable_json_cols: list[str] = []
    for name, tbl in sorted(tables.items()):
        for col in tbl.columns:
            if isinstance(col.type, SA_JSON) and col.nullable:
                nullable_json_cols.append(f'{name}.{col.name}')
                assert getattr(col.type, 'none_as_null', False) is True, (
                    f'{name}.{col.name} must use JSON(none_as_null=True)'
                )
    assert len(nullable_json_cols) >= 7

    db_file = tmp_path / 'json_null.sqlite'
    engine = create_engine(f'sqlite:///{db_file.as_posix()}')
    r_store = risk_store.RiskRunStore(engine, dedicated_pool=False)
    try:
        r_store.setup()
        run_id = r_store.record_run(
            request_id='req-null-test',
            rule_id='r-1',
            rule_name='测试规则',
            flight_no='CZ3101',
            flight_date='2026-12-15',
            status='failed',
            http_status=502,
            error_code='MODEL_UNAVAILABLE',
            retryable=True,
            request_payload=None,
            response_payload=None,
        )
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    'SELECT request_payload IS NULL, response_payload IS NULL '
                    'FROM icc_ai_risk_run WHERE run_id = :rid'
                ),
                {'rid': run_id},
            ).one()
            assert tuple(row) == (1, 1)
    finally:
        r_store.close()
        engine.dispose()


def test_qa_turn_faq_etag_index_and_empty_head_submit_and_collect_race(tmp_path):
    """R1, R2, R5: IDX_AI_QA_TURN_FAQ_ETAG index, empty faq_head guard, and concurrent-pin GC safety."""
    from sqlalchemy import delete as sa_delete, insert as sa_insert, text

    # R2: index defined on Table metadata and recreated by ensure_schema() on an existing DB.
    turn_idx_names = {idx.name for idx in qa_turn_store.turns.indexes}
    assert 'IDX_AI_QA_TURN_FAQ_ETAG' in turn_idx_names

    db_file = tmp_path / 'qa_turn_r125.sqlite'
    dsn = f'sqlite:///{db_file.as_posix()}'
    turn = qa_turn_store.TurnStore(dsn)
    idx_store = qa_index_store.IndexStore(dsn)
    try:
        turn.initialize()
        idx_store.initialize()
        with turn.engine.begin() as conn:
            conn.execute(text('DROP INDEX IDX_AI_QA_TURN_FAQ_ETAG'))
        with turn.engine.connect() as conn:
            assert 'IDX_AI_QA_TURN_FAQ_ETAG' not in {i['name'] for i in inspect(conn).get_indexes('icc_ai_qa_turn')}
        turn.ensure_schema()
        with turn.engine.connect() as conn:
            assert 'IDX_AI_QA_TURN_FAQ_ETAG' in {i['name'] for i in inspect(conn).get_indexes('icc_ai_qa_turn')}

        # R1: Simulate a concurrent submit() committing a turn referencing 'push:old-pinned'
        # right before _collect_snapshots() finishes locking candidate rows.
        with turn.engine.begin() as conn:
            conn.execute(
                sa_insert(qa_turn_store.faq_snapshots),
                [
                    {'etag': 'push:cur', 'items': []},
                    {'etag': 'push:old-pinned', 'items': []},
                    {'etag': 'push:old-evict', 'items': []},
                ],
            )
            conn.execute(
                sa_insert(qa_turn_store.sessions).values(session_code='sess-race', position=1)
            )
            conn.execute(
                sa_insert(qa_turn_store.turns).values(
                    session_id='sess-race',
                    request_id='req-done',
                    question='已结束问答',
                    position=1,
                    status='faq_answered',
                    created_at=100.0,
                    deadline=200.0,
                    faq_etag='push:old-evict',
                    events=[],
                )
            )

        with turn.engine.begin() as conn:
            orig_execute = conn.execute
            injected = False

            def _intercept_execute(stmt, *args, **kwargs):
                nonlocal injected
                res = orig_execute(stmt, *args, **kwargs)
                sql_str = str(stmt)
                if (
                    not injected
                    and 'FROM icc_ai_qa_faq_snapshot' in sql_str
                    and 'ORDER BY icc_ai_qa_faq_snapshot.etag' in sql_str
                ):
                    injected = True
                    # Simulate concurrent submit() committing a turn pinning 'push:old-pinned'.
                    orig_execute(
                        sa_insert(qa_turn_store.turns).values(
                            session_id='sess-race',
                            request_id='req-concurrent',
                            question='并发提问',
                            position=2,
                            status=None,
                            created_at=150.0,
                            deadline=250.0,
                            faq_etag='push:old-pinned',
                            events=[],
                        )
                    )
                return res

            conn.execute = _intercept_execute  # type: ignore[method-assign]
            qa_turn_store._collect_snapshots(conn, 'push:cur', max_keep=1)
            conn.execute = orig_execute  # type: ignore[method-assign]
            assert injected is True

            remaining_etags = {
                row[0] for row in conn.execute(text('SELECT etag FROM icc_ai_qa_faq_snapshot')).all()
            }
            assert 'push:cur' in remaining_etags
            assert 'push:old-pinned' in remaining_etags
            assert 'push:old-evict' not in remaining_etags
            cleared_done = conn.execute(
                text("SELECT faq_etag FROM icc_ai_qa_turn WHERE request_id = 'req-done'")
            ).scalar()
            assert cleared_done is None

        # R5: submit(..., scope_query=...) must not raise IndexError when icc_ai_qa_faq_head is empty.
        with turn.engine.begin() as conn:
            conn.execute(sa_delete(qa_turn_store.faq_head))
        err = turn.submit(
            'sess-empty-head',
            'req-1',
            '测试提问',
            None,
            30.0,
            lambda rid: ('done', {'request_id': rid, 'status': 'failed'}),
            scope_query=idx_store.snapshot_query,
        )
        assert err is None
        with turn.engine.connect() as conn:
            stored_etag = conn.execute(
                text("SELECT faq_etag FROM icc_ai_qa_turn WHERE session_id = 'sess-empty-head'")
            ).scalar()
            assert stored_etag is None
    finally:
        idx_store.close()
        turn.close()


def test_r4_r7_r8_prune_replay_and_db_reader_guards(tmp_path):
    """R4, R7, R8: prune parent FOR UPDATE lock, replay icc_ai_ prefix guard, db_reader versions check."""
    from tools.test_console.db_reader import DatabaseReader

    # R4: static + structural verification that prune_test_history locks parent tables FOR UPDATE.
    prune_src = Path('tools/prune_test_history.py').read_text(encoding='utf-8')
    assert 'select(sop_meetings.c.meeting_code)' in prune_src
    assert 'select(qa_sessions.c.session_code)' in prune_src
    assert prune_src.count('.with_for_update()') >= 2

    # R7: real_meeting_replay checks icc_ai_ table prefix.
    replay_src = Path('evals/integration/real_meeting_replay.py').read_text(encoding='utf-8')
    assert "('icc_ai_', 'sop_', 'checkpoints', 'checkpoint_')" in replay_src

    # R8: DatabaseReader.list_chunks(version='v1') returns None on partial DB lacking icc_ai_qa_version.
    db_file = tmp_path / 'partial_chunks.sqlite'
    dsn = f'sqlite:///{db_file.as_posix()}'
    engine = create_engine(dsn)
    try:
        with engine.begin() as conn:
            qa_index_store.documents.create(conn)
            qa_index_store.chunks.create(conn)
        reader = DatabaseReader(dsn)
        try:
            assert reader.list_chunks('doc-missing-ver', version='v1') is None
        finally:
            reader.close()
    finally:
        engine.dispose()
