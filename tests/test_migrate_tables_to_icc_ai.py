"""End-to-end tests for tools/migrate_tables_to_icc_ai.py across all 21 tables."""

from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Float,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    insert,
    inspect,
    select,
    text,
)

from preflight_ai.platform import (
    qa_index_store,
    qa_migration,
    qa_sync_ledger,
    qa_turn_store,
    risk_store,
    sop_v07_store,
)
from preflight_ai.platform.db_compat import AUDIT_COLUMN_NAMES
from tools import migrate_tables_to_icc_ai
from tools.test_console.db_reader import DatabaseReader


def _create_legacy_21_tables(
    engine,
    *,
    include_optional_version_cols: bool = True,
    include_backend_table: bool = True,
) -> dict[str, Table]:
    """Create legacy v2.0.2 21-table schema (plus optional mock Java backend `icc_aircraft`)."""
    meta = MetaData()
    tables: dict[str, Table] = {}

    # SOP (7)
    tables['sop_v07_meetings'] = Table(
        'sop_v07_meetings',
        meta,
        Column('id', String(256), primary_key=True),
        Column('snapshot_id', String(64), nullable=False),
        Column('rules', JSON, nullable=False),
        Column('state', JSON, nullable=False),
    )
    tables['sop_v07_segments'] = Table(
        'sop_v07_segments',
        meta,
        Column('meeting_id', String(256), primary_key=True),
        Column('phase', String(16), primary_key=True),
        Column('seq', Integer, primary_key=True),
        Column('segment_id', String(256), nullable=False),
        Column('received_at', Float, nullable=False),
        Column('body', JSON, nullable=False),
    )
    tables['sop_v07_batches'] = Table(
        'sop_v07_batches',
        meta,
        Column('meeting_id', String(256), primary_key=True),
        Column('phase', String(16), primary_key=True),
        Column('batch_id', String(256), primary_key=True),
        Column('digest', String(64), nullable=False),
        Column('receipt', JSON, nullable=False),
    )
    tables['sop_v07_tasks'] = Table(
        'sop_v07_tasks',
        meta,
        Column('id', String(64), primary_key=True),
        Column('meeting_id', String(256), nullable=False),
        Column('position', Integer, nullable=False),
        Column('kind', String(32), nullable=False),
        Column('phase', String(16), nullable=False),
        Column('phase_final', Integer, nullable=False, default=0),
        Column('target', Integer, nullable=False),
        Column('status', String(16), nullable=False),
        Column('ready_at', Float, nullable=False),
        Column('created_at', Float, nullable=False),
        Column('lease', String(64), nullable=True),
        Column('lease_until', Float, nullable=True),
        Column('started_at', Float, nullable=True),
        Column('ended_at', Float, nullable=True),
        Column('recoveries', Integer, nullable=False, default=0),
        Column('plan', JSON, nullable=True),
        Column('result', JSON, nullable=True),
        Column('error_code', String(64), nullable=True),
        Column('retryable', Integer, nullable=True),
        Column('calls', Integer, nullable=False, default=0),
        Column('tokens', Integer, nullable=False, default=0),
    )
    tables['sop_v07_artifacts'] = Table(
        'sop_v07_artifacts',
        meta,
        Column('task_id', String(64), primary_key=True),
        Column('work_key', String(64), primary_key=True),
        Column('body', JSON, nullable=False),
    )
    tables['sop_v07_attempts'] = Table(
        'sop_v07_attempts',
        meta,
        Column('lease', String(64), primary_key=True),
        Column('task_id', String(64), nullable=False),
        Column('started_at', Float, nullable=False),
        Column('ended_at', Float, nullable=True),
        Column('outcome', String(64), nullable=True),
    )
    tables['sop_v08_outbox'] = Table(
        'sop_v08_outbox',
        meta,
        Column('id', String(64), primary_key=True),
        Column('meeting_id', String(256), nullable=False),
        Column('task_id', String(64), nullable=False),
        Column('event_seq', Integer, nullable=False),
        Column('body', JSON, nullable=False),
        Column('status', String(16), nullable=False),
        Column('ready_at', Float, nullable=False),
        Column('lease', String(64), nullable=True),
        Column('attempt_count', Integer, nullable=False, default=0),
        Column('last_error', String(64), nullable=True),
    )

    # QA (13)
    tables['qa_index_documents'] = Table(
        'qa_index_documents',
        meta,
        Column('document_id', String(128), primary_key=True),
        Column('latest_version', Integer, nullable=False),
        Column('disabled_through', Integer, nullable=False, default=0),
        Column('active_version', Integer, nullable=True),
        Column('enabled', Boolean, nullable=False, default=True),
        Column('deleted', Boolean, nullable=False, default=False),
    )
    ver_cols: list[Column[Any]] = [
        Column('document_id', String(128), primary_key=True),
        Column('version', Integer, primary_key=True),
        Column('body', JSON, nullable=False),
        Column('display_name', Text, nullable=True),
        Column('category', Text, nullable=True),
        Column('actual_format', String(8), nullable=True),
        Column('status', String(16), nullable=False),
        Column('error', JSON, nullable=True),
        Column('queued_at', Float, nullable=False),
        Column('lease', String(32), nullable=True),
        Column('lease_until', Float, nullable=True),
        Column('embedding_id', String(512), nullable=True),
        Column('dimensions', Integer, nullable=True),
    ]
    if include_optional_version_cols:
        ver_cols.extend(
            [
                Column('chunk_count', Integer, nullable=True),
                Column('total_chars', Integer, nullable=True),
                Column('postings_ready', Boolean, nullable=True),
                Column('updated_at', Float, nullable=True),
            ]
        )
    tables['qa_index_versions'] = Table('qa_index_versions', meta, *ver_cols)
    tables['qa_index_chunks'] = Table(
        'qa_index_chunks',
        meta,
        Column('document_id', String(128), primary_key=True),
        Column('version', Integer, primary_key=True),
        Column('position', Integer, primary_key=True),
        Column('quote', Text, nullable=False),
        Column('locator', JSON, nullable=False),
        Column('terms', Text, nullable=False),
        Column('embedding', JSON(none_as_null=True), nullable=True),
        Column('embedding_blob', LargeBinary, nullable=True),
    )
    tables['qa_index_postings'] = Table(
        'qa_index_postings',
        meta,
        Column('term', String(64), primary_key=True),
        Column('document_id', String(128), primary_key=True),
        Column('version', Integer, primary_key=True),
        Column('position', Integer, primary_key=True),
        Column('tf', Integer, nullable=False, default=1),
        Column('in_section', Boolean, nullable=False, default=False),
    )
    tables['qa_index_outbox'] = Table(
        'qa_index_outbox',
        meta,
        Column('document_id', String(128), primary_key=True),
        Column('version', Integer, primary_key=True),
        Column('status', String(16), primary_key=True),
        Column('payload', JSON, nullable=False),
        Column('ready_at', Float, nullable=True),
        Column('attempts', Integer, nullable=False, default=0),
        Column('lease', String(32), nullable=True),
        Column('lease_until', Float, nullable=True),
    )
    tables['qa_faq_snapshots'] = Table(
        'qa_faq_snapshots',
        meta,
        Column('etag', String(128), primary_key=True),
        Column('items', JSON, nullable=False),
    )
    tables['qa_faq_head'] = Table(
        'qa_faq_head',
        meta,
        Column('id', Integer, primary_key=True),
        Column('etag', String(128), nullable=True),
        Column('revision', Integer, nullable=False, default=0),
    )
    tables['qa_faq_current'] = Table(
        'qa_faq_current',
        meta,
        Column('faq_id', String(128), primary_key=True),
        Column('content', JSON, nullable=False),
        Column('enabled', Boolean, nullable=False, default=False),
    )
    tables['qa_sessions'] = Table(
        'qa_sessions',
        meta,
        Column('id', String(36), primary_key=True),
        Column('position', Integer, nullable=False, default=0),
    )
    tables['qa_index_snapshots'] = Table(
        'qa_index_snapshots',
        meta,
        Column('snapshot_id', String(64), primary_key=True),
        Column('scope', JSON, nullable=False),
    )
    tables['qa_turns'] = Table(
        'qa_turns',
        meta,
        Column('session_id', String(36), primary_key=True),
        Column('request_id', String(128), primary_key=True),
        Column('question', JSON, nullable=False),
        Column('position', Integer, nullable=False),
        Column('status', String(24), nullable=True),
        Column('created_at', Float, nullable=False),
        Column('deadline', Float, nullable=False),
        Column('lease', String(32), nullable=True),
        Column('lease_until', Float, nullable=True),
        Column('faq_etag', String(128), nullable=True),
        Column('inputs', JSON, nullable=True),
        Column('events', JSON, nullable=False),
    )
    tables['qa_sync_heads'] = Table(
        'qa_sync_heads',
        meta,
        Column('kind', String(16), primary_key=True),
        Column('resource_id', String(128), primary_key=True),
        Column('version', Integer, nullable=False, default=0),
        Column('operation', String(16), nullable=True),
    )
    tables['qa_sync_receipts'] = Table(
        'qa_sync_receipts',
        meta,
        Column('kind', String(16), primary_key=True),
        Column('resource_id', String(128), primary_key=True),
        Column('version', Integer, primary_key=True),
        Column('payload', JSON, nullable=False),
    )

    # Risk (1)
    tables['risk_interpretation_runs'] = Table(
        'risk_interpretation_runs',
        meta,
        Column('run_id', String(64), primary_key=True),
        Column('request_id', String(128), nullable=False),
        Column('rule_id', String(128), nullable=False),
        Column('rule_name', String(200), nullable=False, default=''),
        Column('flight_no', String(64), nullable=False, default=''),
        Column('flight_date', String(32), nullable=False, default=''),
        Column('status', String(16), nullable=False),
        Column('http_status', Integer, nullable=False),
        Column('error_code', String(64), nullable=True),
        Column('retryable', Boolean, nullable=True),
        Column('knowledge_truncated', Boolean, nullable=False, default=False),
        Column('processing_duration_ms', Integer, nullable=True),
        Column('request_payload', JSON, nullable=True),
        Column('response_payload', JSON, nullable=True),
        Column('created_at', Float, nullable=False),
    )

    # Mock Java backend table that must NEVER be touched or dropped.
    if include_backend_table:
        tables['icc_aircraft'] = Table(
            'icc_aircraft',
            meta,
            Column('aircraft_id', Integer, primary_key=True),
            Column('tail_no', String(32), nullable=False),
        )

    meta.create_all(engine)
    return tables


def _seed_legacy_data(engine, tables: dict[str, Table], *, include_optional_version_cols: bool = True) -> dict[str, int]:
    vec_blob = struct.pack('<4f', 0.25, 0.5, -0.5, 0.75)
    with engine.begin() as conn:
        # SOP (7)
        conn.execute(
            insert(tables['sop_v07_meetings']),
            [
                {
                    'id': 'mtg-01',
                    'snapshot_id': 'snap-01',
                    'rules': [{'rule_id': 'R1', 'title': '氧面罩检查'}],
                    'state': {'phase': 'main', 'meeting_info': {'flight_no': 'SYN3001'}},
                },
                {
                    'id': 'mtg-02',
                    'snapshot_id': 'snap-02',
                    'rules': [{'rule_id': 'R2', 'title': '客舱门确认'}],
                    'state': {'phase': 'supplement', 'meeting_info': {'flight_no': 'SYN3002'}},
                },
            ],
        )
        conn.execute(
            insert(tables['sop_v07_segments']),
            [
                {
                    'meeting_id': 'mtg-01',
                    'phase': 'main',
                    'seq': 1,
                    'segment_id': 'seg-1',
                    'received_at': 1700000001.5,
                    'body': {'segment_id': 'seg-1', 'seq': 1, 'text': '已确认氧气面罩压力正常'},
                },
                {
                    'meeting_id': 'mtg-02',
                    'phase': 'supplement',
                    'seq': 1,
                    'segment_id': 'seg-2',
                    'received_at': 1700000002.5,
                    'body': {'segment_id': 'seg-2', 'seq': 1, 'text': '补录客舱门交叉检查完成'},
                },
            ],
        )
        conn.execute(
            insert(tables['sop_v07_batches']),
            [
                {
                    'meeting_id': 'mtg-01',
                    'phase': 'main',
                    'batch_id': 'batch-1',
                    'digest': 'd' * 64,
                    'receipt': {'accepted': True, 'count': 1},
                }
            ],
        )
        conn.execute(
            insert(tables['sop_v07_tasks']),
            [
                {
                    'id': 'task-01',
                    'meeting_id': 'mtg-01',
                    'position': 1,
                    'kind': 'main_final_review',
                    'phase': 'main',
                    'phase_final': 1,
                    'target': 1,
                    'status': 'succeeded',
                    'ready_at': 1700000010.0,
                    'created_at': 1700000010.0,
                    'started_at': 1700000011.0,
                    'ended_at': 1700000015.0,
                    'recoveries': 0,
                    'plan': {'model': 'test-model'},
                    'result': {'sop_coverage': {'covered_rule_count': 1, 'total_rule_count': 1}},
                    'error_code': None,
                    'retryable': None,
                    'calls': 2,
                    'tokens': 512,
                },
                {
                    'id': 'task-02',
                    'meeting_id': 'mtg-01',
                    'position': 2,
                    'kind': 'minutes_generate',
                    'phase': 'final',
                    'phase_final': 1,
                    'target': 1,
                    'status': 'succeeded',
                    'ready_at': 1700000020.0,
                    'created_at': 1700000020.0,
                    'started_at': 1700000021.0,
                    'ended_at': 1700000025.0,
                    'recoveries': 1,
                    'plan': {'model': 'test-model'},
                    'result': {'final_sop_coverage': {'covered_rule_count': 1, 'total_rule_count': 1}},
                    'error_code': None,
                    'retryable': None,
                    'calls': 3,
                    'tokens': 1024,
                },
            ],
        )
        conn.execute(
            insert(tables['sop_v07_artifacts']),
            [{'task_id': 'task-01', 'work_key': 'wk-' + 'a' * 61, 'body': {'items': ['R1']}}],
        )
        conn.execute(
            insert(tables['sop_v07_attempts']),
            [
                {
                    'lease': 'lease-01',
                    'task_id': 'task-01',
                    'started_at': 1700000011.0,
                    'ended_at': 1700000015.0,
                    'outcome': 'succeeded',
                }
            ],
        )
        conn.execute(
            insert(tables['sop_v08_outbox']),
            [
                {
                    'id': 'evt-01',
                    'meeting_id': 'mtg-01',
                    'task_id': 'task-01',
                    'event_seq': 1,
                    'body': {'event_id': 'evt-01', 'status': 'succeeded'},
                    'status': 'confirmed',
                    'ready_at': 1700000016.0,
                    'lease': None,
                    'attempt_count': 1,
                    'last_error': None,
                }
            ],
        )

        # QA (13)
        conn.execute(
            insert(tables['qa_index_documents']),
            [
                {
                    'document_id': 'doc-active',
                    'latest_version': 1,
                    'disabled_through': 0,
                    'active_version': 1,
                    'enabled': True,
                    'deleted': False,
                },
                {
                    'document_id': 'doc-deleted',
                    'latest_version': 1,
                    'disabled_through': 0,
                    'active_version': None,
                    'enabled': False,
                    'deleted': True,
                },
            ],
        )
        ver_rows = [
            {
                'document_id': 'doc-active',
                'version': 1,
                'body': {'file_name': '客舱安全手册.pdf', 'file_url': 'https://example.invalid/manual.pdf'},
                'display_name': '客舱安全手册.pdf',
                'category': '运行手册',
                'actual_format': 'pdf',
                'status': 'completed',
                'error': None,
                'queued_at': 1700001000.0,
                'lease': None,
                'lease_until': None,
                'embedding_id': 'emb-v1',
                'dimensions': 4,
            },
            {
                'document_id': 'doc-deleted',
                'version': 1,
                'body': {'file_name': '已删除旧手册.txt'},
                'display_name': '已删除旧手册.txt',
                'category': '归档',
                'actual_format': 'txt',
                'status': 'deleting',
                'error': None,
                'queued_at': 1700000900.0,
                'lease': None,
                'lease_until': None,
                'embedding_id': None,
                'dimensions': None,
            },
        ]
        if include_optional_version_cols:
            ver_rows[0].update({'chunk_count': 2, 'total_chars': 42, 'postings_ready': True, 'updated_at': 1700001010.5})
            # Intentionally test NULL postings_ready coalescing to False
            ver_rows[1].update({'chunk_count': 0, 'total_chars': 0, 'postings_ready': None, 'updated_at': None})
        conn.execute(insert(tables['qa_index_versions']), ver_rows)

        conn.execute(
            insert(tables['qa_index_chunks']),
            [
                {
                    'document_id': 'doc-active',
                    'version': 1,
                    'position': 0,
                    'quote': '起飞前必须检查便携式氧气瓶压力表指针在绿区。',
                    'locator': {'page': 12, 'section': '3.2 氧气设备'},
                    'terms': '起飞 氧气瓶 压力表 绿区',
                    'embedding': [0.25, 0.5, -0.5, 0.75],
                    'embedding_blob': vec_blob,
                },
                {
                    'document_id': 'doc-active',
                    'version': 1,
                    'position': 1,
                    'quote': '开关舱门前执行双人交叉检查制度。',
                    'locator': {'page': 15, 'section': '3.5 舱门操作'},
                    'terms': '舱门 双人 交叉检查',
                    'embedding': None,
                    'embedding_blob': None,
                },
            ],
        )
        conn.execute(
            insert(tables['qa_index_postings']),
            [
                {'term': '氧气瓶', 'document_id': 'doc-active', 'version': 1, 'position': 0, 'tf': 2, 'in_section': True},
                {'term': '压力表', 'document_id': 'doc-active', 'version': 1, 'position': 0, 'tf': 1, 'in_section': False},
                {'term': '舱门', 'document_id': 'doc-active', 'version': 1, 'position': 1, 'tf': 1, 'in_section': True},
            ],
        )
        conn.execute(
            insert(tables['qa_index_outbox']),
            [
                {
                    'document_id': 'doc-active',
                    'version': 1,
                    'status': 'completed',
                    'payload': {'document_id': 'doc-active', 'status': 'completed'},
                    'ready_at': None,
                    'attempts': 1,
                    'lease': None,
                    'lease_until': None,
                }
            ],
        )
        faq_items = [
            {
                'faq_id': 'faq-01',
                'version': 'v1',
                'question': '便携式氧气瓶怎么检查？',
                'answer': '确认压力表在绿区且铅封完好。',
                'category': '应急设备',
                'keywords': ['氧气瓶', '压力表'],
            }
        ]
        conn.execute(
            insert(tables['qa_faq_snapshots']),
            [{'etag': 'push:abc123', 'items': faq_items}],
        )
        conn.execute(
            insert(tables['qa_faq_head']),
            [
                {'id': 1, 'etag': '"legacy-v1"', 'revision': 2},
                {'id': 2, 'etag': 'push:abc123', 'revision': 5},
            ],
        )
        conn.execute(
            insert(tables['qa_faq_current']),
            [{'faq_id': 'faq-01', 'content': faq_items[0], 'enabled': True}],
        )
        sid = '11111111-2222-4333-8444-555555555555'
        conn.execute(insert(tables['qa_sessions']), [{'id': sid, 'position': 1}])
        conn.execute(
            insert(tables['qa_index_snapshots']),
            [{'snapshot_id': 'isnap-01', 'scope': [['doc-active', 1, '客舱安全手册.pdf']]}],
        )
        conn.execute(
            insert(tables['qa_turns']),
            [
                {
                    'session_id': sid,
                    'request_id': 'req-qa-01',
                    'question': '便携式氧气瓶怎么检查？',
                    'position': 1,
                    'status': 'faq_answered',
                    'created_at': 1700002000.0,
                    'deadline': 1700002120.0,
                    'lease': None,
                    'lease_until': None,
                    'faq_etag': 'push:abc123',
                    'inputs': {'snapshot_id': 'isnap-01'},
                    'events': [
                        ['delta', {'text': '确认压力表在绿区。'}],
                        ['done', {'status': 'faq_answered', 'answer': '确认压力表在绿区。', 'sources': [{'id': 'faq-01'}]}],
                    ],
                }
            ],
        )
        conn.execute(
            insert(tables['qa_sync_heads']),
            [
                {'kind': 'document', 'resource_id': 'doc-active', 'version': 1, 'operation': 'create'},
                {'kind': 'faq', 'resource_id': 'faq-01', 'version': 1, 'operation': 'enable'},
            ],
        )
        conn.execute(
            insert(tables['qa_sync_receipts']),
            [
                {
                    'kind': 'document',
                    'resource_id': 'doc-active',
                    'version': 1,
                    'payload': {'document_id': 'doc-active', 'version': 'v1', 'operation': 'create'},
                },
                {
                    'kind': 'faq',
                    'resource_id': 'faq-01',
                    'version': 1,
                    'payload': {'faq_id': 'faq-01', 'version': 'v1', 'operation': 'enable'},
                },
            ],
        )

        # Risk (1)
        conn.execute(
            insert(tables['risk_interpretation_runs']),
            [
                {
                    'run_id': 'risk-01',
                    'request_id': 'req-risk-01',
                    'rule_id': 'RULE-WEATHER-01',
                    'rule_name': '低能见度运行风险',
                    'flight_no': 'SYN3001',
                    'flight_date': '2026-12-15',
                    'status': 'succeeded',
                    'http_status': 200,
                    'error_code': None,
                    'retryable': None,
                    'knowledge_truncated': False,
                    'processing_duration_ms': 320,
                    'request_payload': {'rule': {'combination_logic': 'AND'}, 'factors': [{'name': 'RVR'}]},
                    'response_payload': {'briefing_points': ['关注落地标准'], 'references': [{'title': '手册'}]},
                    'created_at': 1700003000.0,
                }
            ],
        )

        if 'icc_aircraft' in tables:
            conn.execute(insert(tables['icc_aircraft']), [{'aircraft_id': 1, 'tail_no': 'B-9999'}])

    return {
        'sop_v07_meetings': 2,
        'sop_v07_segments': 2,
        'sop_v07_batches': 1,
        'sop_v07_tasks': 2,
        'sop_v07_artifacts': 1,
        'sop_v07_attempts': 1,
        'sop_v08_outbox': 1,
        'qa_index_documents': 2,
        'qa_index_versions': 2,
        'qa_index_chunks': 2,
        'qa_index_postings': 3,
        'qa_index_outbox': 1,
        'qa_faq_snapshots': 1,
        'qa_faq_head': 2,
        'qa_faq_current': 1,
        'qa_sessions': 1,
        'qa_index_snapshots': 1,
        'qa_turns': 1,
        'qa_sync_heads': 2,
        'qa_sync_receipts': 2,
        'risk_interpretation_runs': 1,
    }


def test_full_21_table_migration_idempotency_readback_and_drop_old(tmp_path: Path, capsys):
    db_file = tmp_path / 'migrate_e2e.sqlite'
    dsn = f'sqlite:///{db_file.as_posix()}'
    engine = create_engine(dsn)
    try:
        legacy_tables = _create_legacy_21_tables(engine, include_optional_version_cols=True, include_backend_table=True)
        expected_counts = _seed_legacy_data(engine, legacy_tables, include_optional_version_cols=True)
    finally:
        engine.dispose()

    # 1. --dry-run must be strictly read-only and never leak DSN/credentials.
    rc_dry = migrate_tables_to_icc_ai.main(['--database-url', dsn, '--dry-run'])
    assert rc_dry == 0
    dry_out = capsys.readouterr().out
    assert str(db_file) not in dry_out
    dry_report = json.loads(dry_out)
    assert dry_report['mode'] == 'dry_run'
    assert dry_report['legacy_tables_present'] == 21
    assert all(not row['new_exists'] for row in dry_report['tables'])

    # 2. First migration run migrates all 21 tables cleanly with 21/21 exact row counts.
    rc_run1 = migrate_tables_to_icc_ai.main(['--database-url', dsn, '--batch-size', '2'])
    assert rc_run1 == 0
    run1_report = json.loads(capsys.readouterr().out)
    assert run1_report['all_matched'] is True
    assert run1_report['mismatches'] == []
    assert run1_report['dropped_tables'] == []
    for row in run1_report['tables']:
        assert row['old_exists'] is True
        assert row['new_exists'] is True
        assert row['old_count'] == expected_counts[row['old_table']]
        assert row['new_count'] == expected_counts[row['old_table']]
        assert row['matched'] is True

    # 3. Second migration run proves 100% idempotency (zero duplicate inserts, exact counts unchanged).
    rc_run2 = migrate_tables_to_icc_ai.main(['--database-url', dsn, '--batch-size', '2'])
    assert rc_run2 == 0
    run2_report = json.loads(capsys.readouterr().out)
    assert run2_report['all_matched'] is True
    for row in run2_report['tables']:
        assert row['inserted'] == 0, f're-run inserted duplicate rows into {row["new_table"]}'
        assert row['old_count'] == row['new_count'] == expected_counts[row['old_table']]

    # 4. --verify-only confirms 21/21 exact reconciliation.
    rc_ver = migrate_tables_to_icc_ai.main(['--database-url', dsn, '--verify-only'])
    assert rc_ver == 0
    ver_report = json.loads(capsys.readouterr().out)
    assert ver_report['all_matched'] is True

    # 5. Verify audit columns, preserved deleted=1 flag, optional qa_index_versions cols, blob, and faq_head slots.
    check_engine = create_engine(dsn)
    try:
        qa_migration.check_runtime_schema(check_engine)
        with check_engine.connect() as conn:
            docs = {
                r['document_id']: dict(r)
                for r in conn.execute(select(qa_index_store.documents)).mappings().all()
            }
            assert docs['doc-active']['deleted'] is False
            assert docs['doc-deleted']['deleted'] is True
            for col in AUDIT_COLUMN_NAMES:
                assert docs['doc-active'][col] is not None
            assert docs['doc-active']['creator_staff_num'] == 'system'
            assert docs['doc-active']['creator_staff_name'] == '算法服务'
            assert docs['doc-active']['update_staff_num'] == 'system'
            assert docs['doc-active']['update_staff_name'] == '算法服务'

            vers = {
                (r['document_id'], r['version']): dict(r)
                for r in conn.execute(select(qa_index_store.versions)).mappings().all()
            }
            assert vers[('doc-active', 1)]['chunk_count'] == 2
            assert vers[('doc-active', 1)]['total_chars'] == 42
            assert vers[('doc-active', 1)]['postings_ready'] is True
            assert vers[('doc-active', 1)]['updated_at'] == 1700001010.5
            assert vers[('doc-deleted', 1)]['postings_ready'] is False

            chunk0 = conn.execute(
                select(qa_index_store.chunks).where(
                    qa_index_store.chunks.c.document_id == 'doc-active',
                    qa_index_store.chunks.c.position == 0,
                )
            ).mappings().one()
            assert chunk0['embedding_blob'] == struct.pack('<4f', 0.25, 0.5, -0.5, 0.75)
            assert chunk0['locator'] == {'page': 12, 'section': '3.2 氧气设备'}

            heads = {
                r['head_slot']: (r['etag'], r['revision'])
                for r in conn.execute(select(qa_turn_store.faq_head)).mappings().all()
            }
            assert heads == {1: ('"legacy-v1"', 2), 2: ('push:abc123', 5)}
    finally:
        check_engine.dispose()

    # 6. Verify all new stores + DatabaseReader read back migrated records cleanly.
    sop = sop_v07_store.Store(dsn)
    turn_store = qa_turn_store.TurnStore(dsn)
    index_store = qa_index_store.IndexStore(dsn)
    reader = DatabaseReader(dsn)
    try:
        with sop.engine.connect() as conn:
            mtg = sop.meeting(conn, 'mtg-01')
            assert mtg is not None and mtg['id'] == 'mtg-01' and mtg['meeting_code'] == 'mtg-01'
            tsk = sop.task(conn, 'task-01')
            assert tsk is not None and tsk['id'] == 'task-01' and tsk['task_code'] == 'task-01'

        doc_list = reader.list_documents()
        assert doc_list['connected'] is True
        assert [d['document_id'] for d in doc_list['documents']] == ['doc-active']
        assert doc_list['documents'][0]['chunk_count'] == 2

        chunk_res = reader.list_chunks('doc-active', 'v1', q='氧气瓶')
        assert chunk_res is not None and chunk_res['filtered_total'] == 1

        faq_res = reader.list_faqs()
        assert faq_res['total'] == 1 and faq_res['items'][0]['faq_id'] == 'faq-01'

        sop_list = reader.list_sop_meetings()
        assert {m['meeting_id'] for m in sop_list['items']} == {'mtg-01', 'mtg-02'}
        sop_detail = reader.get_sop_meeting_detail('mtg-01')
        assert sop_detail is not None and sop_detail['tasks']['main_final']['task_id'] == 'task-01'

        qa_list = reader.list_qa_sessions()
        assert len(qa_list['items']) == 1 and qa_list['items'][0]['status'] == 'faq_answered'
        qa_detail = reader.get_qa_session_detail('11111111-2222-4333-8444-555555555555')
        assert qa_detail is not None and qa_detail['turns'][0]['question'] == '便携式氧气瓶怎么检查？'

        risk_list = reader.list_risk_runs()
        assert len(risk_list['items']) == 1 and risk_list['items'][0]['combination_logic'] == 'AND'
        risk_detail = reader.get_risk_run_detail('risk-01')
        assert risk_detail is not None and risk_detail['rule_name'] == '低能见度运行风险'

        counts = reader.count_history()
        assert counts == {'sop': 2, 'qa': 1, 'risk': 1, 'connected': True}
    finally:
        reader.close()
        index_store.close()
        turn_store.close()
        sop.close()

    # 7. --drop-old MUST refuse when any single table count mismatches.
    tamper_engine = create_engine(dsn)
    try:
        with tamper_engine.begin() as conn:
            conn.execute(text("DELETE FROM icc_ai_risk_run WHERE run_id = 'risk-01'"))
    finally:
        tamper_engine.dispose()

    rc_refused = migrate_tables_to_icc_ai.main(['--database-url', dsn, '--verify-only', '--drop-old'])
    assert rc_refused == 1
    refused_report = json.loads(capsys.readouterr().out)
    assert refused_report['all_matched'] is False
    assert 'risk_interpretation_runs' in refused_report['mismatches']
    assert refused_report['dropped_tables'] == []
    assert refused_report['drop_refused_reason']

    # 8. Re-run migration + --drop-old: restores missing risk row, reconciles 21/21, drops ONLY the 21 legacy tables.
    rc_drop = migrate_tables_to_icc_ai.main(['--database-url', dsn, '--drop-old'])
    assert rc_drop == 0
    drop_report = json.loads(capsys.readouterr().out)
    assert drop_report['all_matched'] is True
    assert drop_report['dropped_tables'] == list(migrate_tables_to_icc_ai.LEGACY_DROP_ORDER)

    final_engine = create_engine(dsn)
    try:
        with final_engine.connect() as conn:
            remaining = set(inspect(conn).get_table_names())
            assert set(migrate_tables_to_icc_ai.LEGACY_DROP_ORDER).isdisjoint(remaining)
            assert {s.new_table.name for s in migrate_tables_to_icc_ai.TABLE_SPECS}.issubset(remaining)
            assert 'icc_aircraft' in remaining
            tail = conn.scalar(text('SELECT tail_no FROM icc_aircraft WHERE aircraft_id = 1'))
            assert tail == 'B-9999'
    finally:
        final_engine.dispose()


def test_migration_handles_minimal_legacy_versions_and_slot2_only_faq_head(tmp_path: Path, capsys):
    """Legacy DB missing optional qa_index_versions columns and having only slot-2 in qa_faq_head."""
    db_file = tmp_path / 'migrate_minimal.sqlite'
    dsn = f'sqlite:///{db_file.as_posix()}'
    engine = create_engine(dsn)
    try:
        legacy_tables = _create_legacy_21_tables(engine, include_optional_version_cols=False, include_backend_table=False)
        _seed_legacy_data(engine, legacy_tables, include_optional_version_cols=False)
        with engine.begin() as conn:
            conn.execute(text('DELETE FROM qa_faq_head WHERE id = 1'))
    finally:
        engine.dispose()

    rc = migrate_tables_to_icc_ai.main(['--database-url', dsn])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report['all_matched'] is True

    check_engine = create_engine(dsn)
    try:
        with check_engine.connect() as conn:
            heads = conn.execute(select(qa_turn_store.faq_head.c.head_slot, qa_turn_store.faq_head.c.etag)).all()
            assert heads == [(2, 'push:abc123')]
            ver = conn.execute(
                select(
                    qa_index_store.versions.c.chunk_count,
                    qa_index_store.versions.c.postings_ready,
                    qa_index_store.versions.c.updated_at,
                ).where(qa_index_store.versions.c.document_id == 'doc-active')
            ).one()
            assert ver == (None, False, None)
    finally:
        check_engine.dispose()


def test_mysql_postings_fast_path_uses_50_chunk_batches():
    """Verify MySQL/OceanBase fast path issues server-side INSERT IGNORE ... SELECT in 50-chunk batches."""
    from datetime import datetime

    executed: list[tuple[str, dict[str, Any] | None]] = []

    class FakeResult:
        def __init__(self, rows=None, rowcount=0):
            self._rows = rows or []
            self.rowcount = rowcount

        def mappings(self):
            return self

        def all(self):
            return self._rows

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def execute(self, stmt, params=None):
            sql = str(stmt)
            executed.append((sql, dict(params) if params else None))
            if 'GROUP BY document_id, version' in sql:
                return FakeResult(
                    rows=[
                        {'document_id': 'doc-big', 'version': 2, 'min_pos': 0, 'max_pos': 124},
                    ]
                )
            return FakeResult(rowcount=150)

    class FakeEngine:
        def connect(self):
            return FakeConn()

        def begin(self):
            return FakeConn()

    total = migrate_tables_to_icc_ai._migrate_postings_mysql_fast(
        FakeEngine(),
        {'term', 'document_id', 'version', 'position', 'tf', 'in_section'},
        datetime(2026, 12, 15, 12, 0, 0),
    )
    # 0..124 in spans of 50 => [0, 50), [50, 100), [100, 150) => 3 batches * 150 rows = 450
    assert total == 450
    inserts = [(sql, p) for sql, p in executed if sql.startswith('INSERT IGNORE INTO icc_ai_qa_posting')]
    assert len(inserts) == 3
    assert [(p['d'], p['v'], p['p0'], p['p1']) for _, p in inserts] == [
        ('doc-big', 2, 0, 50),
        ('doc-big', 2, 50, 100),
        ('doc-big', 2, 100, 150),
    ]
    assert 'FROM qa_index_postings' in inserts[0][0]
    assert 'WHERE document_id = :d AND version = :v AND position >= :p0 AND position < :p1' in inserts[0][0]


def test_reconcile_faq_head_never_overwrites_live_slot2_or_populated_slot1(tmp_path: Path, capsys):
    """F1 regression: _reconcile_faq_head only overwrites empty slot-1 placeholder, never live slot-2/slot-1."""
    db_file = tmp_path / 'migrate_f1.sqlite'
    dsn = f'sqlite:///{db_file.as_posix()}'
    engine = create_engine(dsn)
    try:
        legacy_tables = _create_legacy_21_tables(engine, include_optional_version_cols=True, include_backend_table=False)
        _seed_legacy_data(engine, legacy_tables, include_optional_version_cols=True)
    finally:
        engine.dispose()

    # Initial migration populates slot 1 (overwriting TurnStore.initialize placeholder) and inserts slot 2.
    assert migrate_tables_to_icc_ai.main(['--database-url', dsn]) == 0
    capsys.readouterr()

    # Simulate live v2.1.0 updates advancing head_slot=2 and head_slot=1 after cutover.
    live_engine = create_engine(dsn)
    try:
        with live_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE icc_ai_qa_faq_head SET etag = 'push:LIVE_NEW', revision = 99 WHERE head_slot = 2"
                )
            )
            conn.execute(
                text(
                    "UPDATE icc_ai_qa_faq_head SET etag = '\"live-slot1\"', revision = 10 WHERE head_slot = 1"
                )
            )
    finally:
        live_engine.dispose()

    # Re-running migration MUST NOT roll back live head_slot=2 or populated head_slot=1.
    assert migrate_tables_to_icc_ai.main(['--database-url', dsn]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['all_matched'] is True

    check_engine = create_engine(dsn)
    try:
        with check_engine.connect() as conn:
            heads = {
                r['head_slot']: (r['etag'], r['revision'])
                for r in conn.execute(select(qa_turn_store.faq_head)).mappings().all()
            }
            assert heads == {1: ('"live-slot1"', 10), 2: ('push:LIVE_NEW', 99)}
    finally:
        check_engine.dispose()


def test_double_migration_with_postings_ready_false_stays_idempotent(tmp_path: Path, capsys):
    """F2 regression: migration re-run with postings_ready=False never triggers postings backfill mismatch."""
    db_file = tmp_path / 'migrate_f2.sqlite'
    dsn = f'sqlite:///{db_file.as_posix()}'
    engine = create_engine(dsn)
    try:
        legacy_tables = _create_legacy_21_tables(engine, include_optional_version_cols=False, include_backend_table=False)
        _seed_legacy_data(engine, legacy_tables, include_optional_version_cols=False)
    finally:
        engine.dispose()

    # Run 1 migrates completed version with postings_ready=False and 3 legacy postings.
    assert migrate_tables_to_icc_ai.main(['--database-url', dsn]) == 0
    rep1 = json.loads(capsys.readouterr().out)
    assert rep1['all_matched'] is True
    post1 = next(t for t in rep1['tables'] if t['old_table'] == 'qa_index_postings')
    assert post1['old_count'] == 3 and post1['new_count'] == 3

    # Run 2 (crash-resume / idempotent re-run) MUST keep all_matched=True without backfilling postings.
    assert migrate_tables_to_icc_ai.main(['--database-url', dsn]) == 0
    rep2 = json.loads(capsys.readouterr().out)
    assert rep2['all_matched'] is True
    post2 = next(t for t in rep2['tables'] if t['old_table'] == 'qa_index_postings')
    assert post2['old_count'] == 3 and post2['new_count'] == 3 and post2['inserted'] == 0

    check_engine = create_engine(dsn)
    try:
        with check_engine.connect() as conn:
            pr = conn.scalar(
                select(qa_index_store.versions.c.postings_ready).where(
                    qa_index_store.versions.c.document_id == 'doc-active',
                    qa_index_store.versions.c.version == 1,
                )
            )
            assert pr is False
    finally:
        check_engine.dispose()

    # --drop-old while stopped must now succeed cleanly.
    assert migrate_tables_to_icc_ai.main(['--database-url', dsn, '--verify-only', '--drop-old']) == 0
    rep_drop = json.loads(capsys.readouterr().out)
    assert rep_drop['all_matched'] is True
    assert rep_drop['dropped_tables'] == list(migrate_tables_to_icc_ai.LEGACY_DROP_ORDER)

    # Normal runtime IndexStore.initialize() (default backfill_postings=True) still backfills as expected.
    runtime_store = qa_index_store.IndexStore(dsn)
    try:
        runtime_store.initialize()
        with runtime_store.engine.connect() as conn:
            pr_after = conn.scalar(
                select(qa_index_store.versions.c.postings_ready).where(
                    qa_index_store.versions.c.document_id == 'doc-active',
                    qa_index_store.versions.c.version == 1,
                )
            )
            assert pr_after is True
    finally:
        runtime_store.close()


def test_nullable_json_columns_preserve_sql_null_not_json_literal_null(tmp_path: Path, capsys):
    """F4 regression: all 6 nullable JSON columns migrate SQL NULL as SQL NULL, never JSON literal 'null'."""
    from sqlalchemy.dialects import mysql

    db_file = tmp_path / 'migrate_f4.sqlite'
    dsn = f'sqlite:///{db_file.as_posix()}'
    engine = create_engine(dsn)
    try:
        legacy_tables = _create_legacy_21_tables(engine, include_optional_version_cols=True, include_backend_table=False)
        _seed_legacy_data(engine, legacy_tables, include_optional_version_cols=True)
        # Seed additional rows whose nullable JSON columns are SQL NULL (use raw SQL NULL so SQLite stores NULL).
        with engine.begin() as conn:
            conn.execute(
                text(
                    'INSERT INTO sop_v07_tasks '
                    '(id, meeting_id, position, kind, phase, phase_final, target, status, '
                    'ready_at, created_at, recoveries, plan, result, calls, tokens) '
                    "VALUES ('task-null-json', 'mtg-01', 3, 'main_final_review', 'main', 0, 1, 'queued', "
                    '1700000030.0, 1700000030.0, 0, NULL, NULL, 0, 0)'
                )
            )
            conn.execute(
                text(
                    "UPDATE qa_index_versions SET error = NULL WHERE document_id = 'doc-active' AND version = 1"
                )
            )
            conn.execute(
                text(
                    'INSERT INTO qa_turns '
                    '(session_id, request_id, question, position, status, created_at, deadline, inputs, events) '
                    "VALUES ('11111111-2222-4333-8444-555555555555', 'req-qa-null', '\"测试空inputs\"', 2, NULL, "
                    "1700002010.0, 1700002130.0, NULL, '[]')"
                )
            )
            conn.execute(
                text(
                    'INSERT INTO risk_interpretation_runs '
                    '(run_id, request_id, rule_id, rule_name, flight_no, flight_date, status, http_status, '
                    'knowledge_truncated, request_payload, response_payload, created_at) '
                    "VALUES ('risk-null-json', 'req-risk-null', 'RULE-NULL', '空载荷测试', 'SYN3009', '2026-12-15', "
                    "'failed', 500, 0, NULL, NULL, 1700003010.0)"
                )
            )
    finally:
        engine.dispose()

    assert migrate_tables_to_icc_ai.main(['--database-url', dsn]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['all_matched'] is True

    check_engine = create_engine(dsn)
    try:
        with check_engine.connect() as conn:
            # Verify raw SQLite storage type is 'null' (SQL NULL), NOT 'text' ('null').
            checks = [
                ("SELECT typeof(plan), typeof(result) FROM icc_ai_sop_task WHERE task_code = 'task-null-json'", ('null', 'null')),
                ("SELECT typeof(error) FROM icc_ai_qa_version WHERE document_id = 'doc-active' AND version = 1", ('null',)),
                ("SELECT typeof(embedding) FROM icc_ai_qa_chunk WHERE document_id = 'doc-active' AND position = 1", ('null',)),
                ("SELECT typeof(inputs) FROM icc_ai_qa_turn WHERE request_id = 'req-qa-null'", ('null',)),
                (
                    "SELECT typeof(request_payload), typeof(response_payload) FROM icc_ai_risk_run WHERE run_id = 'risk-null-json'",
                    ('null', 'null'),
                ),
            ]
            for sql, expected in checks:
                got = tuple(conn.execute(text(sql)).one())
                assert got == expected, f'{sql} returned {got!r}, expected {expected!r}'

            # Non-null JSON values in the same tables still migrate cleanly without double-encoding.
            non_null_plan = conn.scalar(
                select(sop_v07_store.tasks.c.plan).where(sop_v07_store.tasks.c.task_code == 'task-01')
            )
            assert non_null_plan == {'model': 'test-model'}
    finally:
        check_engine.dispose()

    # Verify MySQL bind processor on write-side Table view also preserves SQL NULL for all 6 columns.
    mysql_dialect = mysql.dialect()
    expected_nullable_json = {
        'sop_v07_tasks': ('plan', 'result'),
        'qa_index_versions': ('error',),
        'qa_turns': ('inputs',),
        'risk_interpretation_runs': ('request_payload', 'response_payload'),
    }
    specs_by_old = {s.old_name: s for s in migrate_tables_to_icc_ai.TABLE_SPECS}
    for old_name, cols in expected_nullable_json.items():
        write_tbl = migrate_tables_to_icc_ai._build_target_write_table(specs_by_old[old_name])
        for col_name in cols:
            bp = write_tbl.c[col_name].type.bind_processor(mysql_dialect)
            assert (bp(None) if bp is not None else None) is None, (
                f'MySQL bind_processor for {write_tbl.name}.{col_name} must emit SQL NULL for None'
            )

    # F5 hardening assertions: qa_faq_snapshots stmt_batch_cap lowered to 2.
    assert specs_by_old['qa_faq_snapshots'].stmt_batch_cap == 2
