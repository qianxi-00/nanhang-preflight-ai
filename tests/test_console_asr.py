"""Unit & FastAPI BFF tests for gz-yuyi-asr integration in tools.test_console."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest

from preflight_ai.contracts.sop_v07 import TranscriptSegment
from tools.test_console.asr_client import (
    ALLOWED_AUDIO_EXTENSIONS,
    AUDIO_MEDIA_TYPES,
    AsrClientError,
    build_asr_upload_params,
    cancel_asr_task,
    create_asr_upload_task,
    get_asr_task_status,
    normalize_asr_base_url,
    probe_asr_health,
    transcribe_audio_file_sync,
)
from tools.test_console.parsers import parse_transcript, parse_yuyi_asr_result_detail
from tools.test_console.server import ConsoleConfig, create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_YUYI_ASR_PATH = REPO_ROOT / 'evals' / '9-19_13m55s-36m35s' / 'asr_result.json'


# ── 1. gz-yuyi-asr Parser Tests ──────────────────────────────────────────────


def test_parse_yuyi_asr_result_detail_maps_matched_and_unknown_speakers():
    detail = [
        {
            'FinalSentence': '各位组员大家好，确认一下证件有效期。',
            'StartMs': 1000,
            'EndMs': 4200,
            'SpeakerId': 0,
            'SpeakerName': '林乘务长',
            'SpeakerMatchStatus': 'matched',
        },
        {
            'FinalSentence': '收到，全部有效。',
            'StartMs': 4500,
            'EndMs': 6100,
            'SpeakerId': 1,
            'SpeakerName': '未命中名字应被忽略',
            'SpeakerMatchStatus': 'unknown',
        },
        {
            'FinalSentence': '   ',  # blank skipped
            'StartMs': 6200,
            'EndMs': 6500,
            'SpeakerId': 2,
        },
        {
            'FinalSentence': '我确认应急设备齐全。',
            'StartMs': 7000,
            'EndMs': 9500,
            'SpeakerId': 2,
            'SpeakerName': '   ',  # matched but empty name -> fallback to SpeakerId
            'SpeakerMatchStatus': 'matched',
        },
    ]

    parsed = parse_yuyi_asr_result_detail(detail, start_seq=5)
    assert parsed['format'] == 'yuyi_asr'
    assert parsed['count'] == 3
    segs = parsed['segments']
    assert segs[0] == {
        'segment_id': 'seg-0005',
        'seq': 5,
        'text': '各位组员大家好，确认一下证件有效期。',
        'speaker_id': '林乘务长',
        'audio_start_ms': 1000,
        'audio_end_ms': 4200,
    }
    assert segs[1]['segment_id'] == 'seg-0006'
    assert segs[1]['speaker_id'] == 'Speaker1'
    assert segs[2]['segment_id'] == 'seg-0007'
    assert segs[2]['speaker_id'] == 'Speaker2'
    assert '[00:00:01.00-00:00:04.20] 林乘务长: 各位组员大家好，确认一下证件有效期。' in parsed['transcript_text']
    assert '[00:00:04.50-00:00:06.10] Speaker1: 收到，全部有效。' in parsed['transcript_text']
    for seg in segs:
        TranscriptSegment.model_validate(seg)


@pytest.mark.parametrize(
    'wrapper',
    [
        lambda items: {'Response': {'RequestId': '1', 'Data': {'ResultDetail': items}}},
        lambda items: {'Data': {'ResultDetail': items}},
        lambda items: {'ResultDetail': items},
        lambda items: items,
    ],
)
def test_parse_transcript_accepts_all_yuyi_json_shapes(wrapper):
    items = [
        {
            'FinalSentence': '第一句测试。',
            'StartMs': 1200,
            'EndMs': 2500,
            'SpeakerId': 0,
            'SpeakerMatchStatus': 'unknown',
        }
    ]
    raw = json.dumps(wrapper(items), ensure_ascii=False)
    parsed = parse_transcript(raw, start_seq=3)
    assert parsed['format'] == 'yuyi_asr'
    assert parsed['count'] == 1
    assert parsed['segments'][0]['seq'] == 3
    assert parsed['segments'][0]['speaker_id'] == 'Speaker0'
    assert parsed['segments'][0]['audio_start_ms'] == 1200
    assert parsed['segments'][0]['audio_end_ms'] == 2500
    assert parsed['transcript_text']


def test_parse_transcript_real_yuyi_asr_sample_file():
    assert SAMPLE_YUYI_ASR_PATH.is_file()
    raw = SAMPLE_YUYI_ASR_PATH.read_text(encoding='utf-8')
    parsed = parse_transcript(raw)
    assert parsed['format'] == 'yuyi_asr'
    assert parsed['count'] > 50
    assert parsed['segments'][0]['audio_start_ms'] == 7880
    assert parsed['segments'][0]['audio_end_ms'] == 8800
    assert parsed['segments'][0]['speaker_id'] == 'Speaker0'
    assert parsed['transcript_text'].startswith('[00:00:07.88-00:00:08.80] Speaker0: ')
    for idx, seg in enumerate(parsed['segments'], start=1):
        assert seg['seq'] == idx
        TranscriptSegment.model_validate(seg)


def test_parse_transcript_preserves_existing_formats():
    assert parse_transcript('[00:00:01.00-00:00:02.00] Speaker0: 测试')['format'] == 'timestamped_txt'
    assert parse_transcript(json.dumps({'segments': [{'text': '你好', 'speaker': 0}]}))['format'] == 'asr_json'
    assert parse_transcript('Speaker0: 第一句\nSpeaker1: 第二句')['format'] == 'plain_lines'


# ── 2. ASR HTTP Client Unit Tests ────────────────────────────────────────────


def test_asr_constants_and_upload_params():
    assert ALLOWED_AUDIO_EXTENSIONS == frozenset({'.wav', '.mp3', '.aac', '.m4a', '.opus'})
    for ext in ALLOWED_AUDIO_EXTENSIONS:
        assert ext in AUDIO_MEDIA_TYPES

    assert normalize_asr_base_url('http://192.168.16.105:18080/') == 'http://192.168.16.105:18080'
    assert normalize_asr_base_url('https://asr.local/v1///') == 'https://asr.local/v1'
    with pytest.raises(ValueError):
        normalize_asr_base_url('ftp://192.168.16.105:18080')
    with pytest.raises(ValueError):
        normalize_asr_base_url('http://user:pass@192.168.16.105:18080')

    params = build_asr_upload_params(
        'C:\\dir\\briefing.mp3',
        hotword_id='cabin_hw',
        allowed_output_languages='zh,en',
        align=True,
        number_normalization_mode=1,
    )
    assert params == {
        'filename': 'briefing.mp3',
        'align': 'true',
        'number_normalization_mode': '1',
        'allowed_output_languages': 'zh,en',
        'hotword_id': 'cabin_hw',
    }
    params_no_hw = build_asr_upload_params('brief.wav')
    assert 'hotword_id' not in params_no_hw


def test_asr_client_async_upload_poll_cancel_and_health():
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                'method': request.method,
                'path': request.url.path,
                'params': dict(request.url.params),
                'content_type': request.headers.get('content-type', ''),
                'body': request.content,
            }
        )
        if request.url.path == '/api/system/route_status':
            return httpx.Response(
                200,
                json={
                    'Response': {
                        'RequestId': 'req-health',
                        'Data': {
                            'LicensedRoutes': 8,
                            'OfflineProcessingTasks': 2,
                        },
                    }
                },
            )
        if request.url.path == '/api/asr/create_task_upload':
            return httpx.Response(
                200,
                json={
                    'Response': {
                        'RequestId': '17695849897311',
                        'Data': {'TaskId': 101, 'Bytes': len(request.content)},
                    }
                },
            )
        if request.url.path == '/api/asr/task_status':
            tid = request.url.params.get('TaskId')
            if tid == '101':
                return httpx.Response(
                    200,
                    json={
                        'Response': {
                            'Data': {
                                'TaskId': 101,
                                'Status': 1,
                                'StatusStr': 'processing',
                                'ProgressPercent': 42.5,
                                'ProgressStage': 'transcribing',
                                'ProgressCurrent': 10,
                                'ProgressTotal': 24,
                            }
                        }
                    },
                )
            if tid == '102':
                return httpx.Response(
                    200,
                    json={
                        'Response': {
                            'Data': {
                                'TaskId': 102,
                                'Status': 2,
                                'StatusStr': 'succeeded',
                                'ProgressPercent': 100.0,
                                'ProgressStage': 'succeeded',
                                'ProgressCurrent': 24,
                                'ProgressTotal': 24,
                                'AudioDuration': 312.5,
                                'ResultDetail': [
                                    {
                                        'FinalSentence': '今天飞荆州航班。',
                                        'StartMs': 1000,
                                        'EndMs': 3500,
                                        'SpeakerId': 0,
                                        'SpeakerName': '彭杰',
                                        'SpeakerMatchStatus': 'matched',
                                    }
                                ],
                            }
                        }
                    },
                )
            if tid == '103':
                return httpx.Response(
                    200,
                    json={
                        'Response': {
                            'Data': {
                                'TaskId': 103,
                                'Status': 3,
                                'StatusStr': 'failed',
                                'ProgressPercent': 15.0,
                                'ProgressStage': 'failed',
                                'ErrorMsg': 'audio decode error',
                            }
                        }
                    },
                )
            if tid == '104':
                return httpx.Response(
                    200,
                    json={
                        'Response': {
                            'Data': {
                                'TaskId': 104,
                                'Status': 3,
                                'StatusStr': 'canceled',
                                'ProgressPercent': 0.0,
                                'ProgressStage': 'canceled',
                            }
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    'Response': {
                        'Error': {
                            'Code': 'FailedOperation.NoSuchTask',
                            'Message': f'任务不存在: {tid}',
                        }
                    }
                },
            )
        if request.url.path == '/api/asr/cancel_task':
            body = json.loads(request.content.decode('utf-8'))
            return httpx.Response(
                200,
                json={
                    'Response': {
                        'Data': {
                            'TaskId': body['TaskId'],
                            'Status': 3,
                            'StatusStr': 'canceled',
                            'ProgressStage': 'canceled',
                        }
                    }
                },
            )
        return httpx.Response(404)

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
            health = await probe_asr_health(client, 'http://asr.internal:18080/')
            assert health['ok'] is True
            assert health['licensed_routes'] == 8
            assert health['offline_processing_tasks'] == 2
            assert isinstance(health['latency_ms'], float)

            created = await create_asr_upload_task(
                client,
                'http://asr.internal:18080',
                b'RIFF_AUDIO_BYTES',
                'brief.wav',
                hotword_id='hw-1',
            )
            assert created == {'task_id': 101, 'bytes': 16, 'request_id': '17695849897311'}
            assert captured[-1]['content_type'] == 'audio/wav'
            assert captured[-1]['params']['hotword_id'] == 'hw-1'
            assert captured[-1]['body'] == b'RIFF_AUDIO_BYTES'

            proc = await get_asr_task_status(client, 'http://asr.internal:18080', 101)
            assert proc['status'] == 'processing'
            assert proc['progress_percent'] == 42.5
            assert proc['progress_stage'] == 'transcribing'
            assert proc['progress_current'] == 10
            assert proc['progress_total'] == 24
            assert 'segments' not in proc

            done = await get_asr_task_status(client, 'http://asr.internal:18080', 102, start_seq=7)
            assert done['status'] == 'succeeded'
            assert done['audio_duration'] == 312.5
            assert done['format'] == 'yuyi_asr'
            assert done['count'] == 1
            assert done['segments'][0]['seq'] == 7
            assert done['segments'][0]['speaker_id'] == '彭杰'
            assert '彭杰: 今天飞荆州航班。' in done['transcript_text']

            failed = await get_asr_task_status(client, 'http://asr.internal:18080', 103)
            assert failed['status'] == 'failed'
            assert failed['error_message'] == 'audio decode error'

            canceled_status = await get_asr_task_status(client, 'http://asr.internal:18080', 104)
            assert canceled_status['status'] == 'canceled'

            with pytest.raises(AsrClientError) as exc_info:
                await get_asr_task_status(client, 'http://asr.internal:18080', 999)
            assert exc_info.value.status_code == 404
            assert exc_info.value.code == 'FailedOperation.NoSuchTask'

            canceled = await cancel_asr_task(client, 'http://asr.internal:18080', 101)
            assert canceled['task_id'] == 101
            assert canceled['status'] == 'canceled'
            assert canceled['canceled'] is True

    asyncio.run(_run())


def test_asr_client_license_error_and_unreachable_health():
    def license_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/api/system/route_status':
            raise httpx.ConnectError('refused')
        return httpx.Response(
            200,
            json={
                'Response': {
                    'RequestId': 'req-lic',
                    'Error': {
                        'Code': 'FailedOperation.LicenseUnauthorized',
                        'Message': 'license expired; refusing new offline tasks',
                    },
                }
            },
        )

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(license_handler), trust_env=False) as client:
            health = await probe_asr_health(client, 'http://asr.internal:18080')
            assert health['ok'] is False
            assert 'ConnectError' in health['detail']

            with pytest.raises(AsrClientError) as exc_info:
                await create_asr_upload_task(client, 'http://asr.internal:18080', b'abc', 'sample.mp3')
            assert exc_info.value.status_code == 503
            assert exc_info.value.code == 'FailedOperation.LicenseUnauthorized'
            assert 'license expired' in exc_info.value.message

    asyncio.run(_run())


def test_transcribe_audio_file_sync_success_and_timeout_cancel(tmp_path: Path):
    audio_file = tmp_path / 'flight.m4a'
    audio_file.write_bytes(b'FAKE_M4A_DATA')

    # Case 1: processing -> succeeded
    poll_count = {'n': 0}

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/api/asr/create_task_upload':
            assert request.headers['content-type'] == 'audio/mp4'
            return httpx.Response(200, json={'Response': {'Data': {'TaskId': 55, 'Bytes': 13}}})
        if request.url.path == '/api/asr/task_status':
            poll_count['n'] += 1
            if poll_count['n'] == 1:
                return httpx.Response(
                    200,
                    json={'Response': {'Data': {'TaskId': 55, 'Status': 1, 'ProgressPercent': 30.0, 'ProgressStage': 'transcribing'}}},
                )
            return httpx.Response(
                200,
                json={
                    'Response': {
                        'Data': {
                            'TaskId': 55,
                            'Status': 2,
                            'StatusStr': 'succeeded',
                            'ProgressPercent': 100.0,
                            'ProgressStage': 'succeeded',
                            'AudioDuration': 12.0,
                            'ResultDetail': [
                                {'FinalSentence': '全员签到完成。', 'StartMs': 0, 'EndMs': 2000, 'SpeakerId': 0}
                            ],
                        }
                    }
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(ok_handler), trust_env=False) as sync_client:
        res = transcribe_audio_file_sync(
            'http://asr.internal:18080',
            audio_file,
            poll_interval=0.01,
            timeout_seconds=5.0,
            client=sync_client,
        )
    assert res['task_id'] == 55
    assert res['status'] == 'succeeded'
    assert res['count'] == 1
    assert res['segments'][0]['text'] == '全员签到完成。'

    # Case 2: timeout triggers best-effort cancel
    cancel_called: list[int] = []

    def slow_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/api/asr/create_task_upload':
            return httpx.Response(200, json={'Response': {'Data': {'TaskId': 66, 'Bytes': 13}}})
        if request.url.path == '/api/asr/task_status':
            return httpx.Response(
                200,
                json={'Response': {'Data': {'TaskId': 66, 'Status': 1, 'ProgressPercent': 10.0, 'ProgressStage': 'queued'}}},
            )
        if request.url.path == '/api/asr/cancel_task':
            cancel_called.append(json.loads(request.content)['TaskId'])
            return httpx.Response(
                200,
                json={'Response': {'Data': {'TaskId': 66, 'Status': 3, 'StatusStr': 'canceled', 'ProgressStage': 'canceled'}}},
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(slow_handler), trust_env=False) as sync_client:
        with pytest.raises(AsrClientError) as exc_info:
            transcribe_audio_file_sync(
                'http://asr.internal:18080',
                audio_file,
                poll_interval=0.01,
                timeout_seconds=0.02,
                client=sync_client,
            )
    assert exc_info.value.status_code == 504
    assert exc_info.value.code == 'ASR_TASK_TIMEOUT'
    assert cancel_called == [66]

    # Case 3: unsupported extension & missing file
    bad_ext = tmp_path / 'note.txt'
    bad_ext.write_text('hello', encoding='utf-8')
    with pytest.raises(AsrClientError) as bad_exc:
        transcribe_audio_file_sync('http://asr.internal:18080', bad_ext)
    assert bad_exc.value.code == 'UNSUPPORTED_AUDIO_FORMAT'

    with pytest.raises(FileNotFoundError):
        transcribe_audio_file_sync('http://asr.internal:18080', tmp_path / 'missing.wav')


# ── 3. Test Console FastAPI BFF Tests ────────────────────────────────────────


def test_console_config_from_env_and_unconfigured_asr_behavior(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv('CONSOLE_ASR_BASE_URL', 'http://192.168.16.105:18080/')
    monkeypatch.setenv('CONSOLE_ASR_HOTWORD_ID', 'hw-nanhang')
    cfg_env = ConsoleConfig.from_env()
    assert cfg_env.asr_base_url == 'http://192.168.16.105:18080'
    assert cfg_env.asr_hotword_id == 'hw-nanhang'

    # Unconfigured ASR keeps has_asr=False and returns 503 on ASR endpoints without breaking existing flows
    cfg_none = ConsoleConfig(
        api_base_url='http://api.local:8000',
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=tmp_path / 'history',
    )

    def api_only_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/healthz':
            return httpx.Response(200, json={'status': 'ok'})
        return httpx.Response(404)

    app = create_app(cfg_none, transport=httpx.MockTransport(api_only_handler))
    with TestClient(app) as client:
        cfg_data = client.get('/api/config').json()
        assert cfg_data['default_env']['has_asr'] is False

        health = client.post('/api/env/health').json()
        assert health['api']['ok'] is True
        assert health['asr'] == {
            'ok': False,
            'latency_ms': None,
            'detail': '未配置公司 ASR 服务地址（可在上方设置或配置 CONSOLE_ASR_BASE_URL）',
        }

        upload_resp = client.post(
            '/api/sop/asr/tasks',
            files={'file': ('brief.wav', b'RIFF1234', 'audio/wav')},
        )
        assert upload_resp.status_code == 503
        assert upload_resp.json()['code'] == 'ASR_UNCONFIGURED'

        poll_resp = client.get('/api/sop/asr/tasks/1')
        assert poll_resp.status_code == 503
        assert poll_resp.json()['code'] == 'ASR_UNCONFIGURED'

        cancel_resp = client.post('/api/sop/asr/tasks/1/cancel')
        assert cancel_resp.status_code == 503
        assert cancel_resp.json()['code'] == 'ASR_UNCONFIGURED'

    # Invalid scheme in asr_base_url is safely rejected (has_asr=False)
    cfg_invalid = ConsoleConfig(
        asr_base_url='ftp://bad-host:21',
        upload_dir=str(tmp_path / 'uploads2'),
        history_dir=tmp_path / 'history2',
    )
    app_invalid = create_app(cfg_invalid, transport=httpx.MockTransport(api_only_handler))
    with TestClient(app_invalid) as client:
        assert client.get('/api/config').json()['default_env']['has_asr'] is False
        assert client.post('/api/env/health').json()['asr']['ok'] is False


def test_console_bff_asr_routes_auth_validation_and_end_to_end(tmp_path: Path):
    seen_asr_requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == 'api.internal':
            return httpx.Response(200, json={'status': 'ok'})
        if request.url.host == 'asr.internal':
            seen_asr_requests.append(
                {
                    'method': request.method,
                    'path': request.url.path,
                    'params': dict(request.url.params),
                    'content_type': request.headers.get('content-type', ''),
                    'size': len(request.content),
                }
            )
            if request.url.path == '/api/system/route_status':
                return httpx.Response(
                    200,
                    json={'Response': {'Data': {'LicensedRoutes': 4, 'OfflineProcessingTasks': 1}}},
                )
            if request.url.path == '/api/asr/create_task_upload':
                return httpx.Response(
                    200,
                    json={'Response': {'RequestId': 'req-1', 'Data': {'TaskId': 77, 'Bytes': len(request.content)}}},
                )
            if request.url.path == '/api/asr/task_status':
                tid = request.url.params.get('TaskId')
                if tid == '77':
                    return httpx.Response(
                        200,
                        json={
                            'Response': {
                                'Data': {
                                    'TaskId': 77,
                                    'Status': 2,
                                    'StatusStr': 'succeeded',
                                    'ProgressPercent': 100.0,
                                    'ProgressStage': 'succeeded',
                                    'AudioDuration': 95.0,
                                    'ResultDetail': [
                                        {
                                            'FinalSentence': '今天确认机上应急设备。',
                                            'StartMs': 500,
                                            'EndMs': 3200,
                                            'SpeakerId': 0,
                                            'SpeakerMatchStatus': 'unknown',
                                        }
                                    ],
                                }
                            }
                        },
                    )
                return httpx.Response(
                    200,
                    json={'Response': {'Error': {'Code': 'FailedOperation.NoSuchTask', 'Message': '任务不存在'}}},
                )
            if request.url.path == '/api/asr/cancel_task':
                return httpx.Response(
                    200,
                    json={'Response': {'Data': {'TaskId': 77, 'Status': 3, 'StatusStr': 'canceled', 'ProgressStage': 'canceled'}}},
                )
        return httpx.Response(404)

    cfg = ConsoleConfig(
        api_base_url='http://api.internal:8000',
        asr_base_url='http://asr.internal:18080/',
        asr_hotword_id='default-hw',
        access_password='secret-console-password',
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=tmp_path / 'history',
        max_upload_bytes=1024,
    )
    app = create_app(cfg, transport=httpx.MockTransport(handler))

    with TestClient(app) as client:
        # 1. /api/config exposes has_asr=True without leaking internal ASR URL
        cfg_resp = client.get('/api/config')
        assert cfg_resp.status_code == 200
        assert 'asr.internal' not in cfg_resp.text
        assert cfg_resp.json()['default_env']['has_asr'] is True

        # 2. Session auth middleware protects all 3 ASR endpoints
        assert client.post('/api/sop/asr/tasks', files={'file': ('a.wav', b'123', 'audio/wav')}).status_code == 401
        assert client.get('/api/sop/asr/tasks/77').status_code == 401
        assert client.post('/api/sop/asr/tasks/77/cancel').status_code == 401

        # Login
        assert client.post('/api/auth/login', json={'passcode': 'secret-console-password'}).status_code == 200

        # CSRF check blocks cross-origin POST
        csrf_resp = client.post(
            '/api/sop/asr/tasks/77/cancel',
            headers={'Origin': 'https://evil.example'},
        )
        assert csrf_resp.status_code == 403
        assert csrf_resp.json()['code'] == 'CSRF_REJECTED'

        # 3. /api/env/health probes ASR route_status in parallel
        health = client.post('/api/env/health').json()
        assert health['api']['ok'] is True
        assert health['asr']['ok'] is True
        assert health['asr']['licensed_routes'] == 4
        assert health['asr']['offline_processing_tasks'] == 1

        # 4. Validation errors on upload
        bad_ext = client.post(
            '/api/sop/asr/tasks',
            files={'file': ('notes.txt', b'plain text', 'text/plain')},
        )
        assert bad_ext.status_code == 422
        assert bad_ext.json()['code'] == 'UNSUPPORTED_AUDIO_FORMAT'

        empty_audio = client.post(
            '/api/sop/asr/tasks',
            files={'file': ('empty.wav', b'', 'audio/wav')},
        )
        assert empty_audio.status_code == 422
        assert empty_audio.json()['code'] == 'EMPTY_AUDIO'

        too_large = client.post(
            '/api/sop/asr/tasks',
            files={'file': ('big.wav', b'0' * 2048, 'audio/wav')},
        )
        assert too_large.status_code == 413
        assert too_large.json()['code'] == 'UPLOAD_TOO_LARGE'

        bad_seq = client.post(
            '/api/sop/asr/tasks',
            data={'start_seq': '0'},
            files={'file': ('ok.wav', b'RIFFdata', 'audio/wav')},
        )
        assert bad_seq.status_code == 422
        assert bad_seq.json()['code'] == 'INVALID_START_SEQ'

        # 5. Successful upload (uses default hotword_id) -> HTTP 202
        created = client.post(
            '/api/sop/asr/tasks',
            files={'file': ('briefing.opus', b'OPUS_BYTES', 'audio/opus')},
        )
        assert created.status_code == 202
        assert created.json() == {
            'task_id': 77,
            'filename': 'briefing.opus',
            'bytes': 10,
            'status': 'processing',
        }
        assert seen_asr_requests[-1]['path'] == '/api/asr/create_task_upload'
        assert seen_asr_requests[-1]['content_type'] == 'audio/opus'
        assert seen_asr_requests[-1]['params']['hotword_id'] == 'default-hw'

        # Override hotword_id via form field
        created_override = client.post(
            '/api/sop/asr/tasks',
            data={'hotword_id': 'custom-hw', 'start_seq': '10'},
            files={'file': ('briefing.mp3', b'MP3DATA', 'audio/mpeg')},
        )
        assert created_override.status_code == 202
        assert seen_asr_requests[-1]['params']['hotword_id'] == 'custom-hw'

        # 6. Poll succeeded task with start_seq
        polled = client.get('/api/sop/asr/tasks/77?start_seq=10')
        assert polled.status_code == 200
        body = polled.json()
        assert body['status'] == 'succeeded'
        assert body['format'] == 'yuyi_asr'
        assert body['count'] == 1
        assert body['segments'][0]['seq'] == 10
        assert body['segments'][0]['speaker_id'] == 'Speaker0'
        assert '[00:00:00.50-00:00:03.20] Speaker0: 今天确认机上应急设备。' == body['transcript_text']

        # Missing task returns 404
        missing = client.get('/api/sop/asr/tasks/999')
        assert missing.status_code == 404
        assert missing.json()['code'] == 'FailedOperation.NoSuchTask'

        # Invalid task_id <= 0 returns 422
        assert client.get('/api/sop/asr/tasks/0').status_code == 422
        assert client.post('/api/sop/asr/tasks/0/cancel').status_code == 422

        # 7. Cancel task
        canceled = client.post('/api/sop/asr/tasks/77/cancel')
        assert canceled.status_code == 200
        assert canceled.json()['status'] == 'canceled'
        assert canceled.json()['canceled'] is True


def test_console_bff_asr_custom_header_override_and_ssrf_guard(tmp_path):
    """Test X-Target-Asr-Url runtime override across health/upload/poll/cancel and SSRF blocking."""
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if request.url.path == '/healthz':
            return httpx.Response(200, json={'status': 'ok'})
        if request.url.path == '/api/system/route_status':
            return httpx.Response(
                200,
                json={
                    'Response': {
                        'RequestId': '1',
                        'Data': {'LicensedRoutes': 10, 'OfflineProcessingTasks': 0},
                    }
                },
            )
        if request.url.path == '/api/asr/create_task_upload':
            return httpx.Response(
                200,
                json={'Response': {'RequestId': '2', 'Data': {'TaskId': 88, 'Bytes': len(request.content)}}},
            )
        if request.url.path == '/api/asr/task_status':
            return httpx.Response(
                200,
                json={
                    'Response': {
                        'RequestId': '3',
                        'Data': {
                            'TaskId': 88,
                            'Status': 2,
                            'StatusStr': 'succeeded',
                            'ProgressPercent': 100.0,
                            'ProgressStage': 'succeeded',
                            'ResultDetail': [{'FinalSentence': '测试覆盖地址。', 'StartMs': 0, 'EndMs': 1500, 'SpeakerId': 0}],
                        },
                    }
                },
            )
        if request.url.path == '/api/asr/cancel_task':
            return httpx.Response(
                200,
                json={'Response': {'RequestId': '4', 'Data': {'TaskId': 88, 'Status': 3, 'StatusStr': 'canceled'}}},
            )
        return httpx.Response(404)

    # Start with NO server-side default ASR URL, and verify allowlisted header override enables it
    cfg = ConsoleConfig(
        api_base_url='http://api.local:8080',
        sop_token='sop-tok',
        upload_dir=str(tmp_path / 'uploads'),
        history_dir=str(tmp_path / 'history'),
        asr_base_url='',
        allowed_target_origins=('http://192.168.16.105:18080',),
    )
    app = create_app(cfg, transport=httpx.MockTransport(handler))
    with TestClient(app) as client:
        # Config exposes empty asr_base_url when unconfigured
        c0 = client.get('/api/config').json()
        assert c0['default_env']['has_asr'] is False
        assert c0['default_env']['asr_base_url'] == ''

        # Valid intranet override works across health / create / poll / cancel
        hdr = {'X-Target-Asr-Url': 'http://192.168.16.105:18080'}
        health = client.post('/api/env/health', json={}, headers=hdr)
        assert health.status_code == 200
        assert health.json()['asr']['ok'] is True
        assert health.json()['asr']['url'] == 'http://192.168.16.105:18080'

        created = client.post(
            '/api/sop/asr/tasks',
            files={'file': ('a.mp3', b'ID3DATA', 'audio/mpeg')},
            headers=hdr,
        )
        assert created.status_code == 202
        assert created.json()['task_id'] == 88

        polled = client.get('/api/sop/asr/tasks/88', headers=hdr)
        assert polled.status_code == 200
        assert polled.json()['segments'][0]['text'] == '测试覆盖地址。'

        canceled = client.post('/api/sop/asr/tasks/88/cancel', headers=hdr)
        assert canceled.status_code == 200
        assert any(u.startswith('http://192.168.16.105:18080/api/asr/create_task_upload') for u in seen_urls)

        # SSRF guard blocks loopback & cloud metadata hosts (403 TARGET_NOT_ALLOWED) and invalid scheme (400 INVALID_ASR_URL)
        for bad_url, expected_status, expected_code in (
            ('http://127.0.0.1:18080', 403, 'TARGET_NOT_ALLOWED'),
            ('http://169.254.169.254', 403, 'TARGET_NOT_ALLOWED'),
            ('ftp://192.168.16.105:18080', 400, 'INVALID_ASR_URL'),
        ):
            bad_res = client.post(
                '/api/sop/asr/tasks',
                files={'file': ('a.wav', b'RIFF', 'audio/wav')},
                headers={'X-Target-Asr-Url': bad_url},
            )
            assert bad_res.status_code == expected_status
            assert bad_res.json()['code'] == expected_code

            bad_health = client.post('/api/env/health', json={}, headers={'X-Target-Asr-Url': bad_url})
            assert bad_health.status_code == 200
            assert bad_health.json()['asr']['ok'] is False

    # Configured default ASR URL is exposed only when authenticated (or no passcode)
    cfg_auth = ConsoleConfig(
        api_base_url='http://api.local:8080',
        sop_token='sop-tok',
        access_password='secret',
        upload_dir=str(tmp_path / 'uploads2'),
        history_dir=str(tmp_path / 'history2'),
        asr_base_url='http://192.168.16.105:18080/',
    )
    app_auth = create_app(cfg_auth, transport=httpx.MockTransport(handler))
    with TestClient(app_auth) as client:
        unauth = client.get('/api/config').json()
        assert unauth['default_env']['has_asr'] is True
        assert unauth['default_env']['asr_base_url'] == ''
        authed = client.get('/api/config', headers={'X-Console-Passcode': 'secret'}).json()
        assert authed['default_env']['asr_base_url'] == 'http://192.168.16.105:18080'
