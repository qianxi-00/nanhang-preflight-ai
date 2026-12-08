"""Real MySQL 8.0 integration tests covering SOP, QA, Risk, Test Console, and Prune.

Activated only when ``TEST_MYSQL_URL`` is set (e.g. ``mysql+pymysql://user:pass@host:3306/db``).
When unset, every test in this module is skipped so local unit test runs remain offline-safe.
"""

from __future__ import annotations

import os
from time import monotonic, sleep, time

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine, func, insert, inspect, select, text, update
from sqlalchemy.exc import SQLAlchemyError

from preflight_ai.app import allinone, sop_primary
from preflight_ai.app.v07_api import PREFIX as SOP_PREFIX
from preflight_ai.app.v08_sender import Sender, backlog
from preflight_ai.contracts.sop_v07 import (
    PhaseBatch,
    PhaseMeetingStart,
    RecognitionPoint,
    SopRule,
    StartMeetingInfo,
    TranscriptSegment,
)
from preflight_ai.modules.sop_review.v07_queue import Queue
from preflight_ai.modules.sop_review.v07_service import SopService
from preflight_ai.platform.config import Settings
from preflight_ai.platform.db_compat import normalize_database_url, server_engine_kwargs
from preflight_ai.platform.qa_index_store import (
    IndexStore,
    chunks as qa_chunks,
    documents as qa_documents,
    outbox as qa_index_outbox,
    versions as qa_versions,
)
from preflight_ai.platform.qa_migration import check_runtime_schema
from preflight_ai.platform.qa_turn_store import (
    TurnStore,
    faq_current,
    faq_head,
    faq_snapshots,
    index_snapshots,
    sessions as qa_sessions,
    sync_faq_item,
    turns as qa_turns,
)
from preflight_ai.platform.risk_store import RiskRunStore, risk_runs
from preflight_ai.platform.sop_v07_runtime import ModelSlots, TaskRuntime
from preflight_ai.platform.sop_v07_store import (
    Store,
    artifacts as sop_artifacts,
    attempts as sop_attempts,
    batches as sop_batches,
    meetings as sop_meetings,
    outbox as sop_outbox,
    segments as sop_segments,
    tasks as sop_tasks,
)
from tools import prune_test_history
from tools.test_console.db_reader import DatabaseReader

_MYSQL_URL = os.environ.get('TEST_MYSQL_URL', '').strip()

pytestmark = pytest.mark.skipif(
    not _MYSQL_URL,
    reason='TEST_MYSQL_URL is not set; skipping real MySQL 8.0 integration tests',
)

# Child-before-parent drop order so cleanup succeeds with FOREIGN_KEY_CHECKS=1.
_ALL_PROJECT_TABLES = (
    'sop_v08_outbox',
    'sop_v07_attempts',
    'sop_v07_artifacts',
    'sop_v07_tasks',
    'sop_v07_batches',
    'sop_v07_segments',
    'sop_v07_meetings',
    'qa_turns',
    'qa_index_snapshots',
    'qa_sessions',
    'qa_faq_current',
    'qa_faq_head',
    'qa_faq_snapshots',
    'qa_index_outbox',
    'qa_index_chunks',
    'qa_index_versions',
    'qa_index_documents',
    'qa_sync_receipts',
    'qa_sync_heads',
    'qa_migration_003',
    'risk_interpretation_runs',
)


def _reset_mysql_schema(url: str) -> None:
    normalized = normalize_database_url(url)
    engine = create_engine(normalized, **server_engine_kwargs(normalized, pool_size=2, max_overflow=0))
    try:
        assert engine.dialect.name == 'mysql', f'TEST_MYSQL_URL must target MySQL, got {engine.dialect.name!r}'
        with engine.begin() as conn:
            for table_name in _ALL_PROJECT_TABLES:
                conn.execute(text(f'DROP TABLE IF EXISTS `{table_name}`'))
    finally:
        engine.dispose()


@pytest.fixture
def mysql_url():
    """Provide a clean MySQL database with all project tables dropped before and after each test."""
    _reset_mysql_schema(_MYSQL_URL)
    yield _MYSQL_URL
    _reset_mysql_schema(_MYSQL_URL)


def _sample_rule(rule_id: str = 'rule-1') -> SopRule:
    return SopRule(
        id=rule_id,
        name='燃油与备降检查',
        sopStage='航前准备',
        itemCategory='签派放行',
        ruleType='base',
        associatedRiskPoint=None,
        slot='fuel',
        riskLevel='high',
        coverageMode='any',
        recognitionPoints=[RecognitionPoint(name='确认油量', description='核对放行油量与备降场')],
        recognitionPrompt='核查机组是否确认放行油量',
        source='static',
        schemaVersion='1.0',
        enabled=True,
    )


def _sample_meeting_info() -> StartMeetingInfo:
    return StartMeetingInfo(
        flight_no='CZ3101',
        flight_date='2026-12-08',
        departure='CAN',
        arrival='PEK',
        aircraft_type='A350',
        crew_leader_name='张机长',
    )


def _sample_settings(url: str) -> Settings:
    return Settings(
        _env_file=None,
        database_url=url,
        service_token='test-service-token',
        qa_enabled=False,
        risk_interpretation_enabled=False,
        main_review_min_segments=1,
        main_review_max_wait_seconds=1,
    )


def _timeout_frame(request_id: str) -> tuple[str, dict]:
    return ('done', {'request_id': request_id, 'status': 'timeout', 'answer': '', 'sources': []})


def _setup_all_stores(url: str) -> None:
    sop_store = Store(url)
    turn_store = TurnStore(url)
    index_store = IndexStore(url)
    risk_store = RiskRunStore(sop_store.engine)
    try:
        sop_store.setup()
        turn_store.initialize()
        turn_store.ensure_fresh_faq_ready()
        index_store.initialize()
        risk_store.setup()
    finally:
        risk_store.close()
        index_store.close()
        turn_store.close()
        sop_store.close()


# ── 1. Full Schema Initialization, Idempotency & PK Inspection ───────────────


def test_schema_initialization_idempotency_and_pk_inspection(mysql_url: str) -> None:
    sop_store = Store(mysql_url)
    turn_store = TurnStore(mysql_url)
    index_store = IndexStore(mysql_url)
    risk_store = RiskRunStore(sop_store.engine, dedicated_pool=True)
    try:
        assert sop_store.mysql is True and sop_store.server_db is True
        assert turn_store.mysql is True and turn_store.server_db is True
        assert index_store.mysql is True and index_store.server_db is True
        assert risk_store._owns_engine is True

        # First run creates all tables, hot-path indexes, and fresh FAQ bootstrap snapshot.
        sop_store.setup()
        turn_store.initialize()
        assert turn_store.ensure_fresh_faq_ready() is True
        index_store.initialize()
        risk_store.setup()

        # Second run must be completely idempotent (no duplicate index or duplicate key errors).
        sop_store.setup()
        turn_store.initialize()
        turn_store.ensure_schema()
        assert turn_store.ensure_fresh_faq_ready() is False
        index_store.initialize()
        index_store.ensure_schema()
        risk_store.setup()

        sop_store.health_check()
        sop_store.ready()

        # Verify QA runtime schema check & exact PyMySQL composite PK column ordering.
        check_runtime_schema(turn_store.engine, require_initialized=True)
        with sop_store.engine.connect() as conn:
            insp = inspect(conn)
            assert insp.get_pk_constraint('qa_sync_receipts')['constrained_columns'] == [
                'kind',
                'resource_id',
                'version',
            ]
            assert insp.get_pk_constraint('qa_sync_heads')['constrained_columns'] == ['kind', 'resource_id']
            assert insp.get_pk_constraint('qa_index_outbox')['constrained_columns'] == [
                'document_id',
                'version',
                'status',
            ]

            sop_task_indexes = {idx['name']: idx['column_names'] for idx in insp.get_indexes('sop_v07_tasks')}
            assert sop_task_indexes['ix_sop_v07_task_active_head'] == ['meeting_id', 'status', 'position']

            sop_outbox_indexes = {idx['name']: idx['column_names'] for idx in insp.get_indexes('sop_v08_outbox')}
            assert sop_outbox_indexes['ix_sop_v08_outbox_unconfirmed'] == ['meeting_id', 'status', 'event_seq']

            qa_turn_indexes = {idx['name']: idx['column_names'] for idx in insp.get_indexes('qa_turns')}
            assert qa_turn_indexes['ix_qa_turns_active_queue'] == ['status', 'deadline', 'lease_until', 'created_at']
            assert qa_turn_indexes['ix_qa_turns_created_session'] == ['created_at', 'session_id']

            qa_ver_cols = {c['name'] for c in insp.get_columns('qa_index_versions')}
            assert {'chunk_count', 'total_chars'} <= qa_ver_cols
            qa_ver_indexes = {idx['name']: idx['column_names'] for idx in insp.get_indexes('qa_index_versions')}
            assert qa_ver_indexes['ix_qa_index_versions_active_queue'] == ['status', 'queued_at', 'lease_until']

            risk_indexes = {idx['name']: idx['column_names'] for idx in insp.get_indexes('risk_interpretation_runs')}
            assert risk_indexes['ix_risk_runs_rule_created'] == ['rule_id', 'created_at']
    finally:
        risk_store.close()
        index_store.close()
        turn_store.close()
        sop_store.close()


# ── 2. 64-bit Epoch Precision & 256-Char 4-Byte UTF-8 Unicode Identifiers ────


def test_double_epoch_precision_and_256_char_utf8mb4_identifiers(mysql_url: str) -> None:
    expected_ts = 1796732438.456
    # Build exact 256-character identifiers containing CJK + 4-byte emoji (utf8mb4).
    prefix_m = '航前协作✈️🛫🔥-'
    meeting_id = prefix_m + ('会' * (256 - len(prefix_m)))
    prefix_b = '批次🚀✅🌟-'
    batch_id = prefix_b + ('批' * (256 - len(prefix_b)))
    prefix_s = '分句🛫🎯🔥-'
    segment_id = prefix_s + ('句' * (256 - len(prefix_s)))
    assert len(meeting_id) == 256
    assert len(batch_id) == 256
    assert len(segment_id) == 256

    sop_store = Store(mysql_url, clock=lambda: expected_ts)
    turn_store = TurnStore(mysql_url)
    index_store = IndexStore(mysql_url)
    risk_store = RiskRunStore(sop_store.engine)
    try:
        sop_store.setup()
        turn_store.initialize()
        turn_store.ensure_fresh_faq_ready()
        index_store.initialize()
        risk_store.setup()

        settings = _sample_settings(mysql_url)
        service = SopService(sop_store, settings, protocol='0.8.0')

        status, started = service.start(
            PhaseMeetingStart(
                meeting_id=meeting_id,
                rules=[_sample_rule()],
                meeting_info=_sample_meeting_info(),
            )
        )
        assert status == 201
        assert started['meeting_id'] == meeting_id

        receipt = service.ingest(
            PhaseBatch(
                meeting_id=meeting_id,
                phase='main',
                batch_id=batch_id,
                is_final=True,
                segments=[
                    TranscriptSegment(
                        segment_id=segment_id,
                        seq=1,
                        text='机长确认放行油量与备降场信息正常✈️🔥',
                        speaker_id='spk-1',
                        audio_start_ms=0,
                        audio_end_ms=2500,
                    )
                ],
            )
        )
        assert receipt['ack'] == 'accepted'
        assert receipt['meeting_id'] == meeting_id
        assert receipt['batch_id'] == batch_id

        # Read back SOP tables directly to verify zero truncation and 64-bit DOUBLE precision.
        with sop_store.engine.connect() as conn:
            got_mid = conn.scalar(select(sop_meetings.c.id).where(sop_meetings.c.id == meeting_id))
            assert got_mid == meeting_id

            seg_row = conn.execute(
                select(sop_segments.c.meeting_id, sop_segments.c.segment_id, sop_segments.c.received_at)
                .where(sop_segments.c.meeting_id == meeting_id)
            ).mappings().one()
            assert seg_row['meeting_id'] == meeting_id
            assert seg_row['segment_id'] == segment_id
            assert type(seg_row['received_at']) is float
            assert abs(seg_row['received_at'] - expected_ts) < 0.001

            batch_row = conn.execute(
                select(sop_batches.c.meeting_id, sop_batches.c.batch_id)
                .where(sop_batches.c.meeting_id == meeting_id)
            ).mappings().one()
            assert batch_row['meeting_id'] == meeting_id
            assert batch_row['batch_id'] == batch_id

            task_row = conn.execute(
                select(sop_tasks.c.meeting_id, sop_tasks.c.created_at, sop_tasks.c.ready_at)
                .where(sop_tasks.c.meeting_id == meeting_id)
            ).mappings().one()
            assert task_row['meeting_id'] == meeting_id
            assert type(task_row['created_at']) is float
            assert abs(task_row['created_at'] - expected_ts) < 0.001
            assert abs(task_row['ready_at'] - expected_ts) < 0.001

        # Verify 64-bit DOUBLE precision on Risk & QA timestamp columns too.
        run_id = risk_store.record_run(
            request_id='req-ts-1',
            rule_id='rule-ts-1',
            rule_name='时标精度验证',
            flight_no='CZ3101',
            flight_date='2026-12-08',
            status='succeeded',
            http_status=200,
            created_at=expected_ts,
        )
        with sop_store.engine.connect() as conn:
            risk_ts = conn.scalar(select(risk_runs.c.created_at).where(risk_runs.c.run_id == run_id))
            assert type(risk_ts) is float
            assert abs(risk_ts - expected_ts) < 0.001

        with turn_store.engine.begin() as conn:
            conn.execute(insert(qa_sessions).values(id='sess-ts-1', position=1))
            conn.execute(
                insert(qa_turns).values(
                    session_id='sess-ts-1',
                    request_id='req-qa-ts',
                    question='时间戳精度测试',
                    position=1,
                    status='supported',
                    created_at=expected_ts,
                    deadline=expected_ts + 60.0,
                    lease_until=expected_ts + 30.0,
                    events=[['done', {'status': 'supported', 'answer': 'ok', 'sources': []}]],
                )
            )
            qa_ts_row = conn.execute(
                select(qa_turns.c.created_at, qa_turns.c.deadline, qa_turns.c.lease_until)
                .where(qa_turns.c.session_id == 'sess-ts-1')
            ).mappings().one()
            assert type(qa_ts_row['created_at']) is float
            assert abs(qa_ts_row['created_at'] - expected_ts) < 0.001
            assert abs(qa_ts_row['deadline'] - (expected_ts + 60.0)) < 0.001
            assert abs(qa_ts_row['lease_until'] - (expected_ts + 30.0)) < 0.001
    finally:
        risk_store.close()
        index_store.close()
        turn_store.close()
        sop_store.close()


# ── 3. SOP Full Lifecycle + FOR UPDATE SKIP LOCKED + Sender + sop_primary ────


def test_sop_lifecycle_skip_locked_artifacts_sender_and_primary_probe(mysql_url: str) -> None:
    store = Store(mysql_url)
    store.setup()
    settings = _sample_settings(mysql_url)
    service = SopService(store, settings, protocol='0.8.0')
    queue = Queue(service)

    try:
        mid = 'mtg-mysql-lifecycle-1'
        status, _ = service.start(
            PhaseMeetingStart(
                meeting_id=mid,
                rules=[_sample_rule('r-1')],
                meeting_info=_sample_meeting_info(),
            )
        )
        assert status == 201

        # Ingest live batch first, then final batch (live task should be absorbed).
        r1 = service.ingest(
            PhaseBatch(
                meeting_id=mid,
                phase='main',
                batch_id='b-live-1',
                is_final=False,
                segments=[
                    TranscriptSegment(segment_id='seg-1', seq=1, text='我们核对今天广州飞北京油量。', speaker_id='cap'),
                ],
            )
        )
        assert r1['ack'] == 'accepted'

        r2 = service.ingest(
            PhaseBatch(
                meeting_id=mid,
                phase='main',
                batch_id='b-final-1',
                is_final=True,
                segments=[
                    TranscriptSegment(segment_id='seg-2', seq=2, text='放行油量和天津备降场均已确认。', speaker_id='cap'),
                ],
            )
        )
        assert r2['ack'] == 'accepted'
        assert r2['is_final'] is True

        assert mid in queue.candidates(limit=16)
        delay = queue.next_wakeup_delay(1.0)
        assert isinstance(delay, float) and 0.0 < delay <= 1.0

        # Dual-transaction FOR UPDATE SKIP LOCKED verification on Queue.claim():
        # Hold an exclusive row lock on the meeting in tx A; tx B's claim must return None immediately.
        with store.engine.begin() as conn_a:
            locked = store.meeting(conn_a, mid, for_update=True, skip_locked=False)
            assert locked is not None and locked['id'] == mid
            t0 = monotonic()
            skipped = queue.claim(mid)
            elapsed = monotonic() - t0
            assert skipped is None
            assert elapsed < 2.0, f'Queue.claim blocked instead of skipping locked row ({elapsed:.2f}s)'

        # Once tx A commits and releases the lock, Queue.claim() succeeds.
        claim = queue.claim(mid)
        assert claim is not None
        assert claim['kind'] == 'main_final_review'
        assert claim['status'] == 'running'

        # While task is running with an active lease, a second claim returns None.
        assert queue.claim(mid) is None

        # Verify TaskRuntime.memo + Store.save_artifact + Store.renew + Store.reserve_call.
        store.renew(claim, 120)
        assert store.reserve_call(claim, 500, 10, None) is None

        slots = ModelSlots(store, settings)
        runtime = TaskRuntime(store, claim, slots, lambda *a, **kw: None)
        compute_calls = {'n': 0}

        def compute_step():
            compute_calls['n'] += 1
            return {'rule_id': 'r-1', 'covered': True, 'note': '油量已核对'}

        val1 = runtime.memo('step-check-r1', compute_step)
        val2 = runtime.memo('step-check-r1', compute_step)
        assert val1 == val2 == {'rule_id': 'r-1', 'covered': True, 'note': '油量已核对'}
        assert compute_calls['n'] == 1

        direct_saved = store.save_artifact(claim, 'direct-key-1', {'ok': True})
        assert direct_saved == {'ok': True}
        # Re-read from a fresh Store (bypassing in-memory cache) to prove MySQL persistence.
        fresh_store = Store(mysql_url)
        try:
            assert fresh_store.artifact(claim, 'direct-key-1') == {'ok': True}
        finally:
            fresh_store.close()

        # Complete task -> publishes V0.8 outbox event and automatically queues minutes_generate.
        queue.complete(
            claim,
            {
                'covered_rule_count': 1,
                'total_rule_count': 1,
                'omitted_rule_ids': [],
                'rules': [{'id': 'r-1', 'status': 'covered'}],
            },
        )
        bg_before = backlog(store)
        assert bg_before['pending'] == 1
        assert bg_before['confirmed'] == 0
        assert isinstance(bg_before['oldest_unconfirmed_seconds'], float)

        # Verify Sender.claim() with dual-transaction FOR UPDATE SKIP LOCKED + delivery.
        delivered_events: list[dict] = []

        def mock_receiver(request: httpx.Request) -> httpx.Response:
            delivered_events.append(request.read())
            return httpx.Response(204)

        with httpx.Client(transport=httpx.MockTransport(mock_receiver)) as http:
            sender = Sender(store, http, 'https://receiver.test/sop-results', 'receiver-token')

            with store.engine.begin() as conn_b:
                locked_outbox = conn_b.execute(
                    select(sop_outbox.c.id).where(sop_outbox.c.meeting_id == mid).with_for_update()
                ).scalar_one()
                assert locked_outbox
                t0 = monotonic()
                skipped_send = sender.claim()
                elapsed = monotonic() - t0
                assert skipped_send is None
                assert elapsed < 2.0, f'Sender.claim blocked instead of skipping locked outbox ({elapsed:.2f}s)'

            claimed_event = sender.claim()
            assert claimed_event is not None
            event_body, lease, attempt = claimed_event
            assert event_body['event_type'] == 'main.final'
            assert event_body['task']['meeting_id'] == mid
            assert attempt == 1

            sender._deliver(event_body, lease, attempt)
            assert len(delivered_events) == 1

        bg_after = backlog(store)
        assert bg_after['confirmed'] == 1
        assert bg_after['pending'] == 0

        # Verify sop_primary.create_app 0.7/0.8 protocol probe query against real MySQL JSON column.
        with store.engine.begin() as conn:
            conn.execute(
                insert(sop_meetings),
                [
                    {
                        'id': 'mtg-v07-implicit',
                        'snapshot_id': 'snap-v07-a',
                        'rules': [],
                        'state': {'main': {'received': 0}},
                    },
                    {
                        'id': 'mtg-v07-explicit',
                        'snapshot_id': 'snap-v07-b',
                        'rules': [],
                        'state': {'protocol': '0.7.0', 'main': {'received': 0}},
                    },
                ],
            )
            protocol_col = sop_meetings.c.state['protocol'].as_string()
            legacy_ids = frozenset(
                conn.scalars(
                    select(sop_meetings.c.id).where(protocol_col.is_(None) | (protocol_col == '0.7.0'))
                )
            )
        assert legacy_ids == frozenset({'mtg-v07-implicit', 'mtg-v07-explicit'})
        assert mid not in legacy_ids

        # End-to-end call to sop_primary.create_app must succeed cleanly on MySQL.
        app = sop_primary.create_app(settings)
        assert app is not None
    finally:
        store.close()


# ── 4. QA Full Lifecycle: FAQ Sync, Document/Index, Lexical Fallback & Turns ─


def test_qa_full_lifecycle_faq_document_index_and_turns(mysql_url: str) -> None:
    turn_store = TurnStore(mysql_url)
    index_store = IndexStore(mysql_url)
    try:
        turn_store.initialize()
        assert turn_store.ensure_fresh_faq_ready() is True
        index_store.initialize()

        # 4.1 FAQ sync_batch: create -> enable -> update (no RETURNING) -> disable -> re-enable
        # Run across multiple publishes to exercise _apply_faq, _publish_faq, _collect_snapshots, and current_faq.
        faq_apply = lambda conn, item: sync_faq_item(conn, item, publish=False)

        r_batch1 = turn_store.sync_batch(
            [
                {
                    'faq_id': 'faq-fuel',
                    'version': 'v1',
                    'operation': 'create',
                    'question': '航前最低燃油如何确认？',
                    'answer': '按放行单确认。',
                    'category': '运行标准',
                    'keywords': ['燃油', '放行'],
                },
                {'faq_id': 'faq-fuel', 'version': 'v2', 'operation': 'enable'},
                {
                    'faq_id': 'faq-ice',
                    'version': 'v1',
                    'operation': 'create',
                    'question': '除冰液保持时间怎么查？',
                    'answer': '查阅除冰手册。',
                },
                {'faq_id': 'faq-ice', 'version': 'v2', 'operation': 'enable'},
            ],
            faq_apply,
        )
        assert [r['result'] for r in r_batch1] == ['ok', 'ok', 'ok', 'ok']
        etag_1, rev_1 = turn_store.faq_head()
        assert etag_1 is not None and etag_1.startswith('push:') and rev_1 >= 2
        assert {item['faq_id'] for item in turn_store.current_faq()} == {'faq-fuel', 'faq-ice'}

        # Update enabled FAQ (exercises UPDATE + SELECT enabled without RETURNING) + disable another.
        r_batch2 = turn_store.sync_batch(
            [
                {
                    'faq_id': 'faq-fuel',
                    'version': 'v3',
                    'operation': 'update',
                    'question': '航前最低燃油如何确认？',
                    'answer': '按最新签派放行单与备降油量复核。',
                    'category': '运行标准',
                    'keywords': ['燃油', '备降'],
                },
                {'faq_id': 'faq-ice', 'version': 'v3', 'operation': 'disable'},
            ],
            faq_apply,
        )
        assert [r['result'] for r in r_batch2] == ['ok', 'ok']
        cur = turn_store.current_faq()
        assert len(cur) == 1
        assert cur[0]['faq_id'] == 'faq-fuel'
        assert cur[0]['answer'] == '按最新签派放行单与备降油量复核。'

        # Re-enable faq-ice -> triggers a 3rd publish and _collect_snapshots cleanup of unused old snapshots.
        r_batch3 = turn_store.sync_batch(
            [{'faq_id': 'faq-ice', 'version': 'v4', 'operation': 'enable'}],
            faq_apply,
        )
        assert r_batch3[0]['result'] == 'ok'
        assert {item['faq_id'] for item in turn_store.current_faq()} == {'faq-fuel', 'faq-ice'}

        with turn_store.engine.connect() as conn:
            snap_count = conn.scalar(select(func.count()).select_from(faq_snapshots))
            # Current snapshot + immediately previous snapshot are retained; earlier unused ones are collected.
            assert snap_count <= 2

        # 4.2 Document sync_batch (create / same-URL rename / enable) -> claim -> _stage_chunks -> finish
        doc_apply = lambda conn, item: index_store.sync_item_in_tx(conn, item)
        doc_receipts = index_store.sync_batch(
            [
                {
                    'document_id': 'doc-ops-1',
                    'version': 'v1',
                    'operation': 'create',
                    'file_name': 'ops_manual_old.pdf',
                    'file_url': 'https://files.example.internal/manuals/ops_v1.pdf',
                    'category': '运行手册',
                },
                {
                    'document_id': 'doc-ops-1',
                    'version': 'v2',
                    'operation': 'update',
                    'file_name': '运行手册正式版.pdf',
                    'file_url': 'https://files.example.internal/manuals/ops_v1.pdf',
                    'category': '运行规范',
                },
                {'document_id': 'doc-ops-1', 'version': 'v3', 'operation': 'enable'},
            ],
            doc_apply,
        )
        assert [r['result'] for r in doc_receipts] == ['ok', 'ok', 'ok']

        idx_claim = index_store.claim(60)
        assert idx_claim is not None
        assert idx_claim['document_id'] == 'doc-ops-1'
        assert idx_claim['version'] == 1
        assert idx_claim['display_name'] == '运行手册正式版.pdf'

        # Verify processing outbox notice can be claimed & finished.
        notice = index_store.claim_notice(30)
        assert notice is not None and notice['status'] == 'processing'
        assert index_store.finish_notice(notice, delivered=True) == 1

        # Build two CJK chunks: 500 CJK chars (~1500 UTF-8 bytes) and 1050 CJK chars (~3150 UTF-8 bytes).
        quote_500 = '燃油应急处置规范：' + ('航' * (500 - 9))
        quote_1050 = '严寒结冰除冰程序：' + ('冰' * (1050 - 9))
        assert len(quote_500) == 500 and len(quote_500.encode('utf-8')) == 1500
        assert len(quote_1050) == 1050 and len(quote_1050.encode('utf-8')) == 3150

        records = [
            {
                'quote': quote_500,
                'locator': {'section': '第3章 燃油', 'clause': '3.1.2'},
                'terms': ' 燃油应急 航前 alpha beta ',
                'embedding': [0.5, 0.5],
            },
            {
                'quote': quote_1050,
                'locator': {'section': '第5章 防冰', 'clause': '5.4.1'},
                'terms': ' 结冰处置 除冰 ',
                'embedding': [0.1, 0.9],
            },
        ]
        assert index_store.finish(
            idx_claim,
            records=records,
            embedding_id='emb-test-v1',
            dimensions=2,
            actual_format='pdf',
        ) is True

        # Reset stats to NULL and re-run ensure_schema() to test real MySQL CHAR_LENGTH(quote) backfill.
        with index_store.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE qa_index_versions SET chunk_count = NULL, total_chars = NULL "
                    "WHERE document_id = 'doc-ops-1' AND version = 1"
                )
            )
        index_store.ensure_schema()

        with index_store.engine.connect() as conn:
            stats_row = conn.execute(
                text(
                    "SELECT chunk_count, total_chars FROM qa_index_versions "
                    "WHERE document_id = 'doc-ops-1' AND version = 1"
                )
            ).one()
            assert int(stats_row[0]) == 2
            # Must be exact character count (500 + 1050 = 1550), NOT UTF-8 byte length (4650).
            assert int(stats_row[1]) == 1550

        # Snapshot reflects renamed display_name.
        snap = index_store.snapshot()
        assert snap == [['doc-ops-1', 1, '运行手册正式版.pdf']]

        # Lexical search: cached posting-list path (no whitespace) AND SQL fallback path (whitespace term).
        scope_pairs = [('doc-ops-1', 1)]
        cached_hits = index_store.lexical(scope_pairs, ['燃油应急'], 5, query_text='燃油应急')
        assert len(cached_hits) == 1 and cached_hits[0]['position'] == 0

        fallback_hits = index_store.lexical(scope_pairs, ['alpha beta'], 5, query_text='alpha beta')
        assert len(fallback_hits) == 1 and fallback_hits[0]['position'] == 0

        # 4.3 Turn full lifecycle: submit (LOCK IN SHARE MODE + scope_query + _store_inputs) -> claim -> progress -> renew -> finish -> events
        sid = 'sess-mysql-qa-1'
        rid = 'req-mysql-qa-1'
        assert (
            turn_store.submit(
                sid,
                rid,
                '燃油应急怎么处理？',
                None,
                60.0,
                _timeout_frame,
                scope_query=index_store.snapshot_query,
            )
            is None
        )
        # Idempotent retry & conflict & busy checks.
        assert (
            turn_store.submit(
                sid,
                rid,
                '燃油应急怎么处理？',
                None,
                60.0,
                _timeout_frame,
                scope_query=index_store.snapshot_query,
            )
            is None
        )
        assert (
            turn_store.submit(
                sid,
                rid,
                '不一样的问题',
                None,
                60.0,
                _timeout_frame,
                scope_query=index_store.snapshot_query,
            )
            == 'REQUEST_ID_CONFLICT'
        )
        assert (
            turn_store.submit(
                sid,
                'req-mysql-qa-2',
                '并发问题',
                None,
                60.0,
                _timeout_frame,
                scope_query=index_store.snapshot_query,
            )
            == 'CONVERSATION_BUSY'
        )

        # Verify _store_inputs wrote a deduplicated snapshot into qa_index_snapshots.
        with turn_store.engine.connect() as conn:
            assert conn.scalar(select(func.count()).select_from(index_snapshots)) == 1

        # Verify FOR UPDATE SKIP LOCKED on TurnStore.claim().
        with turn_store.engine.begin() as conn_lock:
            conn_lock.execute(
                select(qa_turns.c.request_id)
                .where(qa_turns.c.session_id == sid, qa_turns.c.request_id == rid)
                .with_for_update()
            ).one()
            t0 = monotonic()
            assert turn_store.claim(30.0, _timeout_frame) is None
            assert monotonic() - t0 < 2.0

        turn_claim = turn_store.claim(30.0, _timeout_frame)
        assert turn_claim is not None
        assert turn_claim['session_id'] == sid and turn_claim['request_id'] == rid
        assert turn_claim['inputs'] == {'scope': [['doc-ops-1', 1, '运行手册正式版.pdf']]}

        turn_store.progress(turn_claim, 'retrieving')
        turn_store.renew(turn_claim, 45.0)
        faqs_pinned, history = turn_store.inputs(turn_claim, 5)
        assert len(faqs_pinned) == 2
        assert history == []

        turn_store.finish(
            turn_claim,
            [
                (
                    'done',
                    {
                        'request_id': rid,
                        'status': 'supported',
                        'answer': '按运行手册第3章执行燃油应急处置。',
                        'sources': [{'type': 'document', 'document_id': 'doc-ops-1', 'version': 'v1'}],
                    },
                )
            ],
        )

        # events() executes SELECT ..., UNIX_TIMESTAMP(NOW(6)) on MySQL.
        evs = turn_store.events(sid, rid, _timeout_frame)
        assert evs[0] == ('progress', {'stage': 'faq_match'})
        assert ('progress', {'stage': 'retrieving'}) in evs
        assert evs[-1][0] == 'done'
        assert evs[-1][1]['status'] == 'supported'
    finally:
        index_store.close()
        turn_store.close()


# ── 5. Risk Run Ledger (record_run, record_runs_batch, prune_old_runs) ───────


def test_risk_store_record_batch_and_prune(mysql_url: str) -> None:
    normalized = normalize_database_url(mysql_url)
    base_engine = create_engine(normalized, **server_engine_kwargs(normalized, pool_size=2, max_overflow=2))
    risk_store = RiskRunStore(base_engine, dedicated_pool=True)
    try:
        risk_store.setup()
        now_ts = time()

        r_single = risk_store.record_run(
            request_id='req-risk-single',
            rule_id='rule-weather',
            rule_name='雷雨绕飞组合风险',
            flight_no='CZ3101',
            flight_date='2026-12-08',
            status='succeeded',
            http_status=200,
            processing_duration_ms=850,
            request_payload={'rule': {'combination_logic': 'AND'}, 'factors': [{'id': 'f1'}]},
            response_payload={'briefing_points': [{'text': '关注雷暴'}], 'references': []},
            created_at=now_ts - 10.0,
        )

        r_batch = risk_store.record_runs_batch(
            [
                {
                    'request_id': 'req-risk-old-1',
                    'rule_id': 'rule-weather',
                    'rule_name': '过期记录1',
                    'flight_no': 'CZ3102',
                    'flight_date': '2026-11-01',
                    'status': 'succeeded',
                    'http_status': 200,
                    'created_at': now_ts - 40 * 86_400.0,
                },
                {
                    'request_id': 'req-risk-old-2',
                    'rule_id': 'rule-weather',
                    'rule_name': '过期记录2',
                    'flight_no': 'CZ3103',
                    'flight_date': '2026-11-02',
                    'status': 'failed',
                    'http_status': 502,
                    'error_code': 'UPSTREAM_TIMEOUT',
                    'retryable': True,
                    'created_at': now_ts - 35 * 86_400.0,
                },
                {
                    'request_id': 'req-risk-mid',
                    'rule_id': 'rule-weather',
                    'rule_name': '次新记录',
                    'flight_no': 'CZ3104',
                    'flight_date': '2026-12-07',
                    'status': 'succeeded',
                    'http_status': 200,
                    'created_at': now_ts - 100.0,
                },
                {
                    'request_id': 'req-risk-newest',
                    'rule_id': 'rule-weather',
                    'rule_name': '最新记录',
                    'flight_no': 'CZ3105',
                    'flight_date': '2026-12-08',
                    'status': 'succeeded',
                    'http_status': 200,
                    'created_at': now_ts - 1.0,
                },
            ]
        )
        assert len(r_batch) == 4

        # Retention 30 days deletes 2 expired rows, then max_rows=2 deletes the 3rd-newest ('req-risk-mid').
        deleted = risk_store.prune_old_runs(retention_days=30, max_rows=2, batch_size=2)
        assert deleted == 3

        with base_engine.connect() as conn:
            remaining_ids = set(conn.scalars(select(risk_runs.c.run_id)).all())
        assert remaining_ids == {r_single, r_batch[-1]}
    finally:
        risk_store.close()
        base_engine.dispose()


# ── 6. Test Console DatabaseReader Full API & MySQL READ ONLY Defense ────────


def test_console_database_reader_full_api_and_readonly_defense(mysql_url: str) -> None:
    _setup_all_stores(mysql_url)

    sop_store = Store(mysql_url)
    turn_store = TurnStore(mysql_url)
    index_store = IndexStore(mysql_url)
    risk_store = RiskRunStore(sop_store.engine)
    reader = DatabaseReader(mysql_url)

    try:
        assert reader._dialect == 'mysql'
        assert reader._is_sqlite is False

        # 6.1 Health check
        assert reader.check_health() == {'ok': True, 'detail': 'ok'}

        # 6.2 Read-only defense: INSERT and DELETE must be rejected by MySQL READ ONLY session.
        with pytest.raises(SQLAlchemyError):
            with reader._engine.begin() as ro_conn:
                ro_conn.execute(
                    insert(sop_meetings).values(id='ro-should-fail', snapshot_id='s', rules=[], state={})
                )

        # Seed a row via writable engine, then verify DELETE through read-only engine also fails.
        with sop_store.engine.begin() as rw_conn:
            rw_conn.execute(
                insert(qa_sessions).values(id='ro-delete-target', position=0)
            )
        with pytest.raises(SQLAlchemyError):
            with reader._engine.begin() as ro_conn:
                ro_conn.execute(text("DELETE FROM qa_sessions WHERE id = 'ro-delete-target'"))
        with sop_store.engine.begin() as rw_conn:
            rw_conn.execute(text("DELETE FROM qa_sessions WHERE id = 'ro-delete-target'"))

        # 6.3 Seed Documents + Chunks (500 CJK chars vs 1050 CJK chars) & verify list_documents / list_chunks.
        index_store.sync_batch(
            [
                {
                    'document_id': 'doc-console',
                    'version': 'v1',
                    'operation': 'create',
                    'file_name': '极地航路手册.pdf',
                    'file_url': 'https://files.example.internal/polar.pdf',
                    'category': '特殊运行',
                },
                {'document_id': 'doc-console', 'version': 'v2', 'operation': 'enable'},
            ],
            lambda conn, item: index_store.sync_item_in_tx(conn, item),
        )
        c_claim = index_store.claim(60)
        assert c_claim is not None

        chunk0_quote = '极地航路通信要求：' + ('通' * (500 - 9))
        chunk1_quote = '高原机场备降要求：' + ('高' * (1050 - 9))
        assert len(chunk0_quote) == 500 and len(chunk0_quote.encode('utf-8')) == 1500
        assert len(chunk1_quote) == 1050 and len(chunk1_quote.encode('utf-8')) == 3150

        assert index_store.finish(
            c_claim,
            records=[
                {
                    'quote': chunk0_quote,
                    'locator': {'section': 'sec-polar-alpha', 'clause': '2.1.1'},
                    'terms': ' 极地航路 通信 ',
                },
                {
                    'quote': chunk1_quote,
                    'locator': {'section': 'sec-plateau-beta 高原专项章节', 'clause': '7.8.9'},
                    'terms': ' 高原机场 备降 ',
                },
            ],
            actual_format='pdf',
        ) is True

        docs_res = reader.list_documents()
        assert docs_res['connected'] is True
        assert len(docs_res['documents']) == 1
        doc_item = docs_res['documents'][0]
        assert doc_item['document_id'] == 'doc-console'
        assert doc_item['chunk_count'] == 2
        assert doc_item['max_chunk_chars'] == 1050
        # 500 CJK chars (~1500 bytes) must NOT count as over_1000; only 1050 CJK chars counts.
        assert doc_item['over_1000'] == 1

        # list_chunks: unfiltered + keyword `q` hitting quote, locator, and CONCAT chunk_id paths.
        all_chunks = reader.list_chunks('doc-console', 'v1')
        assert all_chunks is not None and all_chunks['connected'] is True
        assert all_chunks['total'] == 2 and all_chunks['filtered_total'] == 2
        assert all_chunks['max_chars'] == 1050 and all_chunks['over_1000'] == 1

        by_quote = reader.list_chunks('doc-console', 'v1', q='极地航路')
        assert by_quote['connected'] is True and by_quote['filtered_total'] == 1
        assert by_quote['items'][0]['position'] == 0

        by_locator = reader.list_chunks('doc-console', 'v1', q='sec-plateau-beta')
        assert by_locator['connected'] is True and by_locator['filtered_total'] == 1
        assert by_locator['items'][0]['position'] == 1

        by_cjk_locator = reader.list_chunks('doc-console', 'v1', q='高原专项章节')
        assert by_cjk_locator['connected'] is True and by_cjk_locator['filtered_total'] == 1
        assert by_cjk_locator['items'][0]['position'] == 1

        by_chunk_id = reader.list_chunks('doc-console', 'v1', q='doc-console/v1/2')
        assert by_chunk_id['connected'] is True and by_chunk_id['filtered_total'] == 1
        assert by_chunk_id['items'][0]['chunk_id'] == 'doc-console/v1/2'
        assert by_chunk_id['items'][0]['position'] == 1

        # 6.4 Seed FAQs & verify list_faqs
        turn_store.sync_batch(
            [
                {
                    'faq_id': 'faq-console-1',
                    'version': 'v1',
                    'operation': 'create',
                    'question': '如何查询签派放行？',
                    'answer': '在航前系统查阅。',
                    'category': '签派',
                    'keywords': ['签派'],
                },
                {'faq_id': 'faq-console-1', 'version': 'v2', 'operation': 'enable'},
            ],
            lambda conn, item: sync_faq_item(conn, item, publish=False),
        )
        faqs_res = reader.list_faqs()
        assert faqs_res['connected'] is True and faqs_res['total'] == 1
        assert faqs_res['items'][0]['faq_id'] == 'faq-console-1'
        assert faqs_res['items'][0]['enabled'] is True

        # 6.5 Seed SOP meetings (normal coverage, JSON null fields, SQL NULL / empty JSON object)
        base_ts = 1796732400.0
        with sop_store.engine.begin() as conn:
            conn.execute(
                insert(sop_meetings),
                [
                    {
                        'id': 'mtg-cov-normal',
                        'snapshot_id': 'snap-1',
                        'rules': [_sample_rule().model_dump(mode='json')],
                        'state': {'protocol': '0.8.0', 'meeting_info': {'flight_no': 'CZ3101', 'flight_date': '2026-12-08'}},
                    },
                    {
                        'id': 'mtg-cov-json-null',
                        'snapshot_id': 'snap-2',
                        'rules': [],
                        'state': {'protocol': '0.8.0', 'meeting_info': {'flight_no': 'CZ3102'}},
                    },
                    {
                        'id': 'mtg-cov-empty',
                        'snapshot_id': 'snap-3',
                        'rules': [],
                        'state': {'protocol': '0.8.0', 'meeting_info': {'flight_no': 'CZ3103'}},
                    },
                ],
            )
            conn.execute(
                insert(sop_segments).values(
                    meeting_id='mtg-cov-normal',
                    phase='main',
                    seq=1,
                    segment_id='seg-c-1',
                    received_at=base_ts + 1.0,
                    body={'segment_id': 'seg-c-1', 'seq': 1, 'text': '确认油量'},
                )
            )
            conn.execute(
                insert(sop_tasks),
                [
                    {
                        'id': 't-normal-main',
                        'meeting_id': 'mtg-cov-normal',
                        'position': 1,
                        'kind': 'main_final_review',
                        'phase': 'main',
                        'phase_final': 1,
                        'target': 1,
                        'status': 'succeeded',
                        'ready_at': base_ts + 2.0,
                        'created_at': base_ts + 2.0,
                        'started_at': base_ts + 3.0,
                        'ended_at': base_ts + 5.5,
                        'result': {'covered_rule_count': 3, 'total_rule_count': 5},
                    },
                    {
                        'id': 't-normal-min',
                        'meeting_id': 'mtg-cov-normal',
                        'position': 2,
                        'kind': 'minutes_generate',
                        'phase': 'final',
                        'phase_final': 1,
                        'target': 1,
                        'status': 'succeeded',
                        'ready_at': base_ts + 6.0,
                        'created_at': base_ts + 6.0,
                        'started_at': base_ts + 6.5,
                        'ended_at': base_ts + 9.0,
                        'result': {'final_sop_coverage': {'covered_rule_count': 4, 'total_rule_count': 5}},
                    },
                    {
                        'id': 't-json-null-min',
                        'meeting_id': 'mtg-cov-json-null',
                        'position': 1,
                        'kind': 'minutes_generate',
                        'phase': 'final',
                        'phase_final': 1,
                        'target': 1,
                        'status': 'succeeded',
                        'ready_at': base_ts + 1.0,
                        'created_at': base_ts + 1.0,
                        'started_at': base_ts + 1.0,
                        'ended_at': base_ts + 2.0,
                        # Explicit JSON null values must yield NULL (not 'null' string) and set has_result_obj=1.
                        'result': {
                            'final_sop_coverage': {'covered_rule_count': None, 'total_rule_count': None},
                            'summary': '纪要已生成但无覆盖数',
                        },
                    },
                    {
                        'id': 't-empty-main',
                        'meeting_id': 'mtg-cov-empty',
                        'position': 1,
                        'kind': 'main_final_review',
                        'phase': 'main',
                        'phase_final': 1,
                        'target': 1,
                        'status': 'succeeded',
                        'ready_at': base_ts,
                        'created_at': base_ts,
                        'started_at': None,
                        'ended_at': None,
                        'result': {},
                    },
                ],
            )

        sop_list = reader.list_sop_meetings(limit=50)
        assert sop_list['connected'] is True
        by_mid = {item['meeting_id']: item for item in sop_list['items']}
        assert set(by_mid) == {'mtg-cov-normal', 'mtg-cov-json-null', 'mtg-cov-empty'}
        assert by_mid['mtg-cov-normal']['main_cov'] == '3/5'
        assert by_mid['mtg-cov-normal']['final_cov'] == '4/5'
        assert by_mid['mtg-cov-normal']['main_ms'] == 2500
        assert by_mid['mtg-cov-normal']['minutes_ms'] == 2500
        assert by_mid['mtg-cov-normal']['updated_at'] is not None
        assert by_mid['mtg-cov-normal']['has_minutes'] is True
        # JSON null coverage fields -> final_cov is None, has_result_obj=1 -> has_minutes=True, zero crash.
        assert by_mid['mtg-cov-json-null']['final_cov'] is None
        assert by_mid['mtg-cov-json-null']['has_minutes'] is True
        assert by_mid['mtg-cov-empty']['main_cov'] is None
        assert by_mid['mtg-cov-empty']['has_minutes'] is False

        sop_detail = reader.get_sop_meeting_detail('mtg-cov-normal')
        assert sop_detail is not None
        assert sop_detail['meeting_id'] == 'mtg-cov-normal'
        assert len(sop_detail['main_segments']) == 1
        assert sop_detail['tasks']['minutes_generate']['result']['final_sop_coverage']['covered_rule_count'] == 4

        # 6.6 Seed QA sessions (normal multi-turn, empty events=[] edge case, JSON null status/sources)
        with turn_store.engine.begin() as conn:
            conn.execute(
                insert(qa_sessions),
                [
                    {'id': 'qa-sess-normal', 'position': 2},
                    {'id': 'qa-sess-empty-events', 'position': 1},
                    {'id': 'qa-sess-json-null', 'position': 1},
                ],
            )
            conn.execute(
                insert(qa_turns),
                [
                    {
                        'session_id': 'qa-sess-normal',
                        'request_id': 'r-1',
                        'question': '第一问：油量要求？',
                        'position': 1,
                        'status': 'supported',
                        'created_at': base_ts + 10.0,
                        'deadline': base_ts + 70.0,
                        'events': [
                            ['progress', {'stage': 'faq_match'}],
                            ['done', {'status': 'supported', 'answer': '答1', 'sources': [{'type': 'faq'}]}],
                        ],
                    },
                    {
                        'session_id': 'qa-sess-normal',
                        'request_id': 'r-2',
                        'question': '第二问：备降场要求？',
                        'position': 2,
                        'status': 'partially_supported',
                        'created_at': base_ts + 20.0,
                        'deadline': base_ts + 80.0,
                        'events': [
                            ['progress', {'stage': 'retrieving'}],
                            [
                                'done',
                                {
                                    'status': 'partially_supported',
                                    'answer': '答2',
                                    'sources': [{'type': 'document'}, {'type': 'faq'}],
                                },
                            ],
                        ],
                    },
                    {
                        'session_id': 'qa-sess-empty-events',
                        'request_id': 'r-empty',
                        'question': '空事件数组边界测试',
                        'position': 1,
                        'status': None,
                        'created_at': base_ts + 15.0,
                        'deadline': base_ts + 75.0,
                        # Empty JSON array must NOT trigger MySQL Error 3143 or 1690 (UNSIGNED 0 - 1)!
                        'events': [],
                    },
                    {
                        'session_id': 'qa-sess-json-null',
                        'request_id': 'r-null',
                        'question': 'JSON null 状态与来源边界测试',
                        'position': 1,
                        'status': 'failed',
                        'created_at': base_ts + 12.0,
                        'deadline': base_ts + 72.0,
                        'events': [['done', {'status': None, 'sources': None}]],
                    },
                ],
            )

        qa_list = reader.list_qa_sessions(limit=50)
        assert qa_list['connected'] is True
        by_sid = {item['session_id']: item for item in qa_list['items']}
        assert set(by_sid) == {'qa-sess-normal', 'qa-sess-empty-events', 'qa-sess-json-null'}
        assert by_sid['qa-sess-normal']['turn_count'] == 2
        assert by_sid['qa-sess-normal']['status'] == 'partially_supported'
        assert by_sid['qa-sess-normal']['source_count'] == 3
        assert by_sid['qa-sess-empty-events']['status'] == 'pending'
        assert by_sid['qa-sess-empty-events']['source_count'] == 0
        assert by_sid['qa-sess-json-null']['status'] == 'failed'
        assert by_sid['qa-sess-json-null']['source_count'] == 0

        qa_detail = reader.get_qa_session_detail('qa-sess-normal')
        assert qa_detail is not None
        assert len(qa_detail['turns']) == 2
        assert qa_detail['turns'][1]['status'] == 'partially_supported'

        # 6.7 Seed Risk runs & verify list_risk_runs + get_risk_run_detail
        run_ok = risk_store.record_run(
            request_id='req-c-risk-1',
            rule_id='rule-c-1',
            rule_name='低能见度起飞风险',
            flight_no='CZ3101',
            flight_date='2026-12-08',
            status='succeeded',
            http_status=200,
            processing_duration_ms=420,
            request_payload={
                'rule': {'combination_logic': 'AND'},
                'factors': [{'name': 'RVR'}, {'name': '侧风'}],
            },
            response_payload={
                'briefing_points': [{'p': 1}, {'p': 2}, {'p': 3}],
                'references': [{'doc': 'A'}],
            },
            created_at=base_ts + 30.0,
        )
        run_null = risk_store.record_run(
            request_id='req-c-risk-2',
            rule_id='rule-c-2',
            rule_name='空响应边界风险',
            flight_no='CZ3109',
            flight_date='2026-12-08',
            status='failed',
            http_status=500,
            error_code='MODEL_ERROR',
            retryable=True,
            request_payload={'rule': {'combination_logic': None}, 'factors': None},
            response_payload=None,
            created_at=base_ts + 25.0,
        )

        risk_list = reader.list_risk_runs(limit=50)
        assert risk_list['connected'] is True
        by_rid = {item['run_id']: item for item in risk_list['items']}
        assert by_rid[run_ok]['combination_logic'] == 'AND'
        assert by_rid[run_ok]['factor_count'] == 2
        assert by_rid[run_ok]['point_count'] == 3
        assert by_rid[run_ok]['reference_count'] == 1
        assert by_rid[run_null]['combination_logic'] is None
        assert by_rid[run_null]['factor_count'] == 0
        assert by_rid[run_null]['point_count'] == 0
        assert by_rid[run_null]['reference_count'] == 0

        risk_detail = reader.get_risk_run_detail(run_ok)
        assert risk_detail is not None and risk_detail['run_id'] == run_ok
        assert risk_detail['request_payload']['rule']['combination_logic'] == 'AND'

        # 6.8 count_history
        counts = reader.count_history()
        assert counts == {'sop': 3, 'qa': 3, 'risk': 2, 'connected': True}
        filtered_counts = reader.count_history(
            exclude_sop_ids={'mtg-cov-empty'},
            exclude_qa_ids={'qa-sess-empty-events'},
            exclude_risk_ids={run_null},
        )
        assert filtered_counts == {'sop': 2, 'qa': 2, 'risk': 1, 'connected': True}
    finally:
        reader.close()
        risk_store.close()
        index_store.close()
        turn_store.close()
        sop_store.close()


# ── 7. tools/prune_test_history.py Dry-Run & --apply on Real MySQL 8.0 ───────


def test_prune_test_history_dry_run_and_apply_on_mysql(mysql_url: str, capsys) -> None:
    _setup_all_stores(mysql_url)

    sop_store = Store(mysql_url)
    turn_store = TurnStore(mysql_url)
    index_store = IndexStore(mysql_url)
    risk_store = RiskRunStore(sop_store.engine)
    try:
        base_ts = 1796730000.0

        # Seed QA knowledge base (FAQ + Document/Version/Chunks) that prune MUST NEVER touch.
        turn_store.sync_batch(
            [
                {
                    'faq_id': 'faq-keep-forever',
                    'version': 'v1',
                    'operation': 'create',
                    'question': '知识库保留测试',
                    'answer': '不得被历史清理删除',
                },
                {'faq_id': 'faq-keep-forever', 'version': 'v2', 'operation': 'enable'},
            ],
            lambda conn, item: sync_faq_item(conn, item, publish=False),
        )
        index_store.sync_batch(
            [
                {
                    'document_id': 'doc-keep-forever',
                    'version': 'v1',
                    'operation': 'create',
                    'file_name': 'keep.pdf',
                    'file_url': 'https://files.example.internal/keep.pdf',
                    'category': '保留',
                },
                {'document_id': 'doc-keep-forever', 'version': 'v2', 'operation': 'enable'},
            ],
            lambda conn, item: index_store.sync_item_in_tx(conn, item),
        )
        ic = index_store.claim(60)
        assert ic is not None
        assert index_store.finish(
            ic,
            records=[{'quote': '保留文档内容', 'locator': {'page': 1}, 'terms': ' 保留 文档 '}],
            actual_format='pdf',
        ) is True

        # Seed 4 SOP meetings with full FK child rows (segments, batches, tasks, artifacts, attempts, outbox):
        # - mtg-active: oldest, but has status='running' -> must be protected!
        # - mtg-old-1, mtg-old-2: succeeded -> should be pruned when sop_keep=1
        # - mtg-newest: succeeded -> kept by sop_keep=1
        sop_specs = [
            ('mtg-active', base_ts + 10.0, 'running'),
            ('mtg-old-1', base_ts + 20.0, 'succeeded'),
            ('mtg-old-2', base_ts + 30.0, 'succeeded'),
            ('mtg-newest', base_ts + 40.0, 'succeeded'),
        ]
        with sop_store.engine.begin() as conn:
            for mid, ts, st in sop_specs:
                tid = f'task-{mid}'
                conn.execute(
                    insert(sop_meetings).values(id=mid, snapshot_id=f'snap-{mid}', rules=[], state={})
                )
                conn.execute(
                    insert(sop_segments).values(
                        meeting_id=mid, phase='main', seq=1, segment_id=f'seg-{mid}', received_at=ts, body={'text': 'hi'}
                    )
                )
                conn.execute(
                    insert(sop_batches).values(
                        meeting_id=mid, phase='main', batch_id=f'bat-{mid}', digest='0' * 64, receipt={'ok': True}
                    )
                )
                conn.execute(
                    insert(sop_tasks).values(
                        id=tid,
                        meeting_id=mid,
                        position=1,
                        kind='main_final_review',
                        phase='main',
                        phase_final=1,
                        target=1,
                        status=st,
                        ready_at=ts,
                        created_at=ts,
                        started_at=ts,
                        ended_at=None if st == 'running' else ts + 1.0,
                    )
                )
                conn.execute(insert(sop_artifacts).values(task_id=tid, work_key='wk-1', body={'cached': True}))
                conn.execute(insert(sop_attempts).values(lease=f'lease-{mid}', task_id=tid, started_at=ts))
                conn.execute(
                    insert(sop_outbox).values(
                        id=f'evt-{mid}',
                        meeting_id=mid,
                        task_id=tid,
                        event_seq=1,
                        body={'event_id': f'evt-{mid}'},
                        status='confirmed',
                        ready_at=ts,
                    )
                )

        # Seed 4 QA sessions: 1 oldest active (status=None) + 3 completed
        qa_specs = [
            ('qa-active', base_ts + 10.0, None),
            ('qa-old-1', base_ts + 20.0, 'supported'),
            ('qa-old-2', base_ts + 30.0, 'supported'),
            ('qa-newest', base_ts + 40.0, 'supported'),
        ]
        with turn_store.engine.begin() as conn:
            for sid, ts, st in qa_specs:
                conn.execute(insert(qa_sessions).values(id=sid, position=1))
                conn.execute(
                    insert(qa_turns).values(
                        session_id=sid,
                        request_id=f'req-{sid}',
                        question='测试问题',
                        position=1,
                        status=st,
                        created_at=ts,
                        deadline=ts + 60.0,
                        events=[['progress', {'stage': 'faq_match'}]],
                    )
                )

        # Seed 4 Risk runs
        risk_ids = risk_store.record_runs_batch(
            [
                {
                    'request_id': f'req-p-{i}',
                    'rule_id': 'rule-p',
                    'rule_name': f'风险{i}',
                    'flight_no': 'CZ3101',
                    'flight_date': '2026-12-08',
                    'status': 'succeeded',
                    'http_status': 200,
                    'created_at': base_ts + i * 10.0,
                }
                for i in range(1, 5)
            ]
        )

        # 7.1 Dry-run via prune_history() must plan accurately without deleting anything.
        dry_report = prune_test_history.prune_history(
            sop_store.engine, sop_keep=1, qa_keep=1, risk_keep=2, apply=False
        )
        assert dry_report['apply'] is False
        assert dry_report['sop']['before'] == 4
        assert dry_report['sop']['to_delete'] == 2
        assert dry_report['sop']['skipped_active'] == 1
        assert dry_report['sop']['deleted_rows'] == {}
        assert dry_report['qa']['before_sessions'] == 4
        assert dry_report['qa']['to_delete_sessions'] == 2
        assert dry_report['qa']['skipped_active'] == 1
        assert dry_report['risk']['before'] == 4
        assert dry_report['risk']['to_delete'] == 2

        with sop_store.engine.connect() as conn:
            assert conn.scalar(select(func.count()).select_from(sop_meetings)) == 4
            assert conn.scalar(select(func.count()).select_from(qa_sessions)) == 4
            assert conn.scalar(select(func.count()).select_from(risk_runs)) == 4

        # 7.2 Real --apply via CLI main() (exercises normalize_database_url + server_engine_kwargs).
        rc = prune_test_history.main(
            [
                '--database-url',
                mysql_url,
                '--sop-keep',
                '1',
                '--qa-keep',
                '1',
                '--risk-keep',
                '2',
                '--apply',
            ]
        )
        assert rc == 0
        capsys.readouterr()

        with sop_store.engine.connect() as conn:
            # SOP: only mtg-newest + mtg-active survive; all child tables of pruned meetings deleted cleanly.
            assert set(conn.scalars(select(sop_meetings.c.id)).all()) == {'mtg-newest', 'mtg-active'}
            assert conn.scalar(select(func.count()).select_from(sop_artifacts)) == 2
            assert conn.scalar(select(func.count()).select_from(sop_attempts)) == 2
            assert conn.scalar(select(func.count()).select_from(sop_outbox)) == 2
            assert conn.scalar(select(func.count()).select_from(sop_tasks)) == 2
            assert conn.scalar(select(func.count()).select_from(sop_segments)) == 2
            assert conn.scalar(select(func.count()).select_from(sop_batches)) == 2

            # QA: only qa-newest + qa-active survive; FAQ & document/chunk knowledge tables untouched!
            assert set(conn.scalars(select(qa_sessions.c.id)).all()) == {'qa-newest', 'qa-active'}
            assert conn.scalar(select(func.count()).select_from(qa_turns)) == 2
            assert conn.scalar(select(func.count()).select_from(faq_current)) == 1
            assert conn.scalar(select(func.count()).select_from(faq_head)) >= 1
            assert conn.scalar(select(func.count()).select_from(faq_snapshots)) >= 1
            assert conn.scalar(select(func.count()).select_from(qa_documents)) == 1
            assert conn.scalar(select(func.count()).select_from(qa_versions)) == 1
            assert conn.scalar(select(func.count()).select_from(qa_chunks)) == 1

            # Risk: only newest 2 survive.
            assert set(conn.scalars(select(risk_runs.c.run_id)).all()) == set(risk_ids[-2:])
    finally:
        risk_store.close()
        index_store.close()
        turn_store.close()
        sop_store.close()


# ── 8. MEDIUMTEXT > 64 KiB, Vectors/Embeddings, QA Timeout & API/Allinone ────


def test_mysql_mediumtext_vectors_timeout_and_http_bootstrap(mysql_url: str) -> None:
    # Verify allinone.wait_for_database accepts shorthand mysql:// URL.
    shorthand_url = mysql_url.replace('mysql+pymysql://', 'mysql://', 1)
    allinone.wait_for_database(shorthand_url, timeout_seconds=10.0)

    _setup_all_stores(mysql_url)
    index_store = IndexStore(mysql_url)
    turn_store = TurnStore(mysql_url)
    try:
        # 1) MEDIUMTEXT > 200 KiB chunk quote & terms + vector_search / vectors(yield_per=64) / set_embeddings
        index_store.sync_batch(
            [
                {
                    'document_id': 'doc-mediumtext',
                    'version': 'v1',
                    'operation': 'create',
                    'file_name': 'large.pdf',
                    'file_url': 'https://files.example.internal/large.pdf',
                    'category': '大文档',
                },
                {'document_id': 'doc-mediumtext', 'version': 'v2', 'operation': 'enable'},
            ],
            lambda conn, item: index_store.sync_item_in_tx(conn, item),
        )
        claim = index_store.claim(60)
        assert claim is not None
        big_quote = '航前大块文本' * 12000  # 72,000 CJK chars = 216,000 UTF-8 bytes (> 64 KiB TEXT limit)
        big_terms = ' 大块 ' + ('条款 ' * 25000)
        assert len(big_quote.encode('utf-8')) > 200_000
        assert len(big_terms.encode('utf-8')) > 150_000
        assert index_store.finish(
            claim,
            records=[{'quote': big_quote, 'locator': {'page': 1}, 'terms': big_terms, 'embedding': [0.8, 0.6]}],
            embedding_id='emb-v1',
            dimensions=2,
            actual_format='pdf',
        ) is True

        assert index_store.has_vectors([('doc-mediumtext', 1)], 'emb-v1') is True
        vec_hits = index_store.vector_search([('doc-mediumtext', 1)], 'emb-v1', [0.8, 0.6], 5)
        assert len(vec_hits) == 1 and len(vec_hits[0]['quote']) == len(big_quote)
        with index_store.vectors([('doc-mediumtext', 1)], 'emb-v1', 2) as streamed:
            assert len(list(streamed)) == 1
        assert index_store.embedding_backlog_count('emb-v2') == 1
        assert index_store.set_embeddings('doc-mediumtext', 1, 'emb-v1', 'emb-v2', [(0, [0.6, 0.8])]) is True
        assert index_store.embedding_backlog_count('emb-v2') == 0

        # 2) QA TurnStore.events() timeout auto-completion path via MySQL UNIX_TIMESTAMP(NOW(6))
        assert (
            turn_store.submit(
                'sess-timeout-mysql',
                'req-timeout-mysql',
                '超时自动完成测试',
                None,
                0.02,
                _timeout_frame,
                scope_query=index_store.snapshot_query,
            )
            is None
        )
        sleep(0.06)
        events = turn_store.events('sess-timeout-mysql', 'req-timeout-mysql', _timeout_frame)
        assert events[-1][0] == 'done'
        assert events[-1][1]['status'] == 'timeout'

        # 3) End-to-end FastAPI app boot (SOP + QA + Risk enabled) against real MySQL 8.0
        settings = Settings(
            _env_file=None,
            database_url=mysql_url,
            qa_database_url=mysql_url,
            service_token='it-token',
            qa_enabled=True,
            risk_interpretation_enabled=True,
        )
        app = sop_primary.create_app(settings)
        with TestClient(app) as client:
            health = client.get('/healthz')
            assert health.status_code == 200
            start_resp = client.post(
                f'{SOP_PREFIX}/meetings/start',
                headers={'Authorization': 'Bearer it-token'},
                json={
                    'meeting_id': 'mtg-http-mysql-1',
                    'rules': [_sample_rule().model_dump(mode='json')],
                    'meeting_info': _sample_meeting_info().model_dump(exclude_unset=True),
                },
            )
            assert start_resp.status_code == 201
            assert start_resp.json()['meeting_id'] == 'mtg-http-mysql-1'
    finally:
        turn_store.close()
        index_store.close()
