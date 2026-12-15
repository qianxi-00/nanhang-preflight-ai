"""Real MySQL 8.0 integration tests covering SOP, QA, Risk, Test Console, and Prune.

Activated only when ``TEST_MYSQL_URL`` is set (e.g. ``mysql+pymysql://user:pass@host:3306/db``).
When unset, every test in this module is skipped so local unit test runs remain offline-safe.
"""

from __future__ import annotations

import math
import os
from time import monotonic, sleep, time

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine, event, func, insert, inspect, select, text, update
from sqlalchemy.exc import SQLAlchemyError

from preflight_ai.app import allinone, v07_api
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
from preflight_ai.modules.qa.knowledge import Knowledge, _record as qa_record, _terms as qa_terms
from preflight_ai.modules.sop_review.v07_queue import Queue
from preflight_ai.modules.sop_review.v07_service import SopService
from preflight_ai.platform import qa_index_store
from preflight_ai.platform.config import Settings
from preflight_ai.platform.db_compat import normalize_database_url, server_engine_kwargs
from preflight_ai.platform.qa_index_store import (
    IndexStore,
    chunks as qa_chunks,
    documents as qa_documents,
    outbox as qa_index_outbox,
    postings as qa_postings,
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
    'icc_ai_sop_outbox',
    'icc_ai_sop_attempt',
    'icc_ai_sop_artifact',
    'icc_ai_sop_task',
    'icc_ai_sop_batch',
    'icc_ai_sop_segment',
    'icc_ai_sop_meeting',
    'icc_ai_qa_turn',
    'icc_ai_qa_index_snapshot',
    'icc_ai_qa_session',
    'icc_ai_qa_faq_current',
    'icc_ai_qa_faq_head',
    'icc_ai_qa_faq_snapshot',
    'icc_ai_qa_outbox',
    'icc_ai_qa_posting',
    'icc_ai_qa_chunk',
    'icc_ai_qa_version',
    'icc_ai_qa_document',
    'icc_ai_qa_sync_receipt',
    'icc_ai_qa_sync_head',
    'icc_ai_risk_run',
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

        # Verify QA runtime schema check & exact PyMySQL surrogate PK / IDX_AI_* compliance.
        check_runtime_schema(turn_store.engine, require_initialized=True)
        with sop_store.engine.connect() as conn:
            insp = inspect(conn)
            assert insp.get_pk_constraint('icc_ai_qa_sync_receipt')['constrained_columns'] == ['qa_sync_receipt_id']
            assert insp.get_pk_constraint('icc_ai_qa_sync_head')['constrained_columns'] == ['qa_sync_head_id']
            assert insp.get_pk_constraint('icc_ai_qa_outbox')['constrained_columns'] == ['qa_outbox_id']

            sop_task_indexes = {idx['name']: idx['column_names'] for idx in insp.get_indexes('icc_ai_sop_task')}
            assert sop_task_indexes['IDX_AI_SOP_TASK_HEAD'] == ['status', 'meeting_id', 'position']

            sop_outbox_indexes = {idx['name']: idx['column_names'] for idx in insp.get_indexes('icc_ai_sop_outbox')}
            assert sop_outbox_indexes['IDX_AI_SOP_OB_UNCONF'] == ['meeting_id', 'event_seq', 'status']

            qa_turn_indexes = {idx['name']: idx['column_names'] for idx in insp.get_indexes('icc_ai_qa_turn')}
            assert qa_turn_indexes['IDX_AI_QA_TURN_QUEUE'] == ['status', 'deadline', 'lease_until', 'created_at']
            assert qa_turn_indexes['IDX_AI_QA_TURN_TIME'] == ['created_at', 'session_id']
            assert 'ix_qa_turns_queue' not in qa_turn_indexes

            qa_ver_cols = {c['name'] for c in insp.get_columns('icc_ai_qa_version')}
            assert {'chunk_count', 'total_chars', 'postings_ready', 'updated_at'} <= qa_ver_cols
            qa_ver_indexes = {idx['name']: idx['column_names'] for idx in insp.get_indexes('icc_ai_qa_version')}
            assert qa_ver_indexes['IDX_AI_QA_VER_QUEUE'] == ['status', 'lease_until', 'queued_at']
            assert 'ix_qa_index_versions_queue' not in qa_ver_indexes

            qa_outbox_indexes = {idx['name']: idx['column_names'] for idx in insp.get_indexes('icc_ai_qa_outbox')}
            assert qa_outbox_indexes['IDX_AI_QA_OB_PEND'] == ['ready_at', 'lease_until']
            assert 'ix_qa_index_outbox_ready' not in qa_outbox_indexes

            risk_indexes = {idx['name']: idx['column_names'] for idx in insp.get_indexes('icc_ai_risk_run')}
            assert risk_indexes['IDX_AI_RISK_RULE_TIME'] == ['rule_id', 'created_at']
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
            got_mid = conn.scalar(select(sop_meetings.c.meeting_code).where(sop_meetings.c.meeting_code == meeting_id))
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
            conn.execute(insert(qa_sessions).values(session_code='sess-ts-1', position=1))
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
                    select(sop_outbox.c.event_code).where(sop_outbox.c.meeting_id == mid).with_for_update()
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
                        'meeting_code': 'mtg-v07-implicit',
                        'snapshot_id': 'snap-v07-a',
                        'rules': [],
                        'state': {'main': {'received': 0}},
                    },
                    {
                        'meeting_code': 'mtg-v07-explicit',
                        'snapshot_id': 'snap-v07-b',
                        'rules': [],
                        'state': {'protocol': '0.7.0', 'main': {'received': 0}},
                    },
                ],
            )
            protocol_col = sop_meetings.c.state['protocol'].as_string()
            legacy_ids = frozenset(
                conn.scalars(
                    select(sop_meetings.c.meeting_code).where(protocol_col.is_(None) | (protocol_col == '0.7.0'))
                )
            )
        assert legacy_ids == frozenset({'mtg-v07-implicit', 'mtg-v07-explicit'})
        assert mid not in legacy_ids

        # End-to-end call to v07_api.create_app must succeed cleanly on MySQL.
        app = v07_api.create_app(settings)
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
                    "UPDATE icc_ai_qa_version SET chunk_count = NULL, total_chars = NULL "
                    "WHERE document_id = 'doc-ops-1' AND version = 1"
                )
            )
        index_store.ensure_schema()

        with index_store.engine.connect() as conn:
            stats_row = conn.execute(
                text(
                    "SELECT chunk_count, total_chars FROM icc_ai_qa_version "
                    "WHERE document_id = 'doc-ops-1' AND version = 1"
                )
            ).one()
            assert int(stats_row[0]) == 2
            # Must be exact character count (500 + 1050 = 1550), NOT UTF-8 byte length (4650).
            assert int(stats_row[1]) == 1550

        # Snapshot reflects renamed display_name.
        snap = index_store.snapshot()
        assert snap == [['doc-ops-1', 1, '运行手册正式版.pdf']]

        # Lexical search: cached posting-list path (single term + multi-term tokenized query).
        scope_pairs = [('doc-ops-1', 1)]
        cached_hits = index_store.lexical(scope_pairs, ['燃油应急'], 5, query_text='燃油应急')
        assert len(cached_hits) == 1 and cached_hits[0]['position'] == 0

        multi_term_hits = index_store.lexical(scope_pairs, ['alpha', 'beta'], 5, query_text='alpha beta')
        assert len(multi_term_hits) == 1 and multi_term_hits[0]['position'] == 0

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
                    insert(sop_meetings).values(meeting_code='ro-should-fail', snapshot_id='s', rules=[], state={})
                )

        # Seed a row via writable engine, then verify DELETE through read-only engine also fails.
        with sop_store.engine.begin() as rw_conn:
            rw_conn.execute(
                insert(qa_sessions).values(session_code='ro-delete-target', position=0)
            )
        with pytest.raises(SQLAlchemyError):
            with reader._engine.begin() as ro_conn:
                ro_conn.execute(text("DELETE FROM icc_ai_qa_session WHERE session_code = 'ro-delete-target'"))
        with sop_store.engine.begin() as rw_conn:
            rw_conn.execute(text("DELETE FROM icc_ai_qa_session WHERE session_code = 'ro-delete-target'"))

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
                    insert(sop_meetings).values(meeting_code=mid, snapshot_id=f'snap-{mid}', rules=[], state={})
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
                        task_code=tid,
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
                        event_code=f'evt-{mid}',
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
                conn.execute(insert(qa_sessions).values(session_code=sid, position=1))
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
            assert set(conn.scalars(select(sop_meetings.c.meeting_code)).all()) == {'mtg-newest', 'mtg-active'}
            assert conn.scalar(select(func.count()).select_from(sop_artifacts)) == 2
            assert conn.scalar(select(func.count()).select_from(sop_attempts)) == 2
            assert conn.scalar(select(func.count()).select_from(sop_outbox)) == 2
            assert conn.scalar(select(func.count()).select_from(sop_tasks)) == 2
            assert conn.scalar(select(func.count()).select_from(sop_segments)) == 2
            assert conn.scalar(select(func.count()).select_from(sop_batches)) == 2

            # QA: only qa-newest + qa-active survive; FAQ & document/chunk knowledge tables untouched!
            assert set(conn.scalars(select(qa_sessions.c.session_code)).all()) == {'qa-newest', 'qa-active'}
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
        app = v07_api.create_app(settings)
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


# ── 9. QA Persistent Postings Table (qa_index_postings) Full Lifecycle ───────


def _unit_vec(values: list[float]) -> list[float]:
    norm = math.hypot(*values)
    return [v / norm for v in values]


def _make_qa_record(
    quote: str,
    *,
    section: str | None = None,
    clause: str | None = None,
    page: int = 1,
    embedding: list[float] | None = None,
) -> dict:
    locator: dict = {'format': 'pdf', 'page': page}
    if section:
        locator['section'] = section
    if clause:
        locator['clause'] = clause
    rec = qa_record({'quote': quote, 'locator': locator}, 'pdf')
    rec['embedding'] = embedding
    return rec


def _sync_and_claim_doc(
    store: IndexStore,
    document_id: str,
    *,
    version: str = 'v1',
    file_name: str = 'manual.pdf',
    file_url: str | None = None,
    enable_version: str | None = 'v2',
) -> dict:
    url = file_url or f'https://files.example.internal/{document_id}-{version}.pdf'
    assert store.sync_item({
        'document_id': document_id,
        'operation': 'create',
        'version': version,
        'file_name': file_name,
        'file_url': url,
        'category': '运行手册',
    })['result'] == 'ok'
    if enable_version is not None:
        assert store.sync_item({
            'document_id': document_id,
            'operation': 'enable',
            'version': enable_version,
        })['result'] == 'ok'
    claim = store.claim(60)
    assert claim is not None
    return claim


def test_mysql_qa_postings_full_lifecycle_and_legacy_backfill(mysql_url: str) -> None:
    index_store = IndexStore(mysql_url)
    try:
        index_store.initialize()

        # 9.1 SHOW TABLES & SHOW CREATE TABLE icc_ai_qa_posting: collation + surrogate PK + UK + index.
        with index_store.engine.connect() as conn:
            tables = {row[0] for row in conn.execute(text('SHOW TABLES')).all()}
            assert 'icc_ai_qa_posting' in tables
            create_sql = conn.execute(text('SHOW CREATE TABLE icc_ai_qa_posting')).one()[1]
            assert 'utf8mb4_bin' in create_sql.lower()
            assert 'primarykey(`qa_posting_id`)' in create_sql.lower().replace(' ', '')
            assert 'uk_ai_qa_post_key' in create_sql.lower()
            assert 'idx_ai_qa_post_doc_ver' in create_sql.lower()

        # 9.2 Ingest multiple documents & chunks -> postings populated & L1 _lex_cache pre-warmed.
        claim_a = _sync_and_claim_doc(index_store, 'doc-postings-a', file_name='客舱安全手册A.pdf')
        records_a = [
            _make_qa_record(
                '3.3.1.5 便携式电子设备锂电池失火时，乘务员应立即使用海伦灭火瓶灭火，并用水持续冷却防止复燃。',
                section='3.3 锂电池失火应急处置',
                clause='3.3.1.5',
                page=12,
            ),
            _make_qa_record(
                '3.3.1.5.1 若锂电池冒烟但未见明火，应切断电源并监控温度变化，必要时使用灭火瓶。',
                section='3.3 锂电池失火应急处置',
                clause='3.3.1.5.1',
                page=13,
            ),
            _make_qa_record(
                '客舱释压氧气面罩自动脱落后应立即就近佩戴并固定，待机长指令再行动。',
                section='4.2 客舱释压处置',
                clause='4.2.1',
                page=20,
            ),
        ]
        assert index_store.finish(claim_a, records=records_a, actual_format='pdf') is True

        claim_b = _sync_and_claim_doc(index_store, 'doc-postings-b', file_name='危险品运输手册B.pdf')
        records_b = [
            _make_qa_record(
                '锂电池携带限制：额定能量超过100Wh但不超过160Wh的备用锂电池须经航空公司批准。',
                section='5.1 危险品旅客携带',
                clause='5.1.2',
                page=30,
            ),
            _make_qa_record(
                '普通客舱巡视每三十分钟一次，关注旅客安全带系好情况。',
                section='2.1 客舱巡视',
                clause='2.1.1',
                page=5,
            ),
        ]
        assert index_store.finish(claim_b, records=records_b, actual_format='pdf') is True

        with index_store.engine.connect() as conn:
            total_postings = conn.scalar(select(func.count()).select_from(qa_postings))
            postings_a = conn.scalar(
                select(func.count()).select_from(qa_postings)
                .where(qa_postings.c.document_id == 'doc-postings-a', qa_postings.c.version == 1)
            )
            ready_a = conn.scalar(text(
                "SELECT postings_ready FROM icc_ai_qa_version WHERE document_id = 'doc-postings-a' AND version = 1"
            ))
            ready_b = conn.scalar(text(
                "SELECT postings_ready FROM icc_ai_qa_version WHERE document_id = 'doc-postings-b' AND version = 1"
            ))
        assert total_postings > 0 and postings_a > 0
        assert bool(ready_a) is True and bool(ready_b) is True
        assert ('doc-postings-a', 1) in index_store._lex_cache
        assert ('doc-postings-b', 1) in index_store._lex_cache

        # 9.3 Cold restart simulation (clear _lex_cache) -> L2 B-Tree prefix index matches L1 100%.
        scope = [('doc-postings-a', 1), ('doc-postings-b', 1)]
        queries = [
            '3.3.1.5 锂电池失火应急处置',
            '锂电池 160Wh 携带限制',
            '海伦灭火瓶 持续冷却 复燃',
            '客舱释压 氧气面罩',
            '不存在的词组xyz',
        ]
        for query in queries:
            words = list(dict.fromkeys(qa_terms(query, query=True)))
            l1_hits = index_store.lexical(scope, words, 10, query_text=query)

            with index_store._cache_lock:
                index_store._lex_cache.clear()
                index_store._lex_cache_chunks = 0

            sql_log: list[str] = []

            def _capture_sql(conn, cursor, statement, parameters, context, executemany):
                sql_log.append(statement.lower())

            event.listen(index_store.engine, 'before_cursor_execute', _capture_sql)
            try:
                l2_hits = index_store.lexical(scope, words, 10, query_text=query)
            finally:
                event.remove(index_store.engine, 'before_cursor_execute', _capture_sql)

            assert l2_hits == l1_hits, f'L1/L2 mismatch on real MySQL for query={query!r}'
            assert any('from icc_ai_qa_posting' in sql for sql in sql_log)
            chunk_sqls = [sql for sql in sql_log if 'from icc_ai_qa_chunk' in sql]
            if l2_hits:
                assert len(chunk_sqls) >= 1
                assert any('icc_ai_qa_chunk.position' in sql for sql in chunk_sqls)
                # v2.0.0: successful cold L2 hit schedules async L1 _lex_cache warm-up.
                assert index_store.wait_lexical_warmup(timeout=5.0) is True
                assert ('doc-postings-a', 1) in index_store._lex_cache or ('doc-postings-b', 1) in index_store._lex_cache
            else:
                assert chunk_sqls == []

            # Re-warm L1 cache for the next query comparison.
            index_store._get_lexical_versions(scope)

        # Clause 3.3.1.5 exact match must outrank child 3.3.1.5.1 in L2 cold path too.
        with index_store._cache_lock:
            index_store._lex_cache.clear()
            index_store._lex_cache_chunks = 0
        clause_hits = index_store.lexical(scope, ['3.3.1.5', '锂电池'], 5, query_text='3.3.1.5 锂电池')
        assert [h['locator']['clause'] for h in clause_hits[:2]] == ['3.3.1.5', '3.3.1.5.1']

        # 9.4 Supersede & failure cleanup leave zero orphan rows in qa_index_postings / qa_index_chunks.
        def _counts(doc_id: str, ver: int) -> tuple[int, int]:
            with index_store.engine.connect() as conn:
                c_cnt = conn.scalar(
                    select(func.count()).select_from(qa_chunks)
                    .where(qa_chunks.c.document_id == doc_id, qa_chunks.c.version == ver)
                )
                p_cnt = conn.scalar(
                    select(func.count()).select_from(qa_postings)
                    .where(qa_postings.c.document_id == doc_id, qa_postings.c.version == ver)
                )
            return int(c_cnt), int(p_cnt)

        staged_rec = [_make_qa_record('临时草稿版本锂电池测试条款', section='草稿章节', page=1)]
        claim_sup = _sync_and_claim_doc(index_store, 'doc-sup-mysql', version='v1', enable_version=None)
        assert index_store._stage_chunks(claim_sup, 'doc-sup-mysql', 1, staged_rec) is True
        assert _counts('doc-sup-mysql', 1)[1] > 0

        # Supersede by newer URL update -> v1 chunks & postings immediately purged.
        assert index_store.sync_item({
            'document_id': 'doc-sup-mysql',
            'operation': 'update',
            'version': 'v2',
            'file_name': 'new.pdf',
            'file_url': 'https://files.example.internal/doc-sup-mysql-v2.pdf',
            'category': '运行手册',
        })['result'] == 'ok'
        assert _counts('doc-sup-mysql', 1) == (0, 0)

        # Fail v2 after staging -> v2 chunks & postings immediately purged.
        claim_fail = index_store.claim(60)
        assert claim_fail is not None and claim_fail['document_id'] == 'doc-sup-mysql' and claim_fail['version'] == 2
        assert index_store._stage_chunks(claim_fail, 'doc-sup-mysql', 2, staged_rec) is True
        assert _counts('doc-sup-mysql', 2)[1] > 0
        assert index_store.finish(claim_fail, error={'code': 'INDEX_FAILED', 'message': '模拟失败'}) is True
        assert _counts('doc-sup-mysql', 2) == (0, 0)

        # 9.5 Simulate legacy DB upgrade: wipe postings & reset postings_ready=NULL -> ensure_schema() idempotent backfill.
        with index_store.engine.begin() as conn:
            conn.execute(
                qa_postings.delete()
                .where(qa_postings.c.document_id == 'doc-postings-a', qa_postings.c.version == 1)
            )
            conn.execute(text(
                "UPDATE icc_ai_qa_version SET postings_ready = 0 "
                "WHERE document_id = 'doc-postings-a' AND version = 1"
            ))
        assert _counts('doc-postings-a', 1)[1] == 0

        index_store.ensure_schema()
        with index_store.engine.connect() as conn:
            restored_a = _counts('doc-postings-a', 1)[1]
            restored_ready = conn.scalar(text(
                "SELECT postings_ready FROM icc_ai_qa_version WHERE document_id = 'doc-postings-a' AND version = 1"
            ))
        assert restored_a == postings_a
        assert bool(restored_ready) is True

        # Second ensure_schema() call is completely idempotent (no duplicates or errors).
        index_store.ensure_schema()
        assert _counts('doc-postings-a', 1)[1] == postings_a

        # Cold L2 search after backfill returns identical results.
        with index_store._cache_lock:
            index_store._lex_cache.clear()
            index_store._lex_cache_chunks = 0
        post_backfill_hits = index_store.lexical(scope, ['3.3.1.5', '锂电池'], 5, query_text='3.3.1.5 锂电池')
        assert post_backfill_hits == clause_hits
    finally:
        index_store.close()


# ── 10. MEDIUMBLOB Compact Float32 Vectors + numpy + Knowledge Backfill ──────


def test_mysql_embedding_blob_numpy_dual_read_and_knowledge_backfill(mysql_url: str) -> None:
    assert qa_index_store.np is not None, 'numpy must be installed in the runtime image for vectorized search'
    index_store = IndexStore(mysql_url)
    try:
        index_store.initialize()

        # 10.1 Verify embedding_blob column type in MySQL 8.0 is MEDIUMBLOB.
        with index_store.engine.connect() as conn:
            col_row = conn.execute(text("SHOW COLUMNS FROM icc_ai_qa_chunk LIKE 'embedding_blob'")).mappings().one()
            assert str(col_row['Type']).lower() == 'mediumblob'

        # 10.2 Write vectorized document -> LENGTH(embedding_blob) == dims * 4 and SQL embedding IS NULL.
        dims = 8
        v0 = _unit_vec([1.0, 0.05, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
        v1 = _unit_vec([0.05, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
        v2 = _unit_vec([0.0, 0.05, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0])

        claim_vec = _sync_and_claim_doc(index_store, 'doc-blob-vec', file_name='向量测试手册.pdf')
        vec_records = [
            _make_qa_record('切片零：锂电池灭火瓶处置规范', section='锂电池', page=1, embedding=v0),
            _make_qa_record('切片一：客舱释压氧气面罩佩戴要求', section='客舱释压', page=2, embedding=v1),
            _make_qa_record('切片二：舱门滑梯预位与交叉检查程序', section='舱门操作', page=3, embedding=v2),
        ]
        assert index_store.finish(
            claim_vec,
            records=vec_records,
            embedding_id='emb-mysql-v1',
            dimensions=dims,
            actual_format='pdf',
        ) is True

        with index_store.engine.connect() as conn:
            raw_rows = conn.execute(text(
                "SELECT position, LENGTH(embedding_blob) AS blob_len, (embedding IS NULL) AS emb_is_null "
                "FROM icc_ai_qa_chunk WHERE document_id = 'doc-blob-vec' AND version = 1 ORDER BY position"
            )).mappings().all()
        assert len(raw_rows) == 3
        for row in raw_rows:
            assert int(row['blob_len']) == dims * 4
            assert int(row['emb_is_null']) == 1

        # 10.3 numpy-backed vector_search() ranking & vectors() returning standard list[float].
        hits = index_store.vector_search([('doc-blob-vec', 1)], 'emb-mysql-v1', v1, 3)
        assert [h['position'] for h in hits[:2]] == [1, 0] or hits[0]['position'] == 1
        assert hits[0]['position'] == 1

        with index_store.vectors([('doc-blob-vec', 1)], 'emb-mysql-v1', dims) as streamed:
            streamed_items = list(streamed)
        assert len(streamed_items) == 3
        assert all(isinstance(item['embedding'], list) and len(item['embedding']) == dims for item in streamed_items)
        by_pos = {item['position']: item['embedding'] for item in streamed_items}
        assert by_pos[0] == pytest.approx(v0, abs=1e-6)
        assert by_pos[1] == pytest.approx(v1, abs=1e-6)
        assert by_pos[2] == pytest.approx(v2, abs=1e-6)

        # 10.4 Manually insert legacy JSON-only version (embedding_blob=NULL) -> seamless dual-track read.
        v_legacy = _unit_vec([0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0])
        with index_store.engine.begin() as conn:
            conn.execute(insert(qa_documents).values(
                document_id='doc-legacy-json-vec',
                latest_version=1,
                disabled_through=0,
                active_version=1,
                enabled=True,
                deleted=False,
            ))
            conn.execute(insert(qa_versions).values(
                document_id='doc-legacy-json-vec',
                version=1,
                body={'file_name': '老版本JSON向量.pdf', 'file_url': 'https://files.example.internal/legacy-vec.pdf'},
                display_name='老版本JSON向量.pdf',
                category='历史手册',
                actual_format='pdf',
                status='completed',
                queued_at=time(),
                embedding_id='emb-mysql-v1',
                dimensions=dims,
            ))
            conn.execute(insert(qa_chunks).values(
                document_id='doc-legacy-json-vec',
                version=1,
                position=0,
                quote='历史老版 JSON 向量片段：高原机场供氧程序',
                locator={'format': 'pdf', 'page': 1, 'section': '高原运行'},
                terms=' 历史 高原机场 供氧 ',
                embedding=v_legacy,
                embedding_blob=None,
            ))
            legacy_check = conn.execute(text(
                "SELECT (embedding_blob IS NULL) AS blob_null, (embedding IS NOT NULL) AS emb_not_null "
                "FROM icc_ai_qa_chunk WHERE document_id = 'doc-legacy-json-vec' AND version = 1"
            )).mappings().one()
            assert int(legacy_check['blob_null']) == 1 and int(legacy_check['emb_not_null']) == 1

        dual_scope = [('doc-blob-vec', 1), ('doc-legacy-json-vec', 1)]
        index_store._invalidate_version_cache('doc-blob-vec', 1)
        index_store._invalidate_version_cache('doc-legacy-json-vec', 1)

        legacy_top = index_store.vector_search(dual_scope, 'emb-mysql-v1', v_legacy, 4)
        assert legacy_top[0]['document_id'] == 'doc-legacy-json-vec'
        blob_top = index_store.vector_search(dual_scope, 'emb-mysql-v1', v2, 4)
        assert blob_top[0]['document_id'] == 'doc-blob-vec' and blob_top[0]['position'] == 2

        with index_store.vectors(dual_scope, 'emb-mysql-v1', dims) as dual_stream:
            dual_items = list(dual_stream)
        assert len(dual_items) == 4
        legacy_item = next(item for item in dual_items if item['document_id'] == 'doc-legacy-json-vec')
        assert isinstance(legacy_item['embedding'], list)
        assert legacy_item['embedding'] == pytest.approx(v_legacy, abs=1e-6)

        # 10.5 Knowledge.backfill_one_embedding() CAS backfill on real MySQL 8.0 for unembedded completed doc.
        claim_unembedded = _sync_and_claim_doc(index_store, 'doc-backfill-mysql', file_name='待补算向量手册.pdf')
        unembedded_records = [
            _make_qa_record('补算片段零：除冰防冰液保持时间表', section='冬季运行', page=1, embedding=None),
            _make_qa_record('补算片段一：雷雨绕飞距离与高度安全裕度', section='气象处置', page=2, embedding=None),
        ]
        assert index_store.finish(claim_unembedded, records=unembedded_records, actual_format='pdf') is True

        embed_calls: list[list[str]] = []

        def fake_embed(texts: list[str]) -> list[list[float]]:
            embed_calls.append(list(texts))
            out: list[list[float]] = []
            for idx, txt in enumerate(texts):
                vec = [0.0] * dims
                vec[idx % dims] = 1.0
                vec[(idx + 1) % dims] = 0.25 if '除冰' in txt else 0.1
                out.append(vec)
            return out

        # Using the same embedding_id ('emb-mysql-v1') means only unembedded doc-backfill-mysql is in backlog.
        knowledge = Knowledge(index_store, provider=None, parser=None, embed=fake_embed, embedding_id='emb-mysql-v1')
        assert index_store.embedding_backlog('emb-mysql-v1') == [('doc-backfill-mysql', 1, None)]

        assert knowledge.backfill_one_embedding() is True
        assert len(embed_calls) == 1
        # Second call sees empty backlog (CAS already updated) and immediately returns False.
        assert knowledge.backfill_one_embedding() is False
        assert len(embed_calls) == 1

        # Confirm doc-backfill-mysql now has compact MEDIUMBLOB vectors, NULL JSON, and works in vector_search().
        with index_store.engine.connect() as conn:
            ver_meta = conn.execute(text(
                "SELECT embedding_id, dimensions FROM icc_ai_qa_version "
                "WHERE document_id = 'doc-backfill-mysql' AND version = 1"
            )).mappings().one()
            assert ver_meta['embedding_id'] == 'emb-mysql-v1'
            assert int(ver_meta['dimensions']) == dims
            bf_rows = conn.execute(text(
                "SELECT position, LENGTH(embedding_blob) AS blob_len, (embedding IS NULL) AS emb_is_null "
                "FROM icc_ai_qa_chunk WHERE document_id = 'doc-backfill-mysql' AND version = 1 ORDER BY position"
            )).mappings().all()
        assert len(bf_rows) == 2
        for row in bf_rows:
            assert int(row['blob_len']) == dims * 4
            assert int(row['emb_is_null']) == 1

        bf_query_vec = _unit_vec([0.0, 1.0, 0.1, 0.0, 0.0, 0.0, 0.0, 0.0])
        bf_hits = index_store.vector_search([('doc-backfill-mysql', 1)], 'emb-mysql-v1', bf_query_vec, 2)
        assert len(bf_hits) == 2
        assert bf_hits[0]['position'] == 1
    finally:
        index_store.close()


# ── 11. v2.0.0 MySQL 8.0 Upgrade: Index Ordering, 128-Row CASE WHEN, events_batch, L2->L1 Warmup ─


def test_mysql_v200_indexes_batch_case_embeddings_events_batch_and_l2_l1_warmup(mysql_url: str) -> None:
    assert qa_index_store.np is not None
    sop_store = Store(mysql_url, role='worker')
    turn_store = TurnStore(mysql_url, role='api')
    index_store = IndexStore(mysql_url, role='qa_worker')
    try:
        sop_store.setup()
        turn_store.initialize()
        turn_store.ensure_fresh_faq_ready()
        index_store.initialize()

        # 11.1 Verify v2.1.0 index leading columns AND automatic upgrade from stale column order.
        with sop_store.engine.begin() as conn:
            conn.execute(text('DROP INDEX IDX_AI_SOP_TASK_HEAD ON icc_ai_sop_task'))
            conn.execute(text(
                'CREATE INDEX IDX_AI_SOP_TASK_HEAD ON icc_ai_sop_task (meeting_id, status, position)'
            ))
            conn.execute(text('DROP INDEX IDX_AI_SOP_OB_UNCONF ON icc_ai_sop_outbox'))
            conn.execute(text(
                'CREATE INDEX IDX_AI_SOP_OB_UNCONF ON icc_ai_sop_outbox (meeting_id, status, event_seq)'
            ))
        sop_store.setup()
        with sop_store.engine.connect() as conn:
            insp = inspect(conn)
            task_idxs = {i['name']: i['column_names'] for i in insp.get_indexes('icc_ai_sop_task')}
            outbox_idxs = {i['name']: i['column_names'] for i in insp.get_indexes('icc_ai_sop_outbox')}
            turn_idxs = {i['name']: i['column_names'] for i in insp.get_indexes('icc_ai_qa_turn')}
            ver_idxs = {i['name']: i['column_names'] for i in insp.get_indexes('icc_ai_qa_version')}
            qa_outbox_idxs = {i['name']: i['column_names'] for i in insp.get_indexes('icc_ai_qa_outbox')}
        assert task_idxs['IDX_AI_SOP_TASK_HEAD'] == ['status', 'meeting_id', 'position']
        assert outbox_idxs['IDX_AI_SOP_OB_UNCONF'] == ['meeting_id', 'event_seq', 'status']
        assert 'ix_qa_turns_queue' not in turn_idxs
        assert 'ix_qa_index_versions_queue' not in ver_idxs
        assert 'ix_qa_index_outbox_ready' not in qa_outbox_idxs

        # 11.2 set_embeddings() 140-row (>128 batch size) CASE WHEN UPDATE of 1024-dim MEDIUMBLOB + numpy search.
        row_count = 140
        dims = 1024
        claim_big = _sync_and_claim_doc(index_store, 'doc-v200-batch1024', file_name='批量千维向量手册.pdf')
        big_records = [
            _make_qa_record(
                f'第{i}条：航前客舱安全检查规范条目编号{i:03d}，含应急滑梯预位与灭火瓶气压复核。',
                section='3.2 客舱安全检查',
                clause=f'3.2.{i + 1}',
                page=(i // 10) + 1,
                embedding=None,
            )
            for i in range(row_count)
        ]
        assert index_store.finish(claim_big, records=big_records, actual_format='pdf') is True

        vectors_1024: list[list[float]] = []
        target_pos = 133  # Specifically in the second batch (128..139) to verify multi-batch CASE WHEN!
        for i in range(row_count):
            vec = [0.0] * dims
            vec[0] = 0.15  # Shared positive component so top-5 similarity ranking returns 5 distinct hits.
            vec[(i + 1) % dims] = 1.0
            vec[(i * 7 + 13) % dims] = 0.25
            vectors_1024.append(_unit_vec(vec))

        update_sqls: list[str] = []

        def _spy_update(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith('UPDATE ICC_AI_QA_CHUNK'):
                update_sqls.append(statement)

        event.listen(index_store.engine, 'before_cursor_execute', _spy_update)
        try:
            updated = index_store.set_embeddings(
                'doc-v200-batch1024',
                1,
                None,
                'qwen3-1024-it',
                list(enumerate(vectors_1024)),
            )
        finally:
            event.remove(index_store.engine, 'before_cursor_execute', _spy_update)

        assert updated is True
        # 140 rows with batch size 128 => exactly 2 batched CASE WHEN UPDATEs (not 140 single-row UPDATEs).
        assert len(update_sqls) == 2
        assert all('CASE ' in sql.upper() for sql in update_sqls)

        with index_store.engine.connect() as conn:
            stats = conn.execute(text(
                "SELECT COUNT(*) AS cnt, MIN(LENGTH(embedding_blob)) AS min_len, "
                "MAX(LENGTH(embedding_blob)) AS max_len, SUM(CASE WHEN embedding IS NULL THEN 1 ELSE 0 END) AS null_json "
                "FROM icc_ai_qa_chunk WHERE document_id = 'doc-v200-batch1024' AND version = 1"
            )).mappings().one()
        assert int(stats['cnt']) == row_count
        assert int(stats['min_len']) == dims * 4
        assert int(stats['max_len']) == dims * 4
        assert int(stats['null_json']) == row_count

        index_store._invalidate_version_cache('doc-v200-batch1024', 1)
        vec_hits = index_store.vector_search(
            [('doc-v200-batch1024', 1)],
            'qwen3-1024-it',
            vectors_1024[target_pos],
            5,
        )
        assert len(vec_hits) == 5
        assert vec_hits[0]['position'] == target_pos
        assert vec_hits[0]['locator']['clause'] == f'3.2.{target_pos + 1}'

        # 11.3 TurnStore.claim() (no filesort) + TurnStore.events_batch() single narrow query on real MySQL.
        keys: list[tuple[str, str]] = []
        for idx in range(4):
            sid = f'sess-v200-batch-{idx}'
            rid = f'req-v200-batch-{idx}'
            assert turn_store.submit(
                sid,
                rid,
                f'航前锂电池处置问题{idx}',
                None,
                60.0,
                _timeout_frame,
                scope_query=index_store.snapshot_query,
            ) is None
            keys.append((sid, rid))

        claimed = turn_store.claim(30.0, _timeout_frame)
        assert claimed is not None
        claimed_key = (claimed['session_id'], claimed['request_id'])
        assert claimed_key in keys
        turn_store.finish(
            claimed,
            [
                (
                    'done',
                    {
                        'request_id': claimed['request_id'],
                        'status': 'supported',
                        'answer': '实库批量事件验证通过。',
                        'sources': [],
                        'error': None,
                    },
                )
            ],
        )

        batch_sqls: list[str] = []

        def _spy_batch(conn, cursor, statement, parameters, context, executemany):
            batch_sqls.append(statement)

        event.listen(turn_store.engine, 'before_cursor_execute', _spy_batch)
        try:
            batch_map = turn_store.events_batch(keys, _timeout_frame)
        finally:
            event.remove(turn_store.engine, 'before_cursor_execute', _spy_batch)

        assert len(batch_sqls) == 1
        assert 'icc_ai_qa_turn.session_id' in batch_sqls[0]
        assert set(batch_map.keys()) == set(keys)
        assert batch_map[claimed_key][0] == 'supported'
        assert batch_map[claimed_key][1][-1][0] == 'done'
        for other_key in keys:
            if other_key != claimed_key:
                assert batch_map[other_key][0] is None
                assert batch_map[other_key][1] == [('progress', {'stage': 'faq_match'})]

        # 11.4 Cold L2 _lexical_via_postings() hit immediately warms up L1 _lex_cache -> next query does 0 chunk/posting SQL.
        scope_v200 = [('doc-v200-batch1024', 1)]
        with index_store._cache_lock:
            index_store._lex_cache.clear()
            index_store._lex_cache_chunks = 0
        assert ('doc-v200-batch1024', 1) not in index_store._lex_cache

        cold_hits = index_store.lexical(
            scope_v200,
            ['应急滑梯', '灭火瓶', '3.2.134'],
            5,
            query_text='3.2.134 应急滑梯 灭火瓶',
            clause_refs=('3.2.134',),
        )
        assert cold_hits
        assert cold_hits[0]['locator']['clause'] == '3.2.134'
        assert index_store.wait_lexical_warmup(timeout=5.0) is True
        assert ('doc-v200-batch1024', 1) in index_store._lex_cache

        warm_sqls: list[str] = []

        def _spy_warm(conn, cursor, statement, parameters, context, executemany):
            warm_sqls.append(statement.lower())

        event.listen(index_store.engine, 'before_cursor_execute', _spy_warm)
        try:
            warm_hits = index_store.lexical(
                scope_v200,
                ['应急滑梯', '灭火瓶', '3.2.134'],
                5,
                query_text='3.2.134 应急滑梯 灭火瓶',
                clause_refs=('3.2.134',),
            )
        finally:
            event.remove(index_store.engine, 'before_cursor_execute', _spy_warm)

        assert warm_hits == cold_hits
        assert not any('icc_ai_qa_posting' in s or 'icc_ai_qa_chunk' in s for s in warm_sqls)

        # 11.5 Verify MySQL inline unix_timestamp(now(6)) skips standalone SELECT UNIX_TIMESTAMP(NOW(6)) on idle polls.
        poll_sqls: list[str] = []

        def _spy_poll(conn, cursor, statement, parameters, context, executemany):
            poll_sqls.append(statement.strip().lower())

        from preflight_ai.modules.sop_review.v07_queue import Queue
        from preflight_ai.modules.sop_review.v07_service import SopService
        from preflight_ai.app.v08_sender import Sender
        import httpx

        sop_svc = SopService(sop_store, Settings(_env_file=None, database_url=mysql_url, service_token='tok'))
        sop_queue = Queue(sop_svc)
        for eng in (sop_store.engine, turn_store.engine, index_store.engine):
            event.listen(eng, 'before_cursor_execute', _spy_poll)
        try:
            assert sop_queue.candidates(limit=8) == []
            with httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(204))) as http:
                sender = Sender(sop_store, http, 'https://receiver.test/results', 'tok')
                assert sender.claim() is None
            assert index_store.claim(30) is None
            # Drain existing document notices from 11.2, verifying inline unix_timestamp(now(6)) works on both hit & idle!
            while index_store.claim_notice(30) is not None:
                pass
            assert index_store.claim_notice(30) is None
            # Drain remaining turns from 11.3, then verify idle TurnStore.claim() uses inline unix_timestamp(now(6)).
            while turn_store.claim(30.0, _timeout_frame) is not None:
                pass
            assert turn_store.claim(30.0, _timeout_frame) is None
        finally:
            for eng in (sop_store.engine, turn_store.engine, index_store.engine):
                event.remove(eng, 'before_cursor_execute', _spy_poll)
        assert not any(s == 'select unix_timestamp(now(6))' for s in poll_sqls), poll_sqls
        assert any('unix_timestamp(now(' in s for s in poll_sqls), poll_sqls
    finally:
        index_store.close()
        turn_store.close()
        sop_store.close()
