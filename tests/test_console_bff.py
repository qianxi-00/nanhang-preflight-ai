"""Unit tests for the Unified Test Console BFF (tools.test_console)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import insert, text
from sqlalchemy.exc import OperationalError

from preflight_ai.contracts.sop_v07 import PhaseBatch, PhaseMeetingStart, TranscriptSegment
from preflight_ai.modules.qa.sync import validate_item
from preflight_ai.platform import sop_v07_store
from preflight_ai.platform.qa_index_store import IndexStore
from preflight_ai.platform.qa_turn_store import TurnStore
from tools.test_console.db_reader import DatabaseReader, build_readonly_engine
from tools.test_console.history_store import (
    HistoryStore,
    SnapshotTooLargeError,
    extract_stage_coverage,
    normalize_snapshot,
    summarize_snapshot,
    validate_record_id,
)
from tools.test_console.parsers import parse_transcript
from tools.test_console.presets import get_qa_presets, get_risk_presets, get_sop_presets, load_sop_presets
from tools.test_console.server import ConsoleConfig, create_app


REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC_SOP_PATH = REPO_ROOT / 'docs' / '静态SOP.json'


def _seed_qa_db(db_path: Path) -> str:
    dsn = f'sqlite:///{db_path.as_posix()}'
    index_store = IndexStore(dsn, initialize=True)
    turn_store = TurnStore(dsn, initialize=True)
    try:
        # Document 1: completed with 3 chunks (one > 1000 chars to test over_1000 metric).
        r1 = index_store.sync_item(
            {
                'document_id': 'doc-manual-01',
                'operation': 'create',
                'version': 'v1',
                'file_name': '客舱乘务员手册.docx',
                'file_url': 'http://test-console:18118/files/aaa.docx',
                'category': '乘务手册',
            }
        )
        assert r1['result'] == 'ok'
        r2 = index_store.sync_item({'document_id': 'doc-manual-01', 'operation': 'enable', 'version': 'v2'})
        assert r2['result'] == 'ok'
        claim = index_store.claim(lease_seconds=60)
        assert claim is not None
        ok = index_store.finish(
            claim,
            records=[
                {
                    'quote': '2.1.1 执勤期间必须携带现行有效电子证照与飞行装具。',
                    'locator': {'format': 'docx', 'section': '2 资质管理', 'clause': '2.1.1'},
                    'terms': ' 执勤 证件 装具 ',
                },
                {
                    'quote': '3.2.1 开关舱门前必须严格执行双人制交叉确认。',
                    'locator': {'format': 'docx', 'section': '3 舱门安全', 'clause': '3.2.1'},
                    'terms': ' 舱门 双人制 ',
                },
                {
                    'quote': '超长测试片段' + ('甲' * 1020),
                    'locator': {'format': 'docx', 'section': '4 附录', 'clause': '4.1'},
                    'terms': ' 超长 测试 ',
                },
            ],
            actual_format='docx',
        )
        assert ok is True

        # Document 2: failed parse with Chinese error message.
        index_store.sync_item(
            {
                'document_id': 'doc-scan-02',
                'operation': 'create',
                'version': 'v1',
                'file_name': '扫描件.pdf',
                'file_url': 'http://test-console:18118/files/bbb.pdf',
                'category': '测试文档',
            }
        )
        claim2 = index_store.claim(lease_seconds=60)
        assert claim2 is not None
        index_store.finish(
            claim2,
            error={'code': 'PARSE_FAILED', 'message': '该 PDF 为扫描件或无可提取纯文本正文。'},
            actual_format='pdf',
        )

        # FAQs: one enabled, one disabled, one deleted.
        turn_store.begin_faq_sync()
        turn_store.sync_item(
            {
                'faq_id': 'faq-01',
                'operation': 'create',
                'version': 'v1',
                'question': '酒测异常如何处理？',
                'answer': '立即停止执勤并上报值班经理。',
                'category': '航前准备',
                'keywords': ['酒测', '异常'],
            },
            publish=False,
        )
        turn_store.sync_item({'faq_id': 'faq-01', 'operation': 'enable', 'version': 'v2'}, publish=False)
        turn_store.sync_item(
            {
                'faq_id': 'faq-02',
                'operation': 'create',
                'version': 'v1',
                'question': '停用中的标准问答',
                'answer': '暂未启用。',
                'category': '测试',
            },
            publish=False,
        )
        turn_store.sync_item(
            {
                'faq_id': 'faq-03',
                'operation': 'create',
                'version': 'v1',
                'question': '将被删除的问答',
                'answer': '已下线。',
            },
            publish=False,
        )
        turn_store.sync_item({'faq_id': 'faq-03', 'operation': 'delete', 'version': 'v2'}, publish=False)
        turn_store.complete_faq_sync()
    finally:
        index_store.close()
        turn_store.close()
    return dsn


# ── 1. Transcript Parser & Presets ───────────────────────────────────────────


def test_parse_transcript_timestamped_txt_format():
    raw = (
        '=== 完整转写 ===\n'
        '这里是一段非时间戳汇总说明，应被忽略。\n'
        '=== 分句（共3句）===\n'
        '[00:00:01.20-00:00:05.85] Speaker0: 各位组员早上好，现在开始航前协作会。\n'
        '[00:06.10-00:11.00] Speaker1：收到，仪容仪表和手表都已确认。\n'
        '[00:00:12.00-00:00:15.50] 全员签到与酒测均已完成。\n'
    )
    parsed = parse_transcript(raw)
    assert parsed['format'] == 'timestamped_txt'
    assert parsed['count'] == 3
    segs = parsed['segments']
    assert segs[0] == {
        'segment_id': 'seg-0001',
        'seq': 1,
        'text': '各位组员早上好，现在开始航前协作会。',
        'speaker_id': 'Speaker0',
        'audio_start_ms': 1200,
        'audio_end_ms': 5850,
    }
    assert segs[1]['seq'] == 2
    assert segs[1]['speaker_id'] == 'Speaker1'
    assert segs[1]['audio_start_ms'] == 6100
    assert segs[1]['audio_end_ms'] == 11000
    assert segs[2]['speaker_id'] is None
    assert segs[2]['audio_start_ms'] == 12000
    assert segs[2]['audio_end_ms'] == 15500

    for seg in segs:
        TranscriptSegment.model_validate(seg)


def test_parse_transcript_asr_json_variants():
    # Dict with `sentences` key and millisecond times
    payload_ms = json.dumps(
        {
            'sentences': [
                {'speaker': 0, 'text': '第一句测试内容', 'start_ms': 500, 'end_ms': 2300},
                {'speaker_id': 'Speaker1', 'text': '第二句测试内容', 'bg': 2600, 'ed': 4900},
                {'text': '   '},  # blank skipped
            ]
        },
        ensure_ascii=False,
    )
    res_ms = parse_transcript(payload_ms, start_seq=10)
    assert res_ms['format'] == 'asr_json'
    assert res_ms['count'] == 2
    assert res_ms['segments'][0]['segment_id'] == 'seg-0010'
    assert res_ms['segments'][0]['speaker_id'] == 'Speaker0'
    assert res_ms['segments'][0]['audio_start_ms'] == 500
    assert res_ms['segments'][1]['audio_end_ms'] == 4900

    # List of dicts with floating-point seconds
    payload_sec = json.dumps(
        [
            {'speaker': '乘务长', 'content': '请确认舱门双人制。', 'start': 1.5, 'end': 4.25},
            {'content': '收到明白。', 'start': 4.5, 'end': 6.0},
        ],
        ensure_ascii=False,
    )
    res_sec = parse_transcript(payload_sec)
    assert res_sec['format'] == 'asr_json'
    assert res_sec['segments'][0]['audio_start_ms'] == 1500
    assert res_sec['segments'][0]['audio_end_ms'] == 4250
    assert res_sec['segments'][1]['speaker_id'] is None
    for seg in res_sec['segments']:
        TranscriptSegment.model_validate(seg)


def test_parse_transcript_plain_lines_omits_audio_times():
    raw = (
        '=== 会议记录 ===\n'
        'Speaker0: 大家检查一下证照和手册。\n'
        '乘务长：今天重点关注颠簸和锂电池。\n'
        '没有说话人前缀的纯文本行\n'
    )
    parsed = parse_transcript(raw)
    assert parsed['format'] == 'plain_lines'
    assert parsed['count'] == 3
    for seg in parsed['segments']:
        assert 'audio_start_ms' not in seg
        assert 'audio_end_ms' not in seg
        TranscriptSegment.model_validate(seg)
    assert parsed['segments'][0]['speaker_id'] == 'Speaker0'
    assert parsed['segments'][1]['speaker_id'] == '乘务长'
    assert parsed['segments'][2]['speaker_id'] is None


def test_synthetic_sop_and_qa_presets_validate_against_formal_contracts():
    rules = json.loads(STATIC_SOP_PATH.read_text(encoding='utf-8'))
    presets = get_sop_presets()
    assert len(presets) == 3
    ids = {p['id'] for p in presets}
    assert ids == {'preset-main-and-supplement', 'preset-long-complex-flight', 'preset-qa-and-case'}

    for preset in presets:
        PhaseMeetingStart.model_validate(
            {
                'meeting_id': f'test-{preset["id"]}',
                'rules': rules,
                'meeting_info': preset['meeting_info'],
            }
        )
        main_segs = preset['main_segments']
        main_chars = sum(len(s['text']) for s in main_segs)
        assert len(main_segs) >= 55
        assert main_chars >= 4000

        prev_seq = 0
        prev_end = -1
        for seg in main_segs:
            assert seg['seq'] == prev_seq + 1
            assert seg['segment_id'] == f'seg-{seg["seq"]:04d}'
            assert seg['audio_start_ms'] > prev_end
            assert seg['audio_end_ms'] > seg['audio_start_ms']
            prev_seq = seg['seq']
            prev_end = seg['audio_end_ms']

        # Chunk into <=20 segments per batch and validate PhaseBatch contract.
        for idx in range(0, len(main_segs), 20):
            chunk = main_segs[idx : idx + 20]
            PhaseBatch.model_validate(
                {
                    'meeting_id': f'test-{preset["id"]}',
                    'phase': 'main',
                    'batch_id': f'batch-main-{idx}',
                    'is_final': idx + 20 >= len(main_segs),
                    'segments': chunk,
                }
            )

        sup_segs = preset['supplement_segments']
        sup_chars = sum(len(s['text']) for s in sup_segs)
        assert len(sup_segs) >= 8
        assert sup_chars >= 400
        assert sup_segs[0]['seq'] == 1
        assert sup_segs[0]['audio_start_ms'] >= main_segs[-1]['audio_end_ms']
        main_ids = {s['segment_id'] for s in main_segs}
        sup_prev_seq = 0
        for seg in sup_segs:
            assert seg['seq'] == sup_prev_seq + 1
            assert seg['segment_id'] == f'supp-{seg["seq"]:04d}'
            assert seg['segment_id'] not in main_ids
            assert seg['audio_start_ms'] > prev_end
            assert seg['audio_end_ms'] > seg['audio_start_ms']
            sup_prev_seq = seg['seq']
            prev_end = seg['audio_end_ms']

        PhaseBatch.model_validate(
            {
                'meeting_id': f'test-{preset["id"]}',
                'phase': 'supplement',
                'batch_id': 'batch-sup-0',
                'is_final': True,
                'segments': sup_segs,
            }
        )

        # Re-parsing the generated text produces identical segment counts.
        reparsed_main = parse_transcript(preset['main_transcript_text'])
        assert reparsed_main['count'] == len(main_segs)
        reparsed_sup = parse_transcript(preset['supplement_transcript_text'], start_seq=1)
        assert reparsed_sup['count'] == len(sup_segs)

    # Preset 1 intentionally omits rules 06, 12, 13 in main and covers all 3 in supplement.
    p1 = next(p for p in presets if p['id'] == 'preset-main-and-supplement')
    p1_main_joined = ''.join(s['text'] for s in p1['main_segments'])
    p1_sup_joined = ''.join(s['text'] for s in p1['supplement_segments'])
    for omitted_kw in ('党员', '服务地图', '投诉', '目标关门时间'):
        assert omitted_kw not in p1_main_joined
        assert omitted_kw in p1_sup_joined

    qa_presets = get_qa_presets()
    assert [q['id'] for q in qa_presets['questions']] == ['Q1', 'Q2', 'Q3']
    assert len(qa_presets['faqs']) == 3
    for faq in qa_presets['faqs']:
        validate_item('faq', {**faq, 'operation': 'create', 'version': 'v1'}, None)


def test_sop_presets_hot_reload_from_pinned_benchmarks_and_ordering(tmp_path: Path):
    history_dir = tmp_path / 'history'
    store = HistoryStore(history_dir)

    # Non-pinned record sorting alphabetically first must never appear in presets.
    store.save_snapshot(
        _synthetic_snapshot(meeting_id='mtg-unpinned', title='未置顶记录', pinned=False, flight_no='CZ0000'),
        record_id='arch-00-unpinned',
    )
    # Pinned record with empty main_segments must be safely skipped without taking a slot.
    empty_snap = _synthetic_snapshot(meeting_id='mtg-empty', title='空主会置顶', pinned=True, flight_no='CZ0001')
    empty_snap['main_segments'] = []
    store.save_snapshot(empty_snap, record_id='arch-00-empty')

    # Save 4 pinned benchmarks out of order (03, 01, 04, 02) to verify stable record_id ascending sort + max_items=3.
    bench_specs = [
        ('arch-benchmark-03-0919-33', '【标杆实测 03】0919-33 · CZ3109', 'CZ3109', False),
        ('arch-benchmark-01-0919-23', '【标杆实测 01】0919-23 · CZ3105', 'CZ3105', True),
        ('arch-benchmark-04-0919-44', '【标杆实测 04】0919-44 · CZ3111', 'CZ3111', True),
        ('arch-benchmark-02-0919-15', '【标杆实测 02】0919-15 · CZ3107', 'CZ3107', True),
    ]
    for rid, title, flight_no, has_supp in bench_specs:
        snap = _synthetic_snapshot(
            meeting_id=f'mtg-{rid}',
            title=title,
            pinned=True,
            flight_no=flight_no,
            supp_cov=(10, 13) if has_supp else None,
        )
        snap['main_segments'] = [
            {
                'segment_id': f'{rid}-m1',
                'seq': 1,
                'text': f'{title}主会合成第一句内容。',
                'speaker_id': 'Speaker0',
                'audio_start_ms': 0,
                'audio_end_ms': 4000,
            },
            {
                'segment_id': f'{rid}-m2',
                'seq': 2,
                'text': f'{title}主会合成第二句内容。',
                'speaker_id': 'Speaker1',
                'audio_start_ms': 4600,
                'audio_end_ms': 8600,
            },
        ]
        snap['supplement_segments'] = (
            [
                {
                    'segment_id': f'{rid}-s1',
                    'seq': 3,
                    'text': f'{title}合成补录内容。',
                    'speaker_id': 'Speaker0',
                    'audio_start_ms': 20000,
                    'audio_end_ms': 24000,
                }
            ]
            if has_supp
            else []
        )
        store.save_snapshot(snap, record_id=rid)

    cfg = ConsoleConfig(upload_dir=str(tmp_path / 'uploads'), history_dir=history_dir)
    app = create_app(cfg)
    with TestClient(app) as client:
        resp = client.get('/api/sop/presets')
        assert resp.status_code == 200
        presets = resp.json()['presets']
        assert len(presets) == 3
        assert [p['source_record_id'] for p in presets] == [
            'arch-benchmark-01-0919-23',
            'arch-benchmark-02-0919-15',
            'arch-benchmark-03-0919-33',
        ]
        assert [p['id'] for p in presets] == [
            'preset-pinned-arch-benchmark-01-0919-23',
            'preset-pinned-arch-benchmark-02-0919-15',
            'preset-pinned-arch-benchmark-03-0919-33',
        ]
        assert presets[0]['name'] == '【标杆实测 01】0919-23 · CZ3105'
        assert presets[0]['source'] == 'pinned_benchmark'
        assert presets[0]['mode'] == 'main_and_supplement'
        assert '主会 2 段' in presets[0]['description']
        assert '合成补录 1 段' in presets[0]['description']
        assert presets[0]['meeting_info']['flight_no'] == 'CZ3105'
        assert [s['seq'] for s in presets[0]['main_segments']] == [1, 2]
        assert [s['seq'] for s in presets[0]['supplement_segments']] == [1]
        assert '主会合成第一句内容' in presets[0]['main_transcript_text']
        assert '合成补录内容' in presets[0]['supplement_transcript_text']
        for seg in presets[0]['main_segments'] + presets[0]['supplement_segments']:
            TranscriptSegment.model_validate(seg)

        # Benchmark 03 has no supplement -> mode='main_only' & empty supplement text.
        assert presets[2]['mode'] == 'main_only'
        assert presets[2]['supplement_segments'] == []
        assert presets[2]['supplement_transcript_text'] == ''
        assert '合成补录' not in presets[2]['description']

        # Hot reload: deleting pinned benchmark 01 immediately promotes 04 on the very next request.
        assert store.delete_snapshot('arch-benchmark-01-0919-23') is True
        reloaded = client.get('/api/sop/presets').json()['presets']
        assert [p['source_record_id'] for p in reloaded] == [
            'arch-benchmark-02-0919-15',
            'arch-benchmark-03-0919-33',
            'arch-benchmark-04-0919-44',
        ]


def test_sop_presets_external_file_priority_normalization_and_safe_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    presets_path = tmp_path / 'external_presets.json'
    monkeypatch.setenv('CONSOLE_SOP_PRESETS_FILE', str(presets_path))
    env_cfg = ConsoleConfig.from_env()
    assert env_cfg.sop_presets_file == str(presets_path)

    history_dir = tmp_path / 'history'
    store = HistoryStore(history_dir)
    store.save_snapshot(
        _synthetic_snapshot(meeting_id='mtg-pin-1', title='置顶标杆兜底', pinned=True, flight_no='CZ9999'),
        record_id='arch-pin-01',
    )

    # 1. External file {"presets": [...]} takes priority over pinned history & fills missing seq/segment_id/transcript text.
    presets_path.write_text(
        json.dumps(
            {
                'presets': [
                    {
                        'id': 'ext/custom 01',
                        'name': '外置场景 01',
                        'meeting_info': {'flight_no': 'CZ8001', 'flight_date': '2026-12-08'},
                        'main_segments': [
                            {'seq': 1, 'text': '外置主会第一句。', 'speaker_id': 0, 'audio_start_ms': 0, 'audio_end_ms': 2000},
                            {'seq': 2, 'text': '   ', 'speaker_id': 0},
                            {'seq': 7, 'text': '外置主会第二句。', 'speaker_id': 'Speaker1'},
                        ],
                        'supplement_segments': [
                            {'segment_id': 'seg-0001', 'seq': 99, 'text': '外置补录重置序号测试。', 'speaker_id': ''},
                            {'segment_id': 'supp-custom', 'seq': 105, 'text': '外置补录第二句。', 'speaker_id': 'Speaker0'},
                        ],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding='utf-8',
    )
    cfg = ConsoleConfig(
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=history_dir,
        sop_presets_file=str(presets_path),
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        r1 = client.get('/api/sop/presets')
        assert r1.status_code == 200
        ext_list = r1.json()['presets']
        assert len(ext_list) == 1
        item = ext_list[0]
        assert item['id'] == 'ext-custom-01'
        assert item['name'] == '外置场景 01'
        assert item['mode'] == 'main_and_supplement'
        assert item['source'] == 'presets_file'
        assert [s['seq'] for s in item['main_segments']] == [1, 2]
        assert [s['segment_id'] for s in item['main_segments']] == ['seg-0001', 'seg-0002']
        assert item['main_segments'][0]['speaker_id'] == 'Speaker0'
        # Supplement always starts at seq=1 (SOP 0.8 per-phase cursor) and avoids colliding segment_ids with main.
        assert [s['seq'] for s in item['supplement_segments']] == [1, 2]
        assert [s['segment_id'] for s in item['supplement_segments']] == ['supp-0001', 'supp-custom']
        assert item['supplement_segments'][0]['speaker_id'] is None
        assert '外置主会第一句' in item['main_transcript_text']
        assert '外置补录重置序号测试' in item['supplement_transcript_text']
        for seg in item['main_segments'] + item['supplement_segments']:
            TranscriptSegment.model_validate(seg)

        # 2. Direct top-level JSON list `[...]` format is also supported and hot-reloaded.
        presets_path.write_text(
            json.dumps(
                [
                    {
                        'name': '顶层数组预设',
                        'main_segments': [{'text': '数组格式主会内容。', 'speaker_id': 'Speaker0'}],
                    }
                ],
                ensure_ascii=False,
            ),
            encoding='utf-8',
        )
        r2 = client.get('/api/sop/presets')
        assert r2.status_code == 200
        arr_list = r2.json()['presets']
        assert len(arr_list) == 1
        assert arr_list[0]['id'] == 'preset-file-1'
        assert arr_list[0]['mode'] == 'main_only'
        # Missing meeting_info / flight_no gets safe non-empty fallback so StartMeetingInfo never fails 422.
        assert arr_list[0]['meeting_info']['flight_no'] == 'CZ3101'
        assert len(arr_list[0]['meeting_info']['flight_date']) == 10

        # 3. Corrupt / empty / invalid presets file never returns 500 -> safely falls back to pinned benchmark.
        for bad_content in ('{not-valid-json', '[]', json.dumps({'presets': [{'main_segments': []}]})):
            presets_path.write_text(bad_content, encoding='utf-8')
            r_bad = client.get('/api/sop/presets')
            assert r_bad.status_code == 200
            fb = r_bad.json()['presets']
            assert len(fb) == 1
            assert fb[0]['source'] == 'pinned_benchmark'
            assert fb[0]['source_record_id'] == 'arch-pin-01'

        # 4. Missing external file + no pinned benchmarks -> falls back to built-in 3 long synthetic presets.
        presets_path.unlink()
        assert store.delete_snapshot('arch-pin-01') is True
        r_builtin = client.get('/api/sop/presets')
        assert r_builtin.status_code == 200
        builtin = r_builtin.json()['presets']
        assert len(builtin) == 3
        assert {p['id'] for p in builtin} == {
            'preset-main-and-supplement',
            'preset-long-complex-flight',
            'preset-qa-and-case',
        }
        assert all(len(p['main_segments']) >= 55 for p in builtin)

    # Direct helper check with no file and no store also returns built-in synthetic presets cleanly.
    direct = load_sop_presets()
    assert len(direct) == 3


def test_sop_presets_end_to_end_ingest_with_real_sop_v08_service(tmp_path: Path):
    from preflight_ai.modules.sop_review.v07_service import SopService
    from preflight_ai.platform.config import Settings

    rules = json.loads(STATIC_SOP_PATH.read_text(encoding='utf-8'))
    store = sop_v07_store.Store(f'sqlite:///{(tmp_path / "preset_e2e.sqlite").as_posix()}')
    store.setup()
    try:
        settings = Settings(_env_file=None, sop_protocol='0.8.0')
        service = SopService(store, settings, protocol='0.8.0')

        # Build an external preset with gapped seqs, colliding segment_ids, and omitted meeting_info.
        ext_file = tmp_path / 'ext_e2e.json'
        ext_file.write_text(
            json.dumps(
                [
                    {
                        'id': 'ext-e2e',
                        'name': '外置端到端契约测试',
                        'meeting_info': {'flight_no': ''},
                        'main_segments': [
                            {'segment_id': 'seg-0001', 'seq': 1, 'text': '主会第一句内容。', 'speaker_id': 'Speaker0'},
                            {'segment_id': 'seg-0002', 'seq': 5, 'text': '主会跳号第二句。', 'speaker_id': 'Speaker1'},
                        ],
                        'supplement_segments': [
                            {'segment_id': 'seg-0001', 'seq': 10, 'text': '补录碰撞编号第一句。', 'speaker_id': 'Speaker0'},
                            {'seq': 20, 'text': '补录跳号第二句。', 'speaker_id': 'Speaker1'},
                        ],
                    }
                ],
                ensure_ascii=False,
            ),
            encoding='utf-8',
        )

        # Also build a pinned history snapshot with legacy continuation seq=3 and empty meeting_info.
        hist = HistoryStore(tmp_path / 'hist_e2e')
        snap = _synthetic_snapshot(meeting_id='mtg-pin-e2e', title='置顶端到端', pinned=True, flight_no='')
        snap['meeting_info'] = {}
        hist.save_snapshot(snap, record_id='arch-pin-e2e')

        all_presets = (
            get_sop_presets()
            + load_sop_presets(presets_file=ext_file)
            + load_sop_presets(history_store=hist)
        )
        assert len(all_presets) == 5

        for idx, preset in enumerate(all_presets):
            mid = f'mtg-preset-e2e-{idx}'
            start_req = PhaseMeetingStart.model_validate({
                'meeting_id': mid,
                'rules': rules,
                'meeting_info': preset['meeting_info'],
            })
            status, _ = service.start(start_req)
            assert status == 201

            main_segs = preset['main_segments']
            main_receipt = None
            for off in range(0, len(main_segs), 20):
                chunk = main_segs[off : off + 20]
                is_final = off + 20 >= len(main_segs)
                batch_req = PhaseBatch.model_validate({
                    'meeting_id': mid,
                    'phase': 'main',
                    'batch_id': f'batch-main-{off}',
                    'is_final': is_final,
                    'segments': chunk,
                })
                main_receipt = service.ingest(batch_req)
                assert main_receipt['ack'] == 'accepted'
            assert main_receipt is not None and main_receipt['review_task_id']

            # Simulate main_final_review completing with an omission so supplement phase opens.
            with store.transaction() as conn:
                row = store.meeting(conn, mid)
                st = row['state']
                st['main_baseline'] = main_receipt['review_task_id']
                st['main_has_omissions'] = True
                store.save_state(conn, mid, st)

            supp_segs = preset['supplement_segments']
            assert supp_segs
            supp_req = PhaseBatch.model_validate({
                'meeting_id': mid,
                'phase': 'supplement',
                'batch_id': 'batch-supp-0',
                'is_final': True,
                'segments': supp_segs,
            })
            supp_receipt = service.ingest(supp_req)
            assert supp_receipt['ack'] == 'accepted'
            assert supp_receipt['through_seq'] == len(supp_segs)
    finally:
        store.close()


# ── 2. Auth, Config & Static Assets ──────────────────────────────────────────


def test_optional_passcode_auth_and_config_secret_redaction(tmp_path: Path):
    web_dir = tmp_path / 'web'
    web_dir.mkdir()
    (web_dir / 'index.html').write_text('<!doctype html><title>Console</title>', encoding='utf-8')
    (web_dir / 'app.mjs').write_text('export const ok = true;\n', encoding='utf-8')

    cfg = ConsoleConfig(
        api_base_url='https://ingress:8443',
        sop_token='super-secret-sop-token',
        qa_token='super-secret-qa-token',
        database_url='mysql+pymysql://user:db-pass@mysql:3306/preflight?charset=utf8mb4',
        file_host_origin='http://test-console:18118',
        hiagent_mock_url='http://hiagent-mock:18095',
        hiagent_mock_api_key='secret-hiagent-key',
        access_password='console-pass-123',
        upload_dir=str(tmp_path / 'uploads'),
        static_sop_path=str(STATIC_SOP_PATH),
        web_dir=str(web_dir),
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        assert client.get('/healthz').json() == {'status': 'ok'}
        index_resp = client.get('/')
        assert index_resp.status_code == 200
        assert 'no-store' in index_resp.headers['cache-control']
        asset_resp = client.get('/assets/app.mjs')
        assert asset_resp.status_code == 200
        assert asset_resp.headers['cache-control'] == 'public, max-age=60, must-revalidate'
        etag = asset_resp.headers.get('etag')
        assert etag
        not_modified = client.get('/assets/app.mjs', headers={'If-None-Match': etag})
        assert not_modified.status_code == 304
        assert not_modified.headers.get('etag') == etag
        # Path traversal blocked
        assert client.get('/assets/..%2fserver.py').status_code == 404
        assert client.get('/assets/..\\server.py').status_code == 404

        # /api/config works before login and never leaks any secret
        cfg_resp = client.get('/api/config')
        assert cfg_resp.status_code == 200
        assert 'no-store' in cfg_resp.headers['cache-control']
        raw_text = cfg_resp.text
        for secret in ('super-secret-sop-token', 'super-secret-qa-token', 'db-pass', 'console-pass-123', 'secret-hiagent-key'):
            assert secret not in raw_text
        data = cfg_resp.json()
        assert data['auth_required'] is True
        assert data['authenticated'] is False
        assert data['qa_chunk_max_chars'] == 600
        assert data['default_env']['qa_chunk_max_chars'] == 600
        assert data['default_env']['has_sop_token'] is True
        assert data['default_env']['has_qa_token'] is True
        assert data['default_env']['has_db'] is True
        assert data['default_env']['has_file_host'] is True
        assert data['default_env']['has_hiagent_mock'] is True

        # Protected API returns 401 before login
        assert client.get('/api/sop/presets').status_code == 401

        # Unauthenticated external callbacks without callback_secret are rejected (401); authenticated succeed
        cb_unauth = client.post('/api/callbacks/sop', json={'event_type': 'main_final', 'task_id': 't-1'})
        assert cb_unauth.status_code == 401

        # Header passcode works (including for callbacks when callback_secret is empty)
        assert client.get('/api/sop/presets', headers={'X-Console-Passcode': 'console-pass-123'}).status_code == 200
        cb_authed = client.post(
            '/api/callbacks/sop',
            json={'event_type': 'main_final', 'task_id': 't-1'},
            headers={'X-Console-Passcode': 'console-pass-123'},
        )
        assert cb_authed.status_code == 200

        # Wrong login fails
        assert client.post('/api/auth/login', json={'passcode': 'wrong'}).status_code == 401

        # Correct login sets HttpOnly SameSite=Lax cookie
        login_resp = client.post('/api/auth/login', json={'passcode': 'console-pass-123'})
        assert login_resp.status_code == 200
        set_cookie = login_resp.headers['set-cookie'].lower()
        assert 'httponly' in set_cookie
        assert 'samesite=lax' in set_cookie
        assert client.get('/api/sop/presets').status_code == 200
        assert client.get('/api/config').json()['authenticated'] is True

        # Logout clears cookie
        logout_resp = client.post('/api/auth/logout')
        assert logout_resp.status_code == 200
        assert client.get('/api/sop/presets').status_code == 401


# ── 3. SOP & QA Proxy, SSE Streaming, Env Health, HiAgent Logs, Callbacks ────


def test_sop_qa_proxies_sse_health_hiagent_logs_and_callbacks(tmp_path: Path):
    db_dsn = _seed_qa_db(tmp_path / 'qa.db')
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                'method': request.method,
                'url': str(request.url),
                'auth': request.headers.get('authorization'),
                'apikey': request.headers.get('apikey'),
            }
        )
        url = str(request.url)
        if url.endswith('/healthz'):
            return httpx.Response(200, json={'status': 'ok'})
        if '/admin/logs' in url:
            assert request.headers.get('apikey') == 'mock-key-1'
            return httpx.Response(
                200,
                json={
                    'summary': {'total': 2, 'success': 2, 'stopped': 0, 'failed': 0},
                    'items': [{'run_id': 'run-1', 'capability': 'sop_review', 'status': 'success'}],
                },
            )
        if url.endswith('/api/v1/sop/meetings/start'):
            return httpx.Response(201, json={'meeting_id': 'm-1', 'status': 'started'})
        if url.endswith('/api/v1/sop/transcripts'):
            return httpx.Response(200, json={'accepted': True, 'review_task_id': 'task-01'})
        if url.endswith('/api/v1/sop/meetings/m-1/minutes/generate'):
            return httpx.Response(202, json={'task_id': 'task-min-01', 'status': 'queued'})
        if url.endswith('/api/v1/sop/tasks/task-01'):
            return httpx.Response(200, json={'task_id': 'task-01', 'status': 'succeeded'})
        if url.endswith('/api/v1/qa/ask'):
            body = json.loads(request.content)
            if body.get('question') == 'trigger-busy':
                return httpx.Response(409, json={'code': 'CONVERSATION_BUSY', 'message': 'busy'})
            sse = (
                'event: progress\ndata: {"stage":"document_search"}\n\n'
                'event: delta\ndata: {"text":"测试回答[1]"}\n\n'
                'event: done\ndata: {"request_id":"r1","status":"supported","answer":"测试回答[1]","sources":[],"uncovered":[]}\n\n'
            )
            return httpx.Response(200, content=sse.encode('utf-8'), headers={'content-type': 'text/event-stream'})
        if url.endswith('/api/v1/qa/suggestions'):
            return httpx.Response(200, json={'items': [{'faq_id': 'faq-01', 'version': 'v2', 'question': '酒测异常如何处理？'}]})
        if url.endswith('/api/v1/qa/sync/faqs'):
            return httpx.Response(200, json={'items': [{'faq_id': 'faq-synth-01', 'version': 'v1', 'result': 'ok'}]})
        if url.endswith('/api/v1/qa/sync/documents'):
            return httpx.Response(200, json={'items': [{'document_id': 'doc-x', 'version': 'v1', 'result': 'ok'}]})
        return httpx.Response(404, json={'code': 'NOT_FOUND'})

    cfg = ConsoleConfig(
        api_base_url='https://ingress:8443',
        sop_token='sop-tok-default',
        qa_token='qa-tok-default',
        database_url=db_dsn,
        hiagent_mock_url='http://hiagent-mock:18095',
        hiagent_mock_api_key='mock-key-1',
        upload_dir=str(tmp_path / 'uploads'),
        static_sop_path=str(STATIC_SOP_PATH),
        allowed_target_origins=('http://192.168.16.69:18117',),
        allow_insecure_tls=True,
    )
    app = create_app(cfg, transport=httpx.MockTransport(handler))
    with TestClient(app, client=('127.0.0.1', 50000)) as client:
        # Static SOP rules
        rules_resp = client.get('/api/sop/rules/default')
        assert rules_resp.status_code == 200
        rules_payload = rules_resp.json()
        assert rules_payload['count'] == 18
        assert sum(1 for r in rules_payload['rules'] if r['ruleType'] == 'base') == 13
        assert sum(1 for r in rules_payload['rules'] if r['ruleType'] == 'dynamic') == 5

        # Parse transcript via multipart upload
        upload_txt = '=== 分句（共1句）===\n[00:00:01.00-00:00:04.00] Speaker0: 开始航前协作会。\n'.encode('utf-8')
        mp_resp = client.post(
            '/api/sop/parse-transcript',
            files={'file': ('transcript.txt', upload_txt, 'text/plain')},
            data={'start_seq': '5'},
        )
        assert mp_resp.status_code == 200
        assert mp_resp.json()['segments'][0]['seq'] == 5

        # Env health
        health = client.post('/api/env/health').json()
        assert health['api']['ok'] is True
        assert health['api']['status'] == 200
        assert health['db']['ok'] is True
        assert health['hiagent_mock']['ok'] is True

        # HiAgent logs proxy
        logs = client.get('/api/hiagent/logs?limit=20&capability=sop_review&status=success')
        assert logs.status_code == 200
        assert logs.json()['summary']['total'] == 2
        assert 'capability=sop_review' in captured[-1]['url']

        # SOP proxies
        start_resp = client.post('/api/sop/meetings/start', json={'meeting_id': 'm-1', 'rules': [], 'meeting_info': {}})
        assert start_resp.status_code == 200
        assert start_resp.json()['status_code'] == 201
        assert start_resp.json()['request_body']['meeting_id'] == 'm-1'
        assert captured[-1]['auth'] == 'Bearer sop-tok-default'

        # Custom target override headers
        tr_resp = client.post(
            '/api/sop/transcripts',
            json={'meeting_id': 'm-1', 'phase': 'main', 'batch_id': 'b1', 'is_final': False, 'segments': []},
            headers={
                'X-Target-Url': 'http://192.168.16.69:18117',
                'X-Target-Sop-Token': 'override-sop-tok',
                'X-Target-Verify-Tls': 'false',
            },
        )
        assert tr_resp.status_code == 200
        assert captured[-1]['url'] == 'http://192.168.16.69:18117/api/v1/sop/transcripts'
        assert captured[-1]['auth'] == 'Bearer override-sop-tok'

        # Invalid target URL rejected
        bad_target = client.get('/api/sop/tasks/task-01', headers={'X-Target-Url': 'file:///etc/passwd'})
        assert bad_target.status_code == 400

        # Minutes generate & Task GET (omits request_body)
        min_resp = client.post('/api/sop/meetings/m-1/minutes/generate', json={'supplement_used': False})
        assert min_resp.json()['status_code'] == 202
        task_resp = client.get('/api/sop/tasks/task-01')
        assert task_resp.json()['status_code'] == 200
        assert 'request_body' not in task_resp.json()

        # QA SSE streaming & error passthrough
        sse_resp = client.post('/api/qa/ask', json={'session_id': 's1', 'request_id': 'r1', 'question': '舱门'})
        assert sse_resp.status_code == 200
        assert sse_resp.headers['content-type'].startswith('text/event-stream')
        assert sse_resp.headers['x-accel-buffering'] == 'no'
        assert 'event: done' in sse_resp.text
        assert captured[-1]['auth'] == 'Bearer qa-tok-default'

        busy_resp = client.post('/api/qa/ask', json={'session_id': 's1', 'request_id': 'r2', 'question': 'trigger-busy'})
        assert busy_resp.status_code == 409
        assert busy_resp.json()['code'] == 'CONVERSATION_BUSY'

        # QA suggestions & sync
        assert client.post('/api/qa/suggestions', json={'query': '酒测'}).json()['status_code'] == 200
        assert client.post('/api/qa/sync/faqs', json={'items': []}).json()['status_code'] == 200
        assert client.post('/api/qa/sync/documents', json={'items': []}).json()['status_code'] == 200

        # Callbacks recorder (newest first + sensitive headers stripped)
        client.post(
            '/api/callbacks/sop',
            json={'task_id': 't-first'},
            headers={'Authorization': 'Bearer secret-cb-token', 'X-Event-Id': 'evt-1'},
        )
        client.post('/api/callbacks/sop', json={'task_id': 't-second'})
        client.post('/api/callbacks/qa', json={'document_id': 'doc-1', 'status': 'completed'})

        sop_cbs = client.get('/api/callbacks?kind=sop').json()
        assert sop_cbs['total'] == 2
        assert sop_cbs['items'][0]['payload']['task_id'] == 't-second'
        assert 'authorization' not in sop_cbs['items'][1]['headers']
        assert sop_cbs['items'][1]['headers']['x-event-id'] == 'evt-1'

        qa_cbs = client.get('/api/callbacks?kind=qa').json()
        assert qa_cbs['total'] == 1
        assert qa_cbs['items'][0]['payload']['status'] == 'completed'


# ── 4. QA Upload, File Hosting & Security ────────────────────────────────────


def test_qa_upload_file_hosting_token_and_traversal_rejection(tmp_path: Path):
    synced_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith('/api/v1/qa/sync/documents'):
            body = json.loads(request.content)
            synced_payloads.append(body)
            # Validate every generated item against the real QA sync validator!
            for item in body['items']:
                validate_item('document', item, 'http://test-console:18118')
            return httpx.Response(
                200,
                json={
                    'items': [
                        {'document_id': item['document_id'], 'version': item['version'], 'result': 'ok'}
                        for item in body['items']
                    ]
                },
            )
        return httpx.Response(404)

    cfg = ConsoleConfig(
        api_base_url='https://ingress:8443',
        sop_token='shared-tok',
        file_host_origin='http://test-console:18118',
        file_token='file-secret-token',
        upload_dir=str(tmp_path / 'uploads'),
        max_upload_bytes=1024,
    )
    app = create_app(cfg, transport=httpx.MockTransport(handler))
    with TestClient(app) as client:
        content = b'PK\x03\x04fake-docx-bytes-for-test'
        resp = client.post(
            '/api/qa/upload',
            files={'file': ('《客舱乘务员手册》07版.docx', content, 'application/octet-stream')},
            data={'display_name': '客舱乘务员手册', 'category': '安全手册'},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body['status_code'] == 200
        assert body['file_size'] == len(content)
        assert body['file_name'] == '客舱乘务员手册.docx'
        assert body['version'] == 'v1'
        assert body['operation_version'] == 'v2'
        assert body['file_url'].startswith('http://test-console:18118/files/')
        assert body['file_url'].endswith('.docx')
        assert len(synced_payloads) == 1
        assert [item['operation'] for item in synced_payloads[0]['items']] == ['create', 'enable']

        key = body['file_url'].rsplit('/files/', 1)[1]
        # Token required on GET /files/{key}
        assert client.get(f'/files/{key}').status_code == 401
        assert client.get(f'/files/{key}', headers={'Authorization': 'Bearer wrong'}).status_code == 401
        ok_file = client.get(f'/files/{key}', headers={'Authorization': 'Bearer file-secret-token'})
        assert ok_file.status_code == 200
        assert ok_file.content == content

        # Path traversal & invalid keys rejected
        assert client.get('/files/..%2f..%2fetc%2fpasswd', headers={'Authorization': 'Bearer file-secret-token'}).status_code == 400
        assert client.get('/files/not-a-valid-key.docx', headers={'Authorization': 'Bearer file-secret-token'}).status_code == 400

        # Disallowed extension rejected
        bad_ext = client.post(
            '/api/qa/upload',
            files={'file': ('evil.exe', b'MZ1234', 'application/octet-stream')},
        )
        assert bad_ext.status_code == 415

        # Oversize file rejected (max_upload_bytes=1024)
        too_big = client.post(
            '/api/qa/upload',
            files={'file': ('huge.pdf', b'x' * 2048, 'application/pdf')},
        )
        assert too_big.status_code == 413


# ── 5. Read-Only DB Reader ───────────────────────────────────────────────────


def test_readonly_db_reader_documents_chunks_and_faqs(tmp_path: Path):
    db_path = tmp_path / 'qa_readonly.db'
    dsn = _seed_qa_db(db_path)

    # Direct read-only enforcement check on SQLite (?mode=ro rejects writes)
    reader = DatabaseReader(dsn)
    try:
        assert reader.check_health()['ok'] is True
        with pytest.raises(OperationalError):
            with reader._engine.begin() as conn:
                conn.execute(text("DELETE FROM icc_ai_qa_document"))
    finally:
        reader.close()

    # MySQL DSN builder accepts Docker container hostnames & applies read-only/timeouts/READ COMMITTED
    mysql_engine = build_readonly_engine('mysql+pymysql://qa:secret@mysql:3306/preflight?charset=utf8mb4')
    try:
        assert mysql_engine.dialect.name == 'mysql'
        assert mysql_engine.url.host == 'mysql'
        assert mysql_engine.dialect._on_connect_isolation_level == 'READ COMMITTED'
    finally:
        mysql_engine.dispose()

    # PostgreSQL DSN raises clean ValueError when optional psycopg extra is not installed
    try:
        pg_engine = build_readonly_engine('postgresql://qa:secret@postgres:5432/preflight?options=-csearch_path=qa_v08')
    except ValueError as exc:
        assert 'psycopg' in str(exc)
    else:
        try:
            assert pg_engine.dialect.name == 'postgresql'
            assert pg_engine.url.host == 'postgres'
        finally:
            pg_engine.dispose()

    cfg = ConsoleConfig(database_url=dsn, upload_dir=str(tmp_path / 'uploads'))
    app = create_app(cfg)
    with TestClient(app) as client:
        docs_resp = client.get('/api/qa/library/documents')
        assert docs_resp.status_code == 200
        docs_data = docs_resp.json()
        assert docs_data['connected'] is True
        assert docs_data['chunk_max_chars'] == 600
        by_id = {d['document_id']: d for d in docs_data['documents']}
        assert set(by_id) == {'doc-manual-01', 'doc-scan-02'}
        d1 = by_id['doc-manual-01']
        assert d1['status'] == 'completed'
        assert d1['enabled'] is True
        assert d1['version'] == 'v1'
        assert d1['active_version'] == 'v1'
        assert d1['operation_version'] == 'v2'
        assert d1['chunk_count'] == 3
        assert d1['max_chunk_chars'] == 1026
        assert d1['chunk_max_chars'] == 600
        assert d1['over_limit'] == 1
        assert d1['over_1000'] == 1
        assert d1['updated_at'] is not None

        d2 = by_id['doc-scan-02']
        assert d2['status'] == 'failed'
        assert d2['error']['code'] == 'PARSE_FAILED'

        # Chunks pagination & search
        chunks_p1 = client.get('/api/qa/library/chunks?document_id=doc-manual-01&version=v1&page=1&page_size=2').json()
        assert chunks_p1['total'] == 3
        assert chunks_p1['max_chars'] == 1026
        assert chunks_p1['chunk_max_chars'] == 600
        assert chunks_p1['over_limit'] == 1
        assert chunks_p1['over_1000'] == 1
        assert len(chunks_p1['items']) == 2
        assert chunks_p1['items'][0]['chunk_id'] == 'doc-manual-01/v1/1'
        assert chunks_p1['items'][0]['locator']['clause'] == '2.1.1'

        chunks_search = client.get('/api/qa/library/chunks?document_id=doc-manual-01&q=3.2.1').json()
        assert chunks_search['filtered_total'] == 1
        assert chunks_search['items'][0]['chunk_id'] == 'doc-manual-01/v1/2'

        # Unknown document -> 404
        assert client.get('/api/qa/library/chunks?document_id=missing&version=v1').status_code == 404

        # FAQs (includes enabled + disabled, excludes deleted)
        faqs = client.get('/api/qa/library/faqs').json()
        assert faqs['connected'] is True
        faq_map = {f['faq_id']: f for f in faqs['items']}
        assert set(faq_map) == {'faq-01', 'faq-02'}
        assert faq_map['faq-01']['enabled'] is True
        assert faq_map['faq-01']['operation_version'] == 'v2'
        assert faq_map['faq-02']['enabled'] is False


# ── 6. Edge Cases: Chunked Multipart Boundary Split, Token Fallback, Update ──


def test_open_mode_qa_token_fallback_and_upload_update_operation(tmp_path: Path):
    seen_auth: list[str | None] = []
    seen_sync: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get('authorization'))
        if str(request.url).endswith('/api/v1/qa/sync/documents'):
            body = json.loads(request.content)
            seen_sync.append(body)
            return httpx.Response(200, json={'items': [{'document_id': 'doc-exist', 'version': 'v3', 'result': 'ok'}]})
        return httpx.Response(200, json={'items': []})

    cfg = ConsoleConfig(
        api_base_url='http://127.0.0.1:18117',
        sop_token='shared-only-token',
        qa_token='',
        access_password='',
        file_host_origin='http://test-console:18118',
        upload_dir=str(tmp_path / 'uploads'),
    )
    app = create_app(cfg, transport=httpx.MockTransport(handler))
    with TestClient(app) as client:
        # Open mode: zero auth friction
        cfg_data = client.get('/api/config').json()
        assert cfg_data['auth_required'] is False
        assert cfg_data['authenticated'] is True
        assert cfg_data['default_env']['has_qa_token'] is True

        # QA route falls back to sop_token when qa_token is blank
        assert client.post('/api/qa/suggestions', json={'query': '舱门'}).json()['status_code'] == 200
        assert seen_auth[-1] == 'Bearer shared-only-token'

        # Upload with explicit existing document_id + version=v3 defaults to single `update` item
        resp = client.post(
            '/api/qa/upload',
            files={'file': ('manual_v3.md', b'# Chapter 1\nContent\n', 'text/markdown')},
            data={'document_id': 'doc-exist', 'version': 'v3', 'category': '修订手册'},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body['document_id'] == 'doc-exist'
        assert body['version'] == 'v3'
        assert body['operation_version'] == 'v3'
        assert len(seen_sync[-1]['items']) == 1
        assert seen_sync[-1]['items'][0]['operation'] == 'update'


@pytest.mark.anyio
async def test_streaming_multipart_handles_tiny_chunk_splits(tmp_path: Path):
    from tools.test_console.storage import parse_multipart_request

    boundary = '----TinyChunkBoundary777'
    file_bytes = b'Line1\r\n--almost-boundary\r\n\x00\xffBinaryData' * 12
    raw = (
        f'--{boundary}\r\n'
        'Content-Disposition: form-data; name="category"\r\n\r\n'
        '运行手册\r\n'
        f'--{boundary}\r\n'
        "Content-Disposition: form-data; name=\"file\"; filename*=UTF-8''%E6%89%8B%E5%86%8C.pdf\r\n"
        'Content-Type: application/pdf\r\n\r\n'
    ).encode('utf-8') + file_bytes + f'\r\n--{boundary}--\r\n'.encode('utf-8')

    class _ChunkedRequest:
        headers = {
            'content-type': f'multipart/form-data; boundary={boundary}',
            'content-length': str(len(raw)),
        }

        async def stream(self):
            # Feed 5 bytes at a time so every delimiter is split across multiple chunks.
            for idx in range(0, len(raw), 5):
                yield raw[idx : idx + 5]

    async with parse_multipart_request(_ChunkedRequest(), staging_dir=tmp_path) as parsed:  # type: ignore[arg-type]
        assert parsed.fields == {'category': '运行手册'}
        assert parsed.file is not None
        assert parsed.file.filename == '手册.pdf'
        assert parsed.file.size == len(file_bytes)
        assert parsed.file.temp_path.read_bytes() == file_bytes


# ── 7. SOP History Store, DB Reader & BFF Endpoints ─────────────────────────


def _synthetic_snapshot(
    *,
    meeting_id: str = 'mtg-synth-01',
    record_id: str | None = None,
    title: str = '',
    notes: str = '',
    pinned: bool = False,
    flight_no: str = 'CZ3105',
    departure: str = '广州白云',
    arrival: str = '北京大兴',
    crew_leader_name: str = '林乘务长',
    created_at: str | None = None,
    updated_at: str | None = None,
    main_cov: tuple[int, int] | None = (7, 13),
    supp_cov: tuple[int, int] | None = (10, 13),
    final_cov: tuple[int, int] | None = (12, 13),
) -> dict[str, Any]:
    def _cov_rules(covered: int, total: int) -> list[dict[str, Any]]:
        return [
            {
                'rule_id': f'sop-synth-{i + 1:02d}',
                'rule_name': f'合成规则{i + 1}',
                'status': 'covered' if i < covered else 'uncovered',
            }
            for i in range(total)
        ]

    main_task = (
        {
            'task_id': f'task-main-{meeting_id}',
            'kind': 'main_final_review',
            'status': 'succeeded',
            'processing_duration_ms': 9554,
            'created_at': '2026-12-04T08:00:00Z',
            'started_at': '2026-12-04T08:00:01Z',
            'ended_at': '2026-12-04T08:00:10.554Z',
            'result': {
                'covered_rule_count': main_cov[0],
                'total_rule_count': main_cov[1],
                'rules': _cov_rules(main_cov[0], main_cov[1]),
            },
        }
        if main_cov is not None
        else None
    )
    supp_task = (
        {
            'task_id': f'task-supp-{meeting_id}',
            'kind': 'supplement_review',
            'status': 'succeeded',
            'processing_duration_ms': 6120,
            'created_at': '2026-12-04T08:02:00Z',
            'started_at': '2026-12-04T08:02:01Z',
            'ended_at': '2026-12-04T08:02:07.120Z',
            'result': {
                'covered_rule_count': supp_cov[0],
                'total_rule_count': supp_cov[1],
                'rules': _cov_rules(supp_cov[0], supp_cov[1]),
            },
        }
        if supp_cov is not None
        else None
    )
    min_task = (
        {
            'task_id': f'task-min-{meeting_id}',
            'kind': 'minutes_generate',
            'status': 'succeeded',
            'processing_duration_ms': 18240,
            'created_at': '2026-12-04T08:03:00Z',
            'started_at': '2026-12-04T08:03:01Z',
            'ended_at': '2026-12-04T08:03:19.240Z',
            'result': {
                'final_sop_coverage': {
                    'covered_rule_count': final_cov[0],
                    'total_rule_count': final_cov[1],
                    'rules': _cov_rules(final_cov[0], final_cov[1]),
                },
                'minutes': {'sections': []},
            },
        }
        if final_cov is not None
        else None
    )
    snap: dict[str, Any] = {
        'schema_version': 1,
        'pinned': pinned,
        'title': title,
        'notes': notes,
        'meeting_id': meeting_id,
        'meeting_info': {
            'flight_no': flight_no,
            'flight_date': '2026-12-04',
            'aircraft_type': 'A321neo',
            'departure': departure,
            'arrival': arrival,
            'crew_leader_name': crew_leader_name,
            'crew_leader_employee_no': 'EMP9001',
            'department': '客舱一部',
        },
        'rules': [{'id': 'sop-synth-01', 'name': '合成规则1', 'enabled': True}],
        'main_segments': [
            {'segment_id': 'main-0001', 'seq': 1, 'text': '合成主会测试分句一。', 'speaker_id': 'Speaker0'},
            {'segment_id': 'main-0002', 'seq': 2, 'text': '合成主会测试分句二。', 'speaker_id': 'Speaker1'},
        ],
        'supplement_segments': (
            [{'segment_id': 'supp-0003', 'seq': 3, 'text': '合成补录测试分句三。', 'speaker_id': 'Speaker0'}]
            if supp_cov is not None
            else []
        ),
        'tasks': {
            'main_final': main_task,
            'supplement_final': supp_task,
            'minutes_generate': min_task,
        },
    }
    if record_id is not None:
        snap['record_id'] = record_id
    if created_at is not None:
        snap['created_at'] = created_at
    if updated_at is not None:
        snap['updated_at'] = updated_at
    return snap


def _seed_sop_db(db_path: Path) -> str:
    dsn = f'sqlite:///{db_path.as_posix()}'
    store = sop_v07_store.Store(dsn)
    store.setup()
    try:
        rules = [{'id': 'sop-synth-01', 'name': '合成规则1', 'enabled': True}]
        with store.transaction() as conn:
            # Meeting 1: full lifecycle (main + live supplement + final supplement + minutes)
            conn.execute(
                insert(sop_v07_store.meetings).values(
                    meeting_code='mtg-db-full',
                    snapshot_id='snap-full',
                    rules=rules,
                    state={
                        'protocol': '0.8.0',
                        'meeting_info': {
                            'flight_no': 'CZ8801',
                            'flight_date': '2026-12-04',
                            'aircraft_type': 'B787-9',
                            'departure': '广州白云',
                            'arrival': '上海虹桥',
                            'crew_leader_name': '周乘务长',
                        },
                    },
                )
            )
            # Insert segments out of seq order to verify seq ascending order in detail query
            conn.execute(
                insert(sop_v07_store.segments),
                [
                    {
                        'meeting_id': 'mtg-db-full',
                        'phase': 'main',
                        'seq': 2,
                        'segment_id': 'main-0002',
                        'received_at': 1002.0,
                        'body': {'segment_id': 'main-0002', 'seq': 2, 'text': '第二句合成内容', 'speaker_id': 'Speaker1'},
                    },
                    {
                        'meeting_id': 'mtg-db-full',
                        'phase': 'main',
                        'seq': 1,
                        'segment_id': 'main-0001',
                        'received_at': 1001.0,
                        'body': {'segment_id': 'main-0001', 'seq': 1, 'text': '第一句合成内容', 'speaker_id': 'Speaker0'},
                    },
                    {
                        'meeting_id': 'mtg-db-full',
                        'phase': 'supplement',
                        'seq': 3,
                        'segment_id': 'supp-0003',
                        'received_at': 1100.0,
                        'body': {'segment_id': 'supp-0003', 'seq': 3, 'text': '补录合成内容', 'speaker_id': 'Speaker0'},
                    },
                ],
            )
            conn.execute(
                insert(sop_v07_store.tasks),
                [
                    {
                        'task_code': 'task-db-main-final',
                        'meeting_id': 'mtg-db-full',
                        'position': 1,
                        'kind': 'main_final_review',
                        'phase': 'main',
                        'phase_final': 1,
                        'target': 2,
                        'status': 'succeeded',
                        'ready_at': 1005.0,
                        'created_at': 1005.0,
                        'started_at': 1006.0,
                        'ended_at': 1015.554,
                        'result': {'covered_rule_count': 7, 'total_rule_count': 13, 'rules': []},
                    },
                    {
                        'task_code': 'task-db-supp-live',
                        'meeting_id': 'mtg-db-full',
                        'position': 2,
                        'kind': 'supplement_review',
                        'phase': 'supplement',
                        'phase_final': 0,
                        'target': 3,
                        'status': 'succeeded',
                        'ready_at': 1101.0,
                        'created_at': 1101.0,
                        'started_at': 1102.0,
                        'ended_at': 1104.0,
                        'result': {'covered_rule_count': 8, 'total_rule_count': 13, 'rules': []},
                    },
                    {
                        'task_code': 'task-db-supp-final',
                        'meeting_id': 'mtg-db-full',
                        'position': 3,
                        'kind': 'supplement_review',
                        'phase': 'supplement',
                        'phase_final': 1,
                        'target': 3,
                        'status': 'succeeded',
                        'ready_at': 1105.0,
                        'created_at': 1106.0,
                        'started_at': 1106.0,
                        'ended_at': 1112.25,
                        'result': {'covered_rule_count': 10, 'total_rule_count': 13, 'rules': []},
                    },
                    {
                        'task_code': 'task-db-minutes',
                        'meeting_id': 'mtg-db-full',
                        'position': 4,
                        'kind': 'minutes_generate',
                        'phase': 'final',
                        'phase_final': 1,
                        'target': 3,
                        'status': 'succeeded',
                        'ready_at': 1113.0,
                        'created_at': 1113.0,
                        'started_at': 1114.0,
                        'ended_at': 1130.0,
                        'result': {
                            'final_sop_coverage': {'covered_rule_count': 12, 'total_rule_count': 13, 'rules': []},
                            'minutes': {'sections': []},
                        },
                    },
                ],
            )

            # Meeting 2: retry succeeded on main_final, all failed on supplement_final, no minutes
            conn.execute(
                insert(sop_v07_store.meetings).values(
                    meeting_code='mtg-db-retry',
                    snapshot_id='snap-retry',
                    rules=rules,
                    state={
                        'protocol': '0.8.0',
                        'meeting_info': {
                            'flight_no': 'CZ6209',
                            'flight_date': '2026-12-04',
                            'aircraft_type': 'A320neo',
                            'departure': '深圳宝安',
                            'arrival': '成都天府',
                            'crew_leader_name': '陈乘务长',
                        },
                    },
                )
            )
            conn.execute(
                insert(sop_v07_store.segments).values(
                    meeting_id='mtg-db-retry',
                    phase='main',
                    seq=1,
                    segment_id='main-0001',
                    received_at=1200.0,
                    body={'segment_id': 'main-0001', 'seq': 1, 'text': '重试场景合成文本', 'speaker_id': 'Speaker0'},
                )
            )
            for task_row in (
                {
                    'task_code': 'task-retry-main-1',
                    'meeting_id': 'mtg-db-retry',
                    'position': 1,
                    'kind': 'main_final_review',
                    'phase': 'main',
                    'phase_final': 1,
                    'target': 1,
                    'status': 'succeeded',
                    'ready_at': 1201.0,
                    'created_at': 1201.0,
                    'started_at': 1202.0,
                    'ended_at': 1205.5,
                    'result': {'covered_rule_count': 6, 'total_rule_count': 13, 'rules': []},
                },
                {
                    'task_code': 'task-retry-main-2',
                    'meeting_id': 'mtg-db-retry',
                    'position': 2,
                    'kind': 'main_final_review',
                    'phase': 'main',
                    'phase_final': 1,
                    'target': 1,
                    'status': 'failed',
                    'ready_at': 1206.0,
                    'created_at': 1206.0,
                    'started_at': 1206.0,
                    'ended_at': 1207.0,
                    'error_code': 'LATE_ERROR',
                    'retryable': 0,
                },
                {
                    'task_code': 'task-retry-supp-fail',
                    'meeting_id': 'mtg-db-retry',
                    'position': 3,
                    'kind': 'supplement_review',
                    'phase': 'supplement',
                    'phase_final': 1,
                    'target': 1,
                    'status': 'failed',
                    'ready_at': 1210.0,
                    'created_at': 1210.0,
                    'started_at': 1211.0,
                    'ended_at': 1214.0,
                    'error_code': 'MODEL_OUTPUT_LIMIT',
                    'retryable': 1,
                },
            ):
                conn.execute(insert(sop_v07_store.tasks).values(**task_row))
    finally:
        store.engine.dispose()
    return dsn


def test_history_store_validation_timestamps_coverage_and_atomic_io(tmp_path: Path):
    hist_dir = tmp_path / 'history'
    store = HistoryStore(hist_dir, max_bytes=64 * 1024)

    # Validation rejects dangerous / malformed record IDs
    for bad in ('', 'db:mtg-1', '../evil', 'a..b', 'a/b', 'a\\b', '-start-dash', 'x' * 129):
        with pytest.raises(ValueError):
            store.validate_record_id(bad)
        with pytest.raises(ValueError):
            validate_record_id(bad, root_dir=hist_dir)
    assert store.validate_record_id('arch-benchmark_01.v1') == 'arch-benchmark_01.v1'

    # Required type validation in normalize_snapshot
    with pytest.raises(ValueError):
        normalize_snapshot({'meeting_id': '   ', 'rules': [], 'main_segments': [], 'supplement_segments': [], 'tasks': {}})
    with pytest.raises(ValueError):
        normalize_snapshot({'meeting_id': 'm1', 'rules': {}, 'main_segments': [], 'supplement_segments': [], 'tasks': {}})
    with pytest.raises(ValueError):
        normalize_snapshot({'meeting_id': 'm1', 'rules': [], 'main_segments': 'bad', 'supplement_segments': [], 'tasks': {}})
    with pytest.raises(ValueError):
        normalize_snapshot({'meeting_id': 'm1', 'rules': [], 'main_segments': [], 'supplement_segments': {}, 'tasks': {}})
    with pytest.raises(ValueError):
        normalize_snapshot({'meeting_id': 'm1', 'rules': [], 'main_segments': [], 'supplement_segments': [], 'tasks': []})
    with pytest.raises(ValueError):
        normalize_snapshot({'schema_version': 2, 'meeting_id': 'm1', 'rules': [], 'main_segments': [], 'supplement_segments': [], 'tasks': {}})

    # extract_stage_coverage covers primary and fallback keys
    assert extract_stage_coverage({'result': {'covered_rule_count': 7, 'total_rule_count': 13}}, 'main_final') == '7/13'
    assert extract_stage_coverage(
        {'kind': 'minutes_generate', 'result': {'sop_coverage': {'rules': [{'status': 'covered'}, {'status': 'uncovered'}]}}},
        'minutes_generate',
    ) == '1/2'
    assert extract_stage_coverage(
        {'kind': 'minutes_generate', 'result': {'sop_review': {'covered_rule_count': 11, 'total_rule_count': 13}}},
        'minutes_generate',
    ) == '11/13'
    assert extract_stage_coverage({'status': 'failed', 'result': None}, 'main_final') is None

    # First save sets schema_version=1, source='archived', created_at/updated_at; update preserves created_at and refreshes updated_at
    snap_first = _synthetic_snapshot(meeting_id='mtg-ts-1', created_at='2026-12-01T00:00:00Z', updated_at='2026-12-01T00:00:00Z')
    saved_1 = store.save_snapshot(snap_first, record_id='arch-ts-1', notes='首次保存')
    assert saved_1['schema_version'] == 1
    assert saved_1['source'] == 'archived'
    assert saved_1['created_at'] == '2026-12-01T00:00:00Z'

    snap_second = _synthetic_snapshot(meeting_id='mtg-ts-1')  # No explicit created_at / updated_at
    saved_2 = store.save_snapshot(snap_second, record_id='arch-ts-1', notes='更新备注')
    assert saved_2['created_at'] == '2026-12-01T00:00:00Z'
    assert saved_2['updated_at'] != '2026-12-01T00:00:00Z'
    assert saved_2['notes'] == '更新备注'

    # Importing a db:-prefixed export without record_id override auto-generates safe arch-* ID
    db_exported = _synthetic_snapshot(meeting_id='mtg:export/1', record_id='db:mtg:export/1')
    db_exported['source'] = 'db'
    saved_import = store.save_snapshot(db_exported, pinned=True)
    assert saved_import['record_id'].startswith('arch-')
    assert saved_import['source'] == 'archived'
    assert saved_import['pinned'] is True

    # Corrupt JSON file is safely skipped by list_summaries
    (hist_dir / 'corrupt-file.json').write_text('{broken-json', encoding='utf-8')
    summaries = store.list_summaries()
    assert {item['record_id'] for item in summaries} == {'arch-ts-1', saved_import['record_id']}

    summary = summarize_snapshot(saved_2)
    assert summary['main_cov'] == '7/13'
    assert summary['supplement_cov'] == '10/13'
    assert summary['final_cov'] == '12/13'
    assert summary['main_ms'] == 9554
    assert summary['has_minutes'] is True

    # Delete and size limit check
    assert store.delete_snapshot('arch-ts-1') is True
    assert store.delete_snapshot('arch-ts-1') is False
    assert store.get_snapshot('arch-ts-1') is None

    tiny_store = HistoryStore(tmp_path / 'tiny', max_bytes=128)
    with pytest.raises(SnapshotTooLargeError):
        tiny_store.save_snapshot(_synthetic_snapshot(meeting_id='mtg-big'), record_id='arch-big')


def test_readonly_db_reader_sop_meetings_and_detail(tmp_path: Path):
    # When SOP tables are missing in a QA-only database
    qa_only_dsn = _seed_qa_db(tmp_path / 'qa_only.db')
    qa_reader = DatabaseReader(qa_only_dsn)
    try:
        res = qa_reader.list_sop_meetings()
        assert res == {'connected': True, 'items': [], 'detail': 'SOP 会议表尚未初始化'}
        assert qa_reader.get_sop_meeting_detail('any') is None
    finally:
        qa_reader.close()

    # With seeded SOP tables
    sop_dsn = _seed_sop_db(tmp_path / 'sop_readonly.db')
    reader = DatabaseReader(sop_dsn)
    try:
        with pytest.raises(OperationalError):
            with reader._engine.begin() as conn:
                conn.execute(text('DELETE FROM icc_ai_sop_meeting'))

        listed = reader.list_sop_meetings()
        assert listed['connected'] is True
        by_id = {item['meeting_id']: item for item in listed['items']}
        assert set(by_id) == {'mtg-db-full', 'mtg-db-retry'}

        full_item = by_id['mtg-db-full']
        assert full_item['record_id'] == 'db:mtg-db-full'
        assert full_item['source'] == 'db'
        assert full_item['pinned'] is False
        assert full_item['main_segment_count'] == 2
        assert full_item['supplement_segment_count'] == 1
        assert full_item['main_cov'] == '7/13'
        assert full_item['supplement_cov'] == '10/13'
        assert full_item['final_cov'] == '12/13'
        assert full_item['main_ms'] == 9554
        assert full_item['supplement_ms'] == 6250
        assert full_item['minutes_ms'] == 16000
        assert full_item['has_minutes'] is True
        assert full_item['status'] == 'succeeded'
        assert full_item['route'] == '广州白云 → 上海虹桥'

        retry_item = by_id['mtg-db-retry']
        assert retry_item['main_cov'] == '6/13'
        assert retry_item['supplement_cov'] is None
        assert retry_item['final_cov'] is None
        assert retry_item['has_minutes'] is False
        assert retry_item['status'] == 'failed'

        detail = reader.get_sop_meeting_detail('mtg-db-full')
        assert detail is not None
        assert detail['schema_version'] == 1
        assert detail['record_id'] == 'db:mtg-db-full'
        assert detail['source'] == 'db'
        assert [s['seq'] for s in detail['main_segments']] == [1, 2]
        assert [s['seq'] for s in detail['supplement_segments']] == [3]
        assert detail['tasks']['main_final']['processing_duration_ms'] == 9554
        assert detail['tasks']['supplement_final']['task_id'] == 'task-db-supp-final'
        assert detail['tasks']['minutes_generate']['result']['final_sop_coverage']['covered_rule_count'] == 12

        retry_detail = reader.get_sop_meeting_detail('mtg-db-retry')
        assert retry_detail is not None
        assert retry_detail['tasks']['main_final']['status'] == 'succeeded'
        assert retry_detail['tasks']['supplement_final']['status'] == 'failed'
        assert retry_detail['tasks']['supplement_final']['error_code'] == 'MODEL_OUTPUT_LIMIT'
        assert retry_detail['tasks']['minutes_generate'] is None

        assert reader.get_sop_meeting_detail('missing-mtg') is None
    finally:
        reader.close()


def test_console_config_history_dir_env_resolution(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv('CONSOLE_UPLOAD_DIR', str(tmp_path / 'data' / 'uploads'))
    monkeypatch.delenv('CONSOLE_HISTORY_DIR', raising=False)
    cfg_default = ConsoleConfig.from_env()
    assert cfg_default.history_dir == tmp_path / 'data' / 'history'

    explicit = tmp_path / 'custom-history'
    monkeypatch.setenv('CONSOLE_HISTORY_DIR', str(explicit))
    cfg_explicit = ConsoleConfig.from_env()
    assert cfg_explicit.history_dir == explicit


def test_sop_history_bff_endpoints_merge_sort_filter_archive_and_auth(tmp_path: Path):
    sop_dsn = _seed_sop_db(tmp_path / 'sop_bff.db')
    history_dir = tmp_path / 'history'
    store = HistoryStore(history_dir)

    # Seed 3 pinned benchmark snapshots sharing exact updated_at + 1 archive shadowing mtg-db-full
    same_ts = '2026-12-04T06:00:00.000Z'
    for idx in ('03', '01', '02'):
        store.save_snapshot(
            _synthetic_snapshot(
                meeting_id=f'bench-{idx}',
                title=f'标杆样本-{idx}',
                pinned=True,
                flight_no=f'CZ90{idx}',
                created_at=same_ts,
                updated_at=same_ts,
                final_cov=(13, 13) if idx != '02' else None,
            ),
            record_id=f'arch-benchmark-{idx}',
        )
    # Archive that shares meeting_id='mtg-db-full' so it overrides the DB row
    store.save_snapshot(
        _synthetic_snapshot(
            meeting_id='mtg-db-full',
            title='归档覆盖版本',
            notes='人工标杆备注',
            pinned=False,
            flight_no='CZ8801',
            created_at='2026-12-04T09:00:00.000Z',
            updated_at='2026-12-04T09:00:00.000Z',
        ),
        record_id='arch-mtg-db-full',
    )

    cfg = ConsoleConfig(
        database_url=sop_dsn,
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=history_dir,
        access_password='history-pass',
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        # Protected behind passcode auth
        assert client.get('/api/sop/history').status_code == 401
        assert client.get('/api/sop/history/arch-benchmark-01').status_code == 401
        assert client.post('/api/sop/history/archive', json={}).status_code == 401
        assert client.delete('/api/sop/history/arch-benchmark-01').status_code == 401

        assert client.post('/api/auth/login', json={'passcode': 'history-pass'}).status_code == 200

        # List all: pinned benchmark 01/02/03 first in stable ascending record_id order,
        # then non-pinned sorted by updated_at desc, with mtg-db-full deduplicated!
        resp = client.get('/api/sop/history')
        assert resp.status_code == 200
        body = resp.json()
        assert body['db_connected'] is True
        assert body['archived_count'] == 4
        assert body['db_count'] == 1  # mtg-db-full shadowed by archived; mtg-db-retry remains
        assert body['total'] == 5
        assert [item['record_id'] for item in body['items']] == [
            'arch-benchmark-01',
            'arch-benchmark-02',
            'arch-benchmark-03',
            'arch-mtg-db-full',
            'db:mtg-db-retry',
        ]
        assert body['items'][3]['source'] == 'archived'
        assert body['items'][3]['title'] == '归档覆盖版本'

        # Filtering: source, has_minutes, q, limit
        only_db = client.get('/api/sop/history?source=db').json()
        assert only_db['total'] == 1
        assert [i['record_id'] for i in only_db['items']] == ['db:mtg-db-retry']

        only_min = client.get('/api/sop/history?has_minutes=true').json()
        assert [i['record_id'] for i in only_min['items']] == [
            'arch-benchmark-01',
            'arch-benchmark-03',
            'arch-mtg-db-full',
        ]

        q_notes = client.get('/api/sop/history?q=人工标杆备注').json()
        assert [i['record_id'] for i in q_notes['items']] == ['arch-mtg-db-full']

        q_flight = client.get('/api/sop/history?q=cz6209').json()
        assert [i['record_id'] for i in q_flight['items']] == ['db:mtg-db-retry']

        limited = client.get('/api/sop/history?limit=2').json()
        assert len(limited['items']) == 2
        assert limited['total'] == 5

        # Custom target mode disables local DB read while still returning archived snapshots
        custom_resp = client.get('/api/sop/history', headers={'X-Target-Url': 'https://remote.example:8443'}).json()
        assert custom_resp['db_connected'] is False
        assert '自定义目标环境' in custom_resp['db_detail']
        assert custom_resp['db_count'] == 0
        assert custom_resp['archived_count'] == 4
        assert all(item['source'] == 'archived' for item in custom_resp['items'])

        # Detail GET for archived, DB, custom-target error, invalid ID, and 404
        assert client.get('/api/sop/history/arch-benchmark-01').json()['meeting_id'] == 'bench-01'
        assert client.get('/api/sop/history/db:mtg-db-retry').json()['tasks']['main_final']['status'] == 'succeeded'
        assert client.get(
            '/api/sop/history/db:mtg-db-retry',
            headers={'X-Target-Url': 'https://remote.example:8443'},
        ).status_code == 400
        assert client.get('/api/sop/history/..%2Fsecret').status_code == 400
        assert client.get('/api/sop/history/db:..%2Fbad').status_code == 400
        assert client.get('/api/sop/history/arch-missing').status_code == 404
        assert client.get('/api/sop/history/db:missing').status_code == 404

        # Archive from DB meeting ID
        arch_db = client.post(
            '/api/sop/history/archive',
            json={'from_db_meeting_id': 'mtg-db-retry', 'title': '重试归档', 'notes': '含失败阶段', 'pinned': True},
        )
        assert arch_db.status_code == 200
        arch_db_data = arch_db.json()
        assert arch_db_data['ok'] is True
        assert arch_db_data['record_id'] == 'arch-mtg-db-retry'
        assert arch_db_data['item']['source'] == 'archived'
        assert arch_db_data['item']['pinned'] is True
        assert arch_db_data['snapshot']['tasks']['supplement_final']['error_code'] == 'MODEL_OUTPUT_LIMIT'

        # After archiving mtg-db-retry, db_count becomes 0
        after_arch = client.get('/api/sop/history').json()
        assert after_arch['archived_count'] == 5
        assert after_arch['db_count'] == 0

        # Custom target blocks archiving from local DB
        assert client.post(
            '/api/sop/history/archive',
            json={'from_db_meeting_id': 'mtg-db-retry'},
            headers={'X-Target-Url': 'https://remote.example:8443'},
        ).status_code == 400

        # Archive/import via snapshot JSON + idempotent overwrite
        imported_snap = _synthetic_snapshot(meeting_id='mtg-imported-99', flight_no='CZ7777')
        imp_resp = client.post(
            '/api/sop/history/archive',
            json={'snapshot': imported_snap, 'record_id': 'arch-imported-99', 'pinned': False, 'notes': '导入v1'},
        )
        assert imp_resp.status_code == 200
        assert imp_resp.json()['record_id'] == 'arch-imported-99'

        # Reject invalid payload & > 10 MiB payload (both Content-Length and streamed body)
        assert client.post('/api/sop/history/archive', json={'snapshot': {'meeting_id': ''}}).status_code == 400
        assert client.post(
            '/api/sop/history/archive',
            json={'snapshot': imported_snap, 'record_id': 'db:illegal'},
        ).status_code == 400
        assert client.post(
            '/api/sop/history/archive',
            content=b'{}',
            headers={'Content-Type': 'application/json', 'Content-Length': str(10 * 1024 * 1024 + 1)},
        ).status_code == 413
        oversized_payload = ('{"snapshot":{"meeting_id":"m1","notes":"' + ('x' * (10 * 1024 * 1024 + 100)) + '"}}').encode('utf-8')
        assert client.post(
            '/api/sop/history/archive',
            content=oversized_payload,
            headers={'Content-Type': 'application/json'},
        ).status_code == 413

        # Delete rules: db:* rejected (400), traversal rejected (400), missing (404), archived deleted (200)
        assert client.delete('/api/sop/history/db:mtg-db-retry').status_code == 400
        assert client.delete('/api/sop/history/..%2Fbad').status_code == 400
        assert client.delete('/api/sop/history/arch-never-existed').status_code == 404

        del_resp = client.delete('/api/sop/history/arch-imported-99')
        assert del_resp.status_code == 200
        assert del_resp.json() == {'ok': True, 'deleted': 'arch-imported-99'}
        assert client.get('/api/sop/history/arch-imported-99').status_code == 404


# ── 6. AI Risk Interpretation Presets & Proxy ───────────────────────────────


def test_risk_presets_are_synthetic_and_match_openapi_schema():
    presets = get_risk_presets()
    assert len(presets) == 4
    assert len({p['id'] for p in presets}) == 4

    allowed_top = {'request_id', 'flight', 'rule', 'factors'}
    allowed_flight = {'flight_no', 'flight_date', 'flight_id', 'departure', 'arrival', 'aircraft_type', 'data_as_of'}
    allowed_rule = {'rule_id', 'rule_name', 'combination_logic', 'ai_prompt', 'knowledge_content'}
    allowed_factor = {'factor_code', 'factor_name', 'matched_conditions', 'source_data'}

    for preset in presets:
        payload = preset['payload']
        assert set(payload.keys()) <= allowed_top
        flight = payload['flight']
        assert set(flight.keys()) <= allowed_flight
        assert flight['flight_no'].startswith('SYN')
        assert len(flight['flight_date']) == 10

        rule = payload['rule']
        assert set(rule.keys()) <= allowed_rule
        assert rule['rule_id'].strip()
        assert rule['rule_name'].strip()
        assert rule['ai_prompt'].strip()
        if 'combination_logic' in rule:
            assert rule['combination_logic'] in ('AND', 'OR')

        factors = payload['factors']
        assert 1 <= len(factors) <= 20
        for factor in factors:
            assert set(factor.keys()) <= allowed_factor
            assert factor['factor_name'].strip()
            sd = factor['source_data']
            assert isinstance(sd, (dict, list)) and len(sd) >= 1

    # Preset 1: AND + nested object/array + AT3/L4 (95) + AT4/R4 (70) + manual
    p1 = presets[0]['payload']
    assert p1['rule']['combination_logic'] == 'AND'
    assert isinstance(p1['factors'][0]['source_data'], dict)
    assert isinstance(p1['factors'][0]['source_data']['组员明细'], list)
    assert '客舱乘务员手册' in (p1['rule']['knowledge_content'] or '')
    p1_raw = json.dumps(p1, ensure_ascii=False)
    for token in ('AT3', 'L4', '95', 'AT4', 'R4', '70'):
        assert token in p1_raw

    # Preset 2: SINGLE (combination_logic omitted) + array source_data + knowledge_content None
    p2 = presets[1]['payload']
    assert 'combination_logic' not in p2['rule']
    assert p2['rule']['knowledge_content'] is None
    assert isinstance(p2['factors'][0]['source_data'], list)
    p2_raw = json.dumps(p2, ensure_ascii=False)
    for token in ('51A', '61C', '担架'):
        assert token in p2_raw

    # Preset 3: OR + multi-paragraph manual + 28 kt / 1200 m + turbulence
    p3 = presets[2]['payload']
    assert p3['rule']['combination_logic'] == 'OR'
    assert '\n\n' in (p3['rule']['knowledge_content'] or '')
    p3_raw = json.dumps(p3, ensure_ascii=False)
    for token in ('28', '1200', '颠簸'):
        assert token in p3_raw

    # Preset 4: AND + omitted factor_code + SIM-DEF-01 / 32B / 2号烤箱
    p4 = presets[3]['payload']
    assert p4['rule']['combination_logic'] == 'AND'
    assert all('factor_code' not in f for f in p4['factors'])
    p4_raw = json.dumps(p4, ensure_ascii=False)
    for token in ('SIM-DEF-01', '32B', '2号烤箱'):
        assert token in p4_raw


def test_risk_config_presets_and_interpret_proxy_strict_token_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv('CONSOLE_RISK_TOKEN', 'env-risk-secret-123')
    env_cfg = ConsoleConfig.from_env()
    assert env_cfg.risk_token == 'env-risk-secret-123'

    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                'method': request.method,
                'url': str(request.url),
                'auth': request.headers.get('authorization'),
            }
        )
        body = json.loads(request.content) if request.content else {}
        if body.get('request_id') == 'trigger-timeout':
            raise httpx.ReadTimeout('simulated upstream timeout')
        if body.get('request_id') == 'trigger-connect-error':
            raise httpx.ConnectError('simulated connect error')
        if request.headers.get('authorization') is None:
            return httpx.Response(
                401,
                json={
                    'code': 'UNAUTHENTICATED',
                    'message': '缺少 Risk 服务凭证。',
                    'request_id': body.get('request_id', 'req-401'),
                    'retryable': False,
                },
            )
        if body.get('request_id') == 'trigger-422':
            return httpx.Response(
                422,
                json={
                    'code': 'INVALID_REQUEST',
                    'message': 'factors 不能为空。',
                    'request_id': 'trigger-422',
                    'retryable': False,
                },
            )
        return httpx.Response(
            200,
            json={
                'request_id': body.get('request_id', 'req-ok'),
                'rule_id': body['rule']['rule_id'],
                'flight_no': body['flight']['flight_no'],
                'flight_date': body['flight']['flight_date'],
                'data_as_of': body['flight'].get('data_as_of'),
                'risk_summary': '合成风险摘要。',
                'briefing_points': ['合成宣讲要点一。'],
                'references': [],
                'knowledge_truncated': False,
                'processing_duration_ms': 1850,
            },
        )

    # Case A: risk_token configured in default env
    cfg_with_risk = ConsoleConfig(
        api_base_url='https://ingress:8443',
        sop_token='sop-only-token',
        qa_token='qa-only-token',
        risk_token='risk-secret-token',
        access_password='console-pass',
        upload_dir=str(tmp_path / 'uploads_a'),
        allowed_target_origins=('http://192.168.16.69:18117',),
        allow_insecure_tls=True,
    )
    app_a = create_app(cfg_with_risk, transport=httpx.MockTransport(handler))
    with TestClient(app_a) as client:
        # /api/config exposes has_risk_token=True without leaking secret
        cfg_resp = client.get('/api/config')
        assert cfg_resp.status_code == 200
        assert 'risk-secret-token' not in cfg_resp.text
        assert cfg_resp.json()['default_env']['has_risk_token'] is True

        # Passcode protection applies to /api/risk/*
        assert client.get('/api/risk/presets').status_code == 401
        assert client.post('/api/risk/interpret', json={}).status_code == 401

        assert client.post('/api/auth/login', json={'passcode': 'console-pass'}).status_code == 200

        presets_resp = client.get('/api/risk/presets')
        assert presets_resp.status_code == 200
        presets = presets_resp.json()['presets']
        assert len(presets) == 4

        # Default env uses cfg.risk_token and passes through 200 + JSON directly
        sample_payload = presets[0]['payload']
        ok_resp = client.post('/api/risk/interpret', json=sample_payload)
        assert ok_resp.status_code == 200
        assert ok_resp.json()['risk_summary'] == '合成风险摘要。'
        assert ok_resp.json()['processing_duration_ms'] == 1850
        assert captured[-1]['url'] == 'https://ingress:8443/api/v1/risk/interpret'
        assert captured[-1]['auth'] == 'Bearer risk-secret-token'

        # Passes through upstream 422 status code & Problem JSON directly
        err422 = client.post('/api/risk/interpret', json={**sample_payload, 'request_id': 'trigger-422'})
        assert err422.status_code == 422
        assert err422.json()['code'] == 'INVALID_REQUEST'
        assert err422.json()['retryable'] is False

        # Custom target env uses X-Target-Risk-Token ONLY (does NOT fall back to X-Target-Sop-Token or cfg.risk_token)
        custom_ok = client.post(
            '/api/risk/interpret',
            json=sample_payload,
            headers={
                'X-Target-Url': 'http://192.168.16.69:18117',
                'X-Target-Sop-Token': 'custom-sop-tok',
                'X-Target-Risk-Token': 'custom-risk-tok',
                'X-Target-Verify-Tls': 'false',
            },
        )
        assert custom_ok.status_code == 200
        assert captured[-1]['url'] == 'http://192.168.16.69:18117/api/v1/risk/interpret'
        assert captured[-1]['auth'] == 'Bearer custom-risk-tok'

        # Custom target env falls back to X-Target-Sop-Token when X-Target-Risk-Token is omitted
        custom_fallback = client.post(
            '/api/risk/interpret',
            json=sample_payload,
            headers={
                'X-Target-Url': 'http://192.168.16.69:18117',
                'X-Target-Sop-Token': 'custom-sop-tok',
            },
        )
        assert custom_fallback.status_code == 200
        assert captured[-1]['auth'] == 'Bearer custom-sop-tok'

        custom_no_tok = client.post(
            '/api/risk/interpret',
            json=sample_payload,
            headers={
                'X-Target-Url': 'http://192.168.16.69:18117',
            },
        )
        assert custom_no_tok.status_code == 401
        assert custom_no_tok.json()['code'] == 'UNAUTHENTICATED'
        assert captured[-1]['auth'] is None

        # Upstream timeout -> 504 retryable; connect error -> 502 retryable; bad target/JSON -> 400
        timeout_resp = client.post('/api/risk/interpret', json={**sample_payload, 'request_id': 'trigger-timeout'})
        assert timeout_resp.status_code == 504
        assert timeout_resp.json()['retryable'] is True

        conn_resp = client.post('/api/risk/interpret', json={**sample_payload, 'request_id': 'trigger-connect-error'})
        assert conn_resp.status_code == 502
        assert conn_resp.json()['retryable'] is True

        assert client.post('/api/risk/interpret', content=b'not-json', headers={'Content-Type': 'application/json'}).status_code == 400
        assert client.post('/api/risk/interpret', json=sample_payload, headers={'X-Target-Url': 'ftp://bad'}).status_code == 400

    # Case B: default env WITHOUT risk_token falls back to sop_token (and has_risk_token reflects effective token)
    cfg_no_risk = ConsoleConfig(
        api_base_url='https://ingress:8443',
        sop_token='sop-only-token',
        qa_token='qa-only-token',
        risk_token='',
        upload_dir=str(tmp_path / 'uploads_b'),
    )
    app_b = create_app(cfg_no_risk, transport=httpx.MockTransport(handler))
    with TestClient(app_b) as client:
        assert client.get('/api/config').json()['default_env']['has_risk_token'] is True
        fallback_resp = client.post('/api/risk/interpret', json=get_risk_presets()[0]['payload'])
        assert fallback_resp.status_code == 200
        assert captured[-1]['auth'] == 'Bearer sop-only-token'

    # Case C: default env with neither risk_token nor sop_token sends no Authorization header
    cfg_empty = ConsoleConfig(
        api_base_url='https://ingress:8443',
        sop_token='',
        qa_token='qa-only-token',
        risk_token='',
        upload_dir=str(tmp_path / 'uploads_c'),
    )
    app_c = create_app(cfg_empty, transport=httpx.MockTransport(handler))
    with TestClient(app_c) as client:
        assert client.get('/api/config').json()['default_env']['has_risk_token'] is False
        no_tok_resp = client.post('/api/risk/interpret', json=get_risk_presets()[0]['payload'])
        assert no_tok_resp.status_code == 401
        assert no_tok_resp.json()['code'] == 'UNAUTHENTICATED'
        assert captured[-1]['auth'] is None


def test_qa_and_risk_history_bff_list_archive_detail_and_delete(tmp_path):
    from sqlalchemy import create_engine, insert
    from preflight_ai.platform import qa_turn_store, risk_store

    db_file = tmp_path / 'console_hist.sqlite'
    engine = create_engine(f'sqlite:///{db_file.as_posix()}')
    qa_turn_store.metadata.create_all(engine)
    risk_store.metadata.create_all(engine)

    sid = '11111111-1111-4111-8111-111111111111'
    with engine.begin() as conn:
        conn.execute(insert(qa_turn_store.faq_snapshots).values(etag='etag-test', items=[]))
        conn.execute(insert(qa_turn_store.sessions).values(session_code=sid, position=1))
        conn.execute(
            insert(qa_turn_store.turns).values(
                session_id=sid,
                request_id='qa-req-1',
                question='舱门双人制如何执行？',
                position=1,
                status='supported',
                created_at=1700000100.0,
                deadline=1700000200.0,
                faq_etag='etag-test',
                events=[
                    ['progress', {'stage': 'document_search'}],
                    [
                        'done',
                        {
                            'request_id': 'qa-req-1',
                            'status': 'supported',
                            'answer': '两人面向舱门 1 米内执行检查复述。[1]',
                            'sources': [{'type': 'document', 'document_id': 'd1', 'version': 'v1', 'title': '手册.pdf', 'quote': '两人面向舱门'}],
                            'uncovered': [],
                        },
                    ],
                ],
            )
        )
        conn.execute(
            insert(risk_store.risk_runs).values(
                run_id='risk-run-01',
                request_id='risk-req-01',
                rule_id='rule-door',
                rule_name='舱门协作',
                flight_no='SYN3102',
                flight_date='2026-12-07',
                status='succeeded',
                http_status=200,
                knowledge_truncated=False,
                processing_duration_ms=2100,
                request_payload=get_risk_presets()[0]['payload'],
                response_payload={
                    'request_id': 'risk-req-01',
                    'rule_id': 'rule-door',
                    'flight_no': 'SYN3102',
                    'flight_date': '2026-12-07',
                    'data_as_of': None,
                    'risk_summary': '双人协作摘要',
                    'briefing_points': ['要点一'],
                    'references': ['《手册》3.3.1.5'],
                    'knowledge_truncated': False,
                    'processing_duration_ms': 2100,
                },
                created_at=1700000300.0,
            )
        )
    engine.dispose()

    cfg = ConsoleConfig(
        api_base_url='https://ingress:8443',
        sop_token='tok',
        database_url=f'sqlite:///{db_file.as_posix()}',
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=tmp_path / 'history',
    )
    app = create_app(cfg, transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={})))
    with TestClient(app) as client:
        # QA list from DB -> detail -> archive as benchmark -> dedup -> delete
        qa_list = client.get('/api/qa/history').json()
        assert qa_list['db_connected'] is True
        assert qa_list['db_count'] == 1
        assert qa_list['items'][0]['record_id'] == f'db:{sid}'

        qa_detail = client.get(f'/api/qa/history/db:{sid}').json()
        assert qa_detail['turns'][0]['answer'].startswith('两人面向舱门')

        qa_arch = client.post(
            '/api/qa/history/archive',
            json={'from_db_session_id': sid, 'title': 'QA 标杆 1', 'pinned': True},
        )
        assert qa_arch.status_code == 200
        qa_rid = qa_arch.json()['record_id']

        qa_after = client.get('/api/qa/history').json()
        assert qa_after['archived_count'] == 1
        assert qa_after['db_count'] == 0  # deduped with archived benchmark

        assert client.delete(f'/api/qa/history/db:{sid}').status_code == 400
        assert client.delete(f'/api/qa/history/{qa_rid}').status_code == 200

        # Risk list from DB -> detail -> archive as benchmark -> dedup -> delete
        risk_list = client.get('/api/risk/history').json()
        assert risk_list['db_connected'] is True
        assert risk_list['db_count'] == 1
        assert risk_list['items'][0]['record_id'] == 'db:risk-run-01'

        risk_detail = client.get('/api/risk/history/db:risk-run-01').json()
        assert risk_detail['response_payload']['risk_summary'] == '双人协作摘要'

        risk_arch = client.post(
            '/api/risk/history/archive',
            json={'from_db_run_id': 'risk-run-01', 'title': 'Risk 标杆 1', 'pinned': True},
        )
        assert risk_arch.status_code == 200
        risk_rid = risk_arch.json()['record_id']

        risk_after = client.get('/api/risk/history').json()
        assert risk_after['archived_count'] == 1
        assert risk_after['db_count'] == 0

        assert client.delete('/api/risk/history/db:risk-run-01').status_code == 400
        assert client.delete(f'/api/risk/history/{risk_rid}').status_code == 200

        # Lightweight /api/history/counts endpoint matches drawer totals
        counts = client.get('/api/history/counts').json()
        assert counts['qa'] == 1
        assert counts['risk'] == 1
        assert counts['db_connected'] is True


def test_console_security_hardening_ssrf_session_csrf_files_and_counts(tmp_path: Path):
    import hashlib
    import hmac

    seen_verify: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_verify.append(str(request.url))
        if str(request.url).endswith('/healthz'):
            return httpx.Response(200, json={'status': 'ok'})
        return httpx.Response(200, json={'ok': True})

    cfg = ConsoleConfig(
        api_base_url='https://ingress.internal:8443',
        api_verify_tls=True,
        sop_token='sop-tok',
        access_password='strong-pass-999',
        callback_secret='cb-hmac-secret',
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=tmp_path / 'history',
        allowed_target_origins=('http://192.168.16.69:18117',),
    )
    app = create_app(cfg, transport=httpx.MockTransport(handler))
    with TestClient(app) as client:
        # 1. /api/config redacts internal hostnames when unauthenticated
        unauth_cfg = client.get('/api/config').json()
        assert unauth_cfg['authenticated'] is False
        assert unauth_cfg['default_env']['api_base_url'] == ''
        assert unauth_cfg['default_env']['file_host_origin'] == ''

        # 2. Cross-origin CSRF rejected with 403
        csrf_resp = client.post(
            '/api/auth/login',
            json={'passcode': 'strong-pass-999'},
            headers={'Origin': 'https://evil.attacker.example'},
        )
        assert csrf_resp.status_code == 403

        # 3. Random session token is revoked server-side on logout (replay fails with 401)
        login_resp = client.post('/api/auth/login', json={'passcode': 'strong-pass-999'})
        assert login_resp.status_code == 200
        leaked_cookie = login_resp.cookies.get('console_session')
        assert leaked_cookie and len(leaked_cookie) >= 32
        assert client.get('/api/config').json()['default_env']['api_base_url'] == 'https://ingress.internal:8443'

        assert client.post('/api/auth/logout').status_code == 200
        # Attempting to replay the revoked cookie must fail
        replay = client.get('/api/sop/presets', headers={'Cookie': f'console_session={leaked_cookie}'})
        assert replay.status_code == 401

        # Re-login cleanly for remaining checks
        assert client.post('/api/auth/login', json={'passcode': 'strong-pass-999'}).status_code == 200

        # 4. SSRF protection blocks metadata / link-local / loopback X-Target-Url while keeping allowlisted LAN 192.168.16.69
        for bad_target in (
            'http://169.254.169.254',
            'http://127.0.0.1:8080',
            'http://[::1]:8080',
            'http://localhost:18095',
        ):
            r_ssrf = client.get('/api/sop/tasks/task-1', headers={'X-Target-Url': bad_target})
            assert r_ssrf.status_code == 403
            assert r_ssrf.json()['code'] == 'TARGET_NOT_ALLOWED'

        r_lan = client.get('/api/sop/tasks/task-1', headers={'X-Target-Url': 'http://192.168.16.69:18117'})
        assert r_lan.status_code == 200

        # 5. Callback HMAC verification requires fresh X-Signature-Timestamp when callback_secret is set
        import time as _time

        raw_cb = b'{"event_type":"main_final"}'
        assert client.post('/api/callbacks/sop', content=raw_cb, headers={'Content-Type': 'application/json'}).status_code == 401
        ts = str(int(_time.time()))
        sig = hmac.new(b'cb-hmac-secret', ts.encode('utf-8') + b'.' + raw_cb, hashlib.sha256).hexdigest()
        ok_cb = client.post(
            '/api/callbacks/sop',
            content=raw_cb,
            headers={
                'Content-Type': 'application/json',
                'X-Signature': f'sha256={sig}',
                'X-Signature-Timestamp': ts,
            },
        )
        assert ok_cb.status_code == 200

        # 6. /files/{key} requires console auth when file_token is unset
        assert client.post('/api/auth/logout').status_code == 200
        unauth_file = client.get('/files/' + 'a' * 32 + '-' + 'b' * 64 + '.txt')
        assert unauth_file.status_code == 401

        # 7. Login brute-force rate limit triggers 429 after 10 failures
        for _ in range(10):
            assert client.post('/api/auth/login', json={'passcode': 'bad'}).status_code == 401
        r429 = client.post('/api/auth/login', json={'passcode': 'bad'})
        assert r429.status_code == 429
        assert 'retry-after' in r429.headers


def test_db_reader_postgresql_dialect_projections_register_subquery_columns():
    from sqlalchemy import func, select
    from sqlalchemy.dialects import mysql, postgresql

    from preflight_ai.platform.qa_turn_store import turns as qa_turns
    from preflight_ai.platform.risk_store import risk_runs
    from tools.test_console.db_reader import (
        _build_qa_edge_turns_query,
        _build_sop_stage_query,
        _risk_summary_projection_cols,
    )

    pg_dialect = postgresql.dialect()
    mysql_dialect = mysql.dialect()

    # 1. SOP stage subquery preserves all projected columns & compares integer phase_final != 0 (never boolean true)
    sop_stmt = _build_sop_stage_query(['mtg-1'], dialect='postgresql')
    sop_cols = set(sop_stmt.selected_columns.keys())
    assert {'has_result_obj', 'cov_covered', 'cov_total', 'fallback_result', 'rn'}.issubset(sop_cols)
    sop_sql = str(sop_stmt.compile(dialect=pg_dialect, compile_kwargs={'literal_binds': True}))
    assert 'phase_final != 0' in sop_sql
    assert 'phase_final = true' not in sop_sql.lower()
    for col_name in ('has_result_obj', 'cov_covered', 'cov_total', 'fallback_result'):
        assert f'AS {col_name}' in sop_sql

    # 2. QA edge-turns subquery registers done_status and compiles cleanly under PG dialect
    qa_stmt, done_sources_col = _build_qa_edge_turns_query(['sid-1'], dialect='postgresql')
    qa_cols = set(qa_stmt.selected_columns.keys())
    assert {'session_id', 'question', 'status', 'done_status', 'rn_asc', 'rn_desc'}.issubset(qa_cols)
    qa_sql = str(qa_stmt.compile(dialect=pg_dialect, compile_kwargs={'literal_binds': True}))
    assert 'AS done_status' in qa_sql
    src_stmt = select(qa_turns.c.session_id, func.coalesce(func.sum(done_sources_col), 0).label('source_count'))
    src_sql = str(src_stmt.compile(dialect=pg_dialect, compile_kwargs={'literal_binds': True}))
    assert 'jsonb_array_length' in src_sql

    # 3. Risk summary PG projection registers all 4 labeled JSONB columns
    risk_cols = _risk_summary_projection_cols('postgresql')
    risk_stmt = select(risk_runs.c.run_id, *risk_cols)
    assert {'combination_logic', 'factor_count', 'point_count', 'reference_count'}.issubset(
        set(risk_stmt.selected_columns.keys())
    )
    risk_sql = str(risk_stmt.compile(dialect=pg_dialect, compile_kwargs={'literal_binds': True}))
    for col_name in ('combination_logic', 'factor_count', 'point_count', 'reference_count'):
        assert f'AS {col_name}' in risk_sql

    # 4. Default non-SQLite dialect (is_sqlite=False) compiles cleanly for MySQL/OceanBase
    mysql_sop = _build_sop_stage_query(['mtg-1'], is_sqlite=False)
    mysql_sop_sql = str(mysql_sop.compile(dialect=mysql_dialect, compile_kwargs={'literal_binds': True}))
    assert 'JSON_EXTRACT' in mysql_sop_sql
    mysql_qa, mysql_src_col = _build_qa_edge_turns_query(['sid-1'], is_sqlite=False)
    mysql_src_sql = str(select(mysql_src_col).compile(dialect=mysql_dialect, compile_kwargs={'literal_binds': True}))
    assert 'JSON_LENGTH' in mysql_src_sql
    mysql_risk_sql = str(
        select(risk_runs.c.run_id, *_risk_summary_projection_cols(False)).compile(
            dialect=mysql_dialect, compile_kwargs={'literal_binds': True}
        )
    )
    assert 'JSON_LENGTH' in mysql_risk_sql


def test_db_reader_list_documents_ignores_superseded_versions_and_uses_dynamic_chunk_limit(tmp_path: Path):
    db_path = tmp_path / 'qa_versions.db'
    dsn = f'sqlite:///{db_path.as_posix()}'
    turn_store = TurnStore(dsn, initialize=True)
    index_store = IndexStore(dsn, initialize=True)
    try:
        # v1 (superseded) contains a huge 1500-char chunk; v2 (active) contains a 650-char and 400-char chunk
        assert index_store.sync_item(
            {
                'document_id': 'doc-ver-01',
                'operation': 'create',
                'version': 'v1',
                'file_name': 'v1.txt',
                'file_url': 'http://files.local/v1.txt',
                'category': '测试手册',
            }
        )['result'] == 'ok'
        assert index_store.sync_item({'document_id': 'doc-ver-01', 'operation': 'enable', 'version': 'v2'})['result'] == 'ok'
        claim1 = index_store.claim(lease_seconds=60)
        assert claim1 is not None
        assert index_store.finish(
            claim1,
            records=[{'quote': '甲' * 1500, 'locator': {'page': 1}, 'terms': ' 甲 '}],
            actual_format='txt',
        ) is True

        # Update to v3 with new content_version='v3'
        assert index_store.sync_item(
            {
                'document_id': 'doc-ver-01',
                'operation': 'update',
                'version': 'v3',
                'file_name': 'v3.txt',
                'file_url': 'http://files.local/v3.txt',
                'category': '测试手册',
            }
        )['result'] == 'ok'
        claim2 = index_store.claim(lease_seconds=60)
        assert claim2 is not None
        assert index_store.finish(
            claim2,
            records=[
                {'quote': '乙' * 650, 'locator': {'page': 1}, 'terms': ' 乙 '},
                {'quote': '丙' * 400, 'locator': {'page': 2}, 'terms': ' 丙 '},
            ],
            actual_format='txt',
        ) is True
    finally:
        turn_store.close()
        index_store.close()

    reader_600 = DatabaseReader(dsn, chunk_max_chars=600)
    try:
        docs = reader_600.list_documents()['documents']
        assert len(docs) == 1
        d = docs[0]
        assert d['active_version'] == 'v3'
        assert d['chunk_count'] == 2
        assert d['max_chunk_chars'] == 650  # Superseded v1 1500-char chunk ignored
        assert d['chunk_max_chars'] == 600
        assert d['over_limit'] == 1
    finally:
        reader_600.close()

    reader_700 = DatabaseReader(dsn, chunk_max_chars=700)
    try:
        d = reader_700.list_documents()['documents'][0]
        assert d['max_chunk_chars'] == 650
        assert d['chunk_max_chars'] == 700
        assert d['over_limit'] == 0
    finally:
        reader_700.close()


def test_rate_limiter_pruning_history_lock_reclamation_and_mtime_caches(tmp_path: Path):
    from collections import deque
    import os
    from tools.test_console.server import _LoginRateLimiter

    # 1. _LoginRateLimiter prunes expired buckets and caps total tracked buckets
    limiter = _LoginRateLimiter(window_seconds=1.0, max_failures=3, max_buckets=4)
    for idx in range(6):
        limiter.record_failure(f'10.0.0.{idx}')
    assert len(limiter._buckets) <= 4
    limiter._buckets['stale-ip'] = deque([0.0])
    limiter._last_prune = 0.0
    limiter.check_blocked('10.0.0.99')
    assert 'stale-ip' not in limiter._buckets

    # 2. HistoryStore reclaims per-record locks after save & delete
    store = HistoryStore(tmp_path / 'hist')
    saved = store.save_snapshot(_synthetic_snapshot(meeting_id='mtg-lock-1', title='锁清理测试'))
    assert len(store._key_locks) == 0
    assert store.delete_snapshot(saved['record_id']) is True
    assert len(store._key_locks) == 0

    # 3. Static SOP & external presets mtime caches refresh immediately when files change
    sop_file = tmp_path / 'static_sop.json'
    sop_file.write_text(json.dumps([{'id': 'r1', 'name': '规则一'}]), encoding='utf-8')
    presets_file = tmp_path / 'presets.json'
    presets_file.write_text(
        json.dumps([{'id': 'p1', 'name': '预设一', 'main_segments': [{'speaker_id': 's1', 'text': '一'}]}]),
        encoding='utf-8',
    )

    cfg = ConsoleConfig(
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=tmp_path / 'hist',
        static_sop_path=str(sop_file),
        sop_presets_file=str(presets_file),
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        r1 = client.get('/api/sop/rules/default')
        assert r1.status_code == 200 and r1.json()['count'] == 1
        p1 = client.get('/api/sop/presets')
        assert p1.status_code == 200 and p1.json()['presets'][0]['name'] == '预设一'

        # Update files & bump mtime
        sop_file.write_text(json.dumps([{'id': 'r1', 'name': '规则一'}, {'id': 'r2', 'name': '规则二'}]), encoding='utf-8')
        presets_file.write_text(
            json.dumps([{'id': 'p1', 'name': '预设二已更新', 'main_segments': [{'speaker_id': 's1', 'text': '二'}]}]),
            encoding='utf-8',
        )
        st_sop = sop_file.stat()
        os.utime(sop_file, ns=(st_sop.st_atime_ns, st_sop.st_mtime_ns + 1_000_000_000))
        st_pre = presets_file.stat()
        os.utime(presets_file, ns=(st_pre.st_atime_ns, st_pre.st_mtime_ns + 1_000_000_000))

        r2 = client.get('/api/sop/rules/default')
        assert r2.status_code == 200 and r2.json()['count'] == 2
        p2 = client.get('/api/sop/presets')
        assert p2.status_code == 200 and p2.json()['presets'][0]['name'] == '预设二已更新'




