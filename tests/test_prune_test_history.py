"""Tests for tools/prune_test_history.py FK-safe pruning and QA knowledge preservation."""

from __future__ import annotations

from sqlalchemy import create_engine, insert, select

from preflight_ai.platform import qa_index_store, qa_turn_store, risk_store, sop_v07_store
from tools.prune_test_history import prune_history


def test_prune_history_dry_run_and_apply_preserves_latest_and_qa_knowledge(tmp_path):
    db_file = tmp_path / 'prune.sqlite'
    engine = create_engine(f'sqlite:///{db_file.as_posix()}')
    sop_v07_store.metadata.create_all(engine)
    qa_turn_store.metadata.create_all(engine)
    qa_index_store.metadata.create_all(engine)
    risk_store.metadata.create_all(engine)

    with engine.begin() as conn:
        # 5 SOP meetings with child rows
        for i in range(1, 6):
            mid = f'mtg-{i:02d}'
            tid = f'task-{i:02d}'
            conn.execute(
                insert(sop_v07_store.meetings).values(meeting_code=mid, snapshot_id=f's-{i}', rules=[], state={})
            )
            conn.execute(
                insert(sop_v07_store.batches).values(
                    meeting_id=mid, phase='main', batch_id=f'b-{i}', digest='abc', receipt={}
                )
            )
            conn.execute(
                insert(sop_v07_store.segments).values(
                    meeting_id=mid, phase='main', seq=1, segment_id=f'seg-{i}', received_at=1000.0 + i * 10, body={}
                )
            )
            conn.execute(
                insert(sop_v07_store.tasks).values(
                    task_code=tid,
                    meeting_id=mid,
                    position=1,
                    kind='main_final_review',
                    phase='main',
                    phase_final=1,
                    target=1,
                    status='succeeded',
                    ready_at=1000.0 + i * 10,
                    created_at=1000.0 + i * 10,
                )
            )
            conn.execute(insert(sop_v07_store.artifacts).values(task_id=tid, work_key='k1', body={}))
            conn.execute(insert(sop_v07_store.attempts).values(lease=f'lease-{i}', task_id=tid, started_at=1000.0 + i))
            conn.execute(
                insert(sop_v07_store.outbox).values(
                    event_code=f'ob-{i}', meeting_id=mid, task_id=tid, event_seq=1, body={}, status='sent', ready_at=1000.0 + i
                )
            )

        # QA knowledge FAQ + 3 QA sessions
        conn.execute(insert(qa_turn_store.faq_snapshots).values(etag='etag-1', items=[{'faq_id': 'f1'}]))
        conn.execute(insert(qa_turn_store.faq_current).values(faq_id='f1', content={'q': 'Q'}, enabled=True))
        for i in range(1, 4):
            sid = f'00000000-0000-4000-8000-00000000000{i}'
            conn.execute(insert(qa_turn_store.sessions).values(session_code=sid, position=1))
            conn.execute(
                insert(qa_turn_store.turns).values(
                    session_id=sid,
                    request_id=f'req-{i}',
                    question=f'问题 {i}',
                    position=1,
                    status='supported',
                    created_at=2000.0 + i * 10,
                    deadline=2100.0 + i * 10,
                    faq_etag='etag-1',
                    events=[],
                )
            )

        # 4 Risk runs
        for i in range(1, 5):
            conn.execute(
                insert(risk_store.risk_runs).values(
                    run_id=f'risk-{i:02d}',
                    request_id=f'req-r-{i}',
                    rule_id='rule-1',
                    rule_name='规则1',
                    flight_no='SYN1001',
                    flight_date='2026-12-07',
                    status='succeeded',
                    http_status=200,
                    knowledge_truncated=False,
                    created_at=3000.0 + i * 10,
                )
            )

    # Dry run deletes nothing
    dry = prune_history(engine, sop_keep=2, qa_keep=0, risk_keep=2, apply=False)
    assert dry['sop']['before'] == 5 and dry['sop']['to_delete'] == 3
    assert dry['qa']['before_sessions'] == 3 and dry['qa']['to_delete_sessions'] == 3
    assert dry['risk']['before'] == 4 and dry['risk']['to_delete'] == 2

    with engine.connect() as conn:
        assert len(conn.execute(select(sop_v07_store.meetings.c.meeting_code)).all()) == 5
        assert len(conn.execute(select(qa_turn_store.sessions.c.session_code)).all()) == 3
        assert len(conn.execute(select(risk_store.risk_runs.c.run_id)).all()) == 4

    # Apply prunes cleanly and keeps latest rows + preserves QA knowledge tables
    res = prune_history(engine, sop_keep=2, qa_keep=0, risk_keep=2, apply=True)
    assert res['sop']['deleted_rows']['icc_ai_sop_meeting'] == 3
    assert res['qa']['deleted_rows']['icc_ai_qa_session'] == 3
    assert res['risk']['deleted_rows']['icc_ai_risk_run'] == 2

    with engine.connect() as conn:
        kept_mtgs = sorted(r[0] for r in conn.execute(select(sop_v07_store.meetings.c.meeting_code)).all())
        assert kept_mtgs == ['mtg-04', 'mtg-05']
        assert conn.execute(select(qa_turn_store.sessions.c.session_code)).all() == []
        assert conn.execute(select(qa_turn_store.turns.c.request_id)).all() == []
        # QA FAQ knowledge table is strictly untouched
        assert len(conn.execute(select(qa_turn_store.faq_current.c.faq_id)).all()) == 1
        kept_runs = sorted(r[0] for r in conn.execute(select(risk_store.risk_runs.c.run_id)).all())
        assert kept_runs == ['risk-03', 'risk-04']

    engine.dispose()


def test_prune_history_excludes_active_meetings_and_qa_sessions_and_batches(tmp_path):
    db_file = tmp_path / 'prune_active.sqlite'
    engine = create_engine(f'sqlite:///{db_file.as_posix()}')
    sop_v07_store.metadata.create_all(engine)
    qa_turn_store.metadata.create_all(engine)
    risk_store.metadata.create_all(engine)

    with engine.begin() as conn:
        # 5 SOP meetings: mtg-01 (running) and mtg-02 (queued) are oldest yet ACTIVE; mtg-03..05 succeeded
        for i, st in [(1, 'running'), (2, 'queued'), (3, 'succeeded'), (4, 'succeeded'), (5, 'succeeded')]:
            mid = f'mtg-{i:02d}'
            conn.execute(insert(sop_v07_store.meetings).values(meeting_code=mid, snapshot_id=f's-{i}', rules=[], state={}))
            conn.execute(
                insert(sop_v07_store.tasks).values(
                    task_code=f'task-{i:02d}',
                    meeting_id=mid,
                    position=1,
                    kind='main_final_review',
                    phase='main',
                    phase_final=1,
                    target=1,
                    status=st,
                    ready_at=1000.0 + i * 10,
                    created_at=1000.0 + i * 10,
                )
            )

        # 5 QA sessions: oldest 3 are active (NULL in-flight, queued, running)
        for i, st in [(1, None), (2, 'queued'), (3, 'running'), (4, 'supported'), (5, 'supported')]:
            sid = f'00000000-0000-4000-8000-00000000001{i}'
            conn.execute(insert(qa_turn_store.sessions).values(session_code=sid, position=1))
            conn.execute(
                insert(qa_turn_store.turns).values(
                    session_id=sid,
                    request_id=f'req-a-{i}',
                    question=f'问题 {i}',
                    position=1,
                    status=st,
                    created_at=2000.0 + i * 10,
                    deadline=2100.0 + i * 10,
                    faq_etag='etag-1',
                    events=[],
                )
            )

        # 6 Risk runs to exercise multi-batch deletion (batch_size=2)
        for i in range(1, 7):
            conn.execute(
                insert(risk_store.risk_runs).values(
                    run_id=f'risk-b-{i:02d}',
                    request_id=f'req-rb-{i}',
                    rule_id='r1',
                    rule_name='规则',
                    flight_no='SYN1001',
                    flight_date='2026-12-07',
                    status='succeeded',
                    http_status=200,
                    knowledge_truncated=False,
                    created_at=3000.0 + i * 10,
                )
            )

    res = prune_history(engine, sop_keep=1, qa_keep=1, risk_keep=1, apply=True, batch_size=2)
    assert res['sop']['skipped_active'] == 2
    assert res['sop']['deleted_rows']['icc_ai_sop_meeting'] == 2
    assert res['qa']['skipped_active'] == 3
    assert res['qa']['deleted_rows']['icc_ai_qa_session'] == 1
    assert res['risk']['deleted_rows']['icc_ai_risk_run'] == 5

    with engine.connect() as conn:
        kept_mtgs = sorted(r[0] for r in conn.execute(select(sop_v07_store.meetings.c.meeting_code)).all())
        assert kept_mtgs == ['mtg-01', 'mtg-02', 'mtg-05']
        kept_sids = sorted(r[0] for r in conn.execute(select(qa_turn_store.sessions.c.session_code)).all())
        assert kept_sids == [
            '00000000-0000-4000-8000-000000000011',
            '00000000-0000-4000-8000-000000000012',
            '00000000-0000-4000-8000-000000000013',
            '00000000-0000-4000-8000-000000000015',
        ]
        kept_runs = [r[0] for r in conn.execute(select(risk_store.risk_runs.c.run_id)).all()]
        assert kept_runs == ['risk-b-06']

    engine.dispose()


def test_prune_main_sanitizes_db_error_without_leaking_dsn_or_traceback(monkeypatch, capsys):
    from tools import prune_test_history

    secret_dsn = 'mysql+pymysql://preflight:TopSecretDbPass99@10.0.0.8:2881/preflight?charset=utf8mb4'

    # Case 1: create_engine fails with raw DSN embedded in exception message
    def _boom_create_engine(*_args, **_kwargs):
        raise RuntimeError(f'connection failed for {secret_dsn}')

    monkeypatch.setattr(prune_test_history, 'create_engine', _boom_create_engine)
    rc = prune_test_history.main(['--database-url', secret_dsn, '--sop-keep', '2'])
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ''
    assert 'RuntimeError' in captured.err
    assert 'TopSecretDbPass99' not in captured.err
    assert '10.0.0.8' not in captured.err
    assert 'Traceback' not in captured.err

    # Case 2: prune_history fails mid-execution -> engine disposed and DSN not leaked
    disposed = {'called': False}

    class _FakeEngine:
        def dispose(self):
            disposed['called'] = True

    monkeypatch.setattr(prune_test_history, 'create_engine', lambda *_a, **_k: _FakeEngine())

    def _boom_prune(*_args, **_kwargs):
        raise ConnectionError(f'lost link to {secret_dsn}')

    monkeypatch.setattr(prune_test_history, 'prune_history', _boom_prune)
    rc2 = prune_test_history.main(['--database-url', secret_dsn, '--qa-keep', '1'])
    captured2 = capsys.readouterr()
    assert rc2 == 1
    assert disposed['called'] is True
    assert captured2.out == ''
    assert 'ConnectionError' in captured2.err
    assert 'TopSecretDbPass99' not in captured2.err
    assert 'Traceback' not in captured2.err
