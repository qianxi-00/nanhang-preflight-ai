"""Lightweight HTTP client for company gz-yuyi-asr offline transcription API."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from time import monotonic, sleep
from typing import Any, AsyncIterator, BinaryIO, Iterator
from urllib.parse import urlsplit

import httpx

from .parsers import parse_yuyi_asr_result_detail

ALLOWED_AUDIO_EXTENSIONS = frozenset({'.wav', '.mp3', '.aac', '.m4a', '.opus'})

AUDIO_MEDIA_TYPES: dict[str, str] = {
    '.wav': 'audio/wav',
    '.mp3': 'audio/mpeg',
    '.aac': 'audio/aac',
    '.m4a': 'audio/mp4',
    '.opus': 'audio/opus',
}

_ERROR_CODE_STATUS_MAP: dict[str, int] = {
    'InvalidParameter': 400,
    'InvalidParameterValue': 400,
    'MissingParameter': 400,
    'FailedOperation.NoSuchTask': 404,
    'FailedOperation.ArtifactNotFound': 404,
    'FailedOperation.LicenseUnauthorized': 503,
    'InternalError.FailAccessDatabase': 503,
}


class AsrClientError(Exception):
    """Structured error raised when interacting with the gz-yuyi-asr HTTP service."""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def normalize_asr_base_url(raw: str) -> str:
    """Validate and normalize an http(s) ASR base URL (strips trailing slash)."""
    value = (raw or '').strip()
    if not value:
        raise ValueError('ASR 服务地址不能为空。')
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in value):
        raise ValueError('ASR 服务地址包含非法空白或控制字符。')
    parts = urlsplit(value)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        raise ValueError('ASR 服务地址必须为合法的 http:// 或 https:// 地址。')
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError('ASR 服务地址不能包含认证信息、查询参数或片段。')
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError('ASR 服务地址端口号无效。') from exc
    host = f'[{parts.hostname}]' if ':' in parts.hostname else parts.hostname
    suffix = f':{port}' if port is not None else ''
    path = parts.path.rstrip('/')
    return f'{parts.scheme}://{host}{suffix}{path}'


def _leaf_filename(filename: str) -> str:
    leaf = (filename or '').replace('\\', '/').rsplit('/', 1)[-1].strip()
    return leaf or 'upload.wav'


def _media_type_for_filename(filename: str) -> str:
    ext = Path(_leaf_filename(filename)).suffix.lower()
    return AUDIO_MEDIA_TYPES.get(ext, 'application/octet-stream')


def build_asr_upload_params(
    filename: str,
    *,
    hotword_id: str = '',
    allowed_output_languages: str = 'zh,en',
    align: bool = True,
    number_normalization_mode: int = 1,
) -> dict[str, str]:
    """Build query parameters for `POST /api/asr/create_task_upload`."""
    params: dict[str, str] = {
        'filename': _leaf_filename(filename),
        'align': 'true' if align else 'false',
        'number_normalization_mode': str(int(number_normalization_mode)),
    }
    cleaned_langs = (allowed_output_languages or '').strip()
    if cleaned_langs:
        params['allowed_output_languages'] = cleaned_langs
    cleaned_hotword = (hotword_id or '').strip()
    if cleaned_hotword:
        params['hotword_id'] = cleaned_hotword
    return params


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _safe_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _first_int(mapping: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        if key in mapping:
            val = _safe_int(mapping.get(key))
            if val is not None:
                return val
    return None


def _unwrap_asr_response(resp: httpx.Response) -> tuple[dict[str, Any], str]:
    """Decode a gz-yuyi-asr JSON response and raise `AsrClientError` on HTTP or API errors."""
    try:
        payload = resp.json()
    except ValueError as exc:
        if resp.status_code >= 400:
            status_code = resp.status_code if 400 <= resp.status_code < 500 else 502
            raise AsrClientError(status_code, f'ASR_HTTP_{resp.status_code}', f'ASR 服务返回 HTTP {resp.status_code}。') from exc
        raise AsrClientError(502, 'ASR_INVALID_RESPONSE', 'ASR 服务返回了非合法 JSON 响应。') from exc

    if not isinstance(payload, dict):
        raise AsrClientError(502, 'ASR_INVALID_RESPONSE', 'ASR 服务返回了无效的响应格式。')

    envelope = payload.get('Response') if isinstance(payload.get('Response'), dict) else payload
    request_id = str(envelope.get('RequestId') or '')
    error = envelope.get('Error')
    if isinstance(error, dict):
        err_code = str(error.get('Code') or 'ASR_UPSTREAM_ERROR')
        err_msg = str(error.get('Message') or f'ASR 服务报错（{err_code}）')
        if resp.status_code >= 400:
            status_code = resp.status_code if 400 <= resp.status_code < 600 else 502
        else:
            status_code = _ERROR_CODE_STATUS_MAP.get(err_code, 502)
        raise AsrClientError(status_code, err_code, err_msg)

    if resp.status_code >= 400:
        status_code = resp.status_code if 400 <= resp.status_code < 500 else 502
        detail = str(envelope.get('detail') or envelope.get('message') or f'ASR 服务返回 HTTP {resp.status_code}。')
        raise AsrClientError(status_code, f'ASR_HTTP_{resp.status_code}', detail)

    data = envelope.get('Data')
    if not isinstance(data, dict):
        raise AsrClientError(502, 'ASR_INVALID_RESPONSE', 'ASR 响应缺少 Data 对象。')
    return data, request_id


def _normalize_task_status(data: dict[str, Any]) -> str:
    raw_status = _safe_int(data.get('Status'))
    status_str = str(data.get('StatusStr') or '').strip().lower()
    progress_stage = str(data.get('ProgressStage') or '').strip().lower()

    if raw_status in (0, 1):
        return 'processing'
    if raw_status == 2:
        return 'succeeded'
    if raw_status == 3:
        if status_str == 'canceled' or progress_stage == 'canceled':
            return 'canceled'
        return 'failed'

    if status_str in ('processing', 'succeeded', 'failed', 'canceled'):
        return status_str
    if progress_stage in ('succeeded', 'failed', 'canceled'):
        return progress_stage
    return 'processing'


def _parse_create_response(resp: httpx.Response, fallback_bytes: int) -> dict[str, Any]:
    data, request_id = _unwrap_asr_response(resp)
    task_id = _safe_int(data.get('TaskId'))
    if task_id is None:
        raise AsrClientError(502, 'ASR_INVALID_RESPONSE', 'ASR 响应缺少有效的 TaskId。')
    reported_bytes = _safe_int(data.get('Bytes'))
    return {
        'task_id': task_id,
        'bytes': reported_bytes if reported_bytes is not None else fallback_bytes,
        'request_id': request_id,
    }


def _parse_status_response(resp: httpx.Response, task_id: int, *, start_seq: int = 1) -> dict[str, Any]:
    data, _ = _unwrap_asr_response(resp)
    status = _normalize_task_status(data)
    resp_task_id = _safe_int(data.get('TaskId'))
    progress_stage = str(data.get('ProgressStage') or '').strip()
    progress_raw = _safe_float(data.get('ProgressPercent'))
    if progress_raw is None:
        progress_percent = 100.0 if status == 'succeeded' else 0.0
    else:
        progress_percent = progress_raw

    raw_error = data.get('ErrorMsg')
    if (not isinstance(raw_error, str) or not raw_error.strip()) and status == 'failed':
        raw_error = data.get('ProgressMessage')
    error_message = raw_error.strip() if isinstance(raw_error, str) and raw_error.strip() else None

    result: dict[str, Any] = {
        'task_id': resp_task_id if resp_task_id is not None else int(task_id),
        'status': status,
        'progress_percent': progress_percent,
        'progress_stage': progress_stage,
        'progress_current': _safe_int(data.get('ProgressCurrent')),
        'progress_total': _safe_int(data.get('ProgressTotal')),
        'audio_duration': _safe_float(data.get('AudioDuration')),
        'error_message': error_message,
    }
    if status == 'succeeded':
        raw_detail = data.get('ResultDetail')
        result_detail = raw_detail if isinstance(raw_detail, list) else []
        result.update(parse_yuyi_asr_result_detail(result_detail, start_seq=start_seq))
    return result


def _parse_cancel_response(resp: httpx.Response, task_id: int) -> dict[str, Any]:
    data, _ = _unwrap_asr_response(resp)
    status = _normalize_task_status(data)
    resp_task_id = _safe_int(data.get('TaskId'))
    return {
        'task_id': resp_task_id if resp_task_id is not None else int(task_id),
        'status': status,
        'progress_stage': str(data.get('ProgressStage') or '').strip(),
        'canceled': status == 'canceled',
    }


def _raise_http_error(exc: httpx.HTTPError) -> None:
    if isinstance(exc, httpx.TimeoutException):
        raise AsrClientError(504, 'ASR_TIMEOUT', f'ASR 服务请求超时：{type(exc).__name__}') from exc
    raise AsrClientError(502, 'ASR_UNREACHABLE', f'无法连接 ASR 服务：{type(exc).__name__}') from exc


async def probe_asr_health(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Probe `GET {base_url}/api/system/route_status` and return structured health info."""
    try:
        norm_base = normalize_asr_base_url(base_url)
    except ValueError as exc:
        return {
            'ok': False,
            'latency_ms': 0.0,
            'licensed_routes': None,
            'offline_processing_tasks': None,
            'detail': str(exc),
        }

    started = monotonic()
    try:
        resp = await client.get(
            f'{norm_base}/api/system/route_status',
            headers={'Accept': 'application/json'},
            timeout=httpx.Timeout(timeout, connect=min(timeout, 3.0)),
        )
    except httpx.HTTPError as exc:
        return {
            'ok': False,
            'latency_ms': round((monotonic() - started) * 1000, 1),
            'licensed_routes': None,
            'offline_processing_tasks': None,
            'detail': f'连接失败（{type(exc).__name__}）',
        }

    latency_ms = round((monotonic() - started) * 1000, 1)
    try:
        payload = resp.json()
    except ValueError:
        ok = 200 <= resp.status_code < 300
        return {
            'ok': ok,
            'latency_ms': latency_ms,
            'licensed_routes': None,
            'offline_processing_tasks': None,
            'detail': 'ok' if ok else f'HTTP {resp.status_code}',
        }

    envelope = payload.get('Response') if isinstance(payload, dict) and isinstance(payload.get('Response'), dict) else payload
    if isinstance(envelope, dict) and isinstance(envelope.get('Error'), dict):
        err = envelope['Error']
        err_code = str(err.get('Code') or 'ASR_ERROR')
        err_msg = str(err.get('Message') or err_code)
        return {
            'ok': False,
            'latency_ms': latency_ms,
            'licensed_routes': None,
            'offline_processing_tasks': None,
            'detail': f'{err_code}: {err_msg}',
        }

    data = envelope.get('Data') if isinstance(envelope, dict) and isinstance(envelope.get('Data'), dict) else envelope
    if not isinstance(data, dict):
        data = {}

    licensed_routes = _first_int(
        data,
        ('LicensedRoutes', 'licensed_routes', 'LicenseRoutes', 'TotalRoutes', 'Routes', 'MaxRoutes'),
    )
    if licensed_routes is None:
        lic_obj = data.get('License') if isinstance(data.get('License'), dict) else data.get('license')
        if isinstance(lic_obj, dict):
            licensed_routes = _first_int(lic_obj, ('Routes', 'routes', 'LicensedRoutes', 'licensed_routes'))

    offline_processing = _first_int(
        data,
        ('OfflineProcessingTasks', 'offline_processing_tasks', 'ProcessingTasks', 'processing_tasks'),
    )
    if offline_processing is None:
        off_obj = data.get('Offline') if isinstance(data.get('Offline'), dict) else data.get('offline')
        if isinstance(off_obj, dict):
            offline_processing = _first_int(off_obj, ('ProcessingTasks', 'processing_tasks'))

    license_invalid = data.get('LicenseValid') is False or data.get('license_valid') is False or data.get('Licensed') is False
    ok = 200 <= resp.status_code < 300 and not license_invalid
    if not (200 <= resp.status_code < 300):
        detail = f'HTTP {resp.status_code}'
    elif license_invalid:
        detail = 'ASR 授权无效或已过期'
    else:
        parts: list[str] = []
        if licensed_routes is not None:
            parts.append(f'授权路数 {licensed_routes}')
        if offline_processing is not None:
            parts.append(f'离线处理中 {offline_processing}')
        detail = f'ok（{"，".join(parts)}）' if parts else 'ok'

    return {
        'ok': ok,
        'latency_ms': latency_ms,
        'licensed_routes': licensed_routes,
        'offline_processing_tasks': offline_processing,
        'detail': detail,
    }


_STREAM_CHUNK_BYTES = 65_536


async def _iter_file_async(fh: BinaryIO, *, chunk_size: int = _STREAM_CHUNK_BYTES) -> AsyncIterator[bytes]:
    while True:
        chunk = await asyncio.to_thread(fh.read, chunk_size)
        if not chunk:
            break
        yield chunk


def _iter_file_sync(fh: BinaryIO, *, chunk_size: int = _STREAM_CHUNK_BYTES) -> Iterator[bytes]:
    while True:
        chunk = fh.read(chunk_size)
        if not chunk:
            break
        yield chunk


async def create_asr_upload_task(
    client: httpx.AsyncClient,
    base_url: str,
    audio_bytes: bytes | bytearray | Path | str | BinaryIO,
    filename: str,
    *,
    hotword_id: str = '',
    allowed_output_languages: str = 'zh,en',
    timeout: float = 120.0,
    content_length: int | None = None,
) -> dict[str, Any]:
    """Upload audio bytes or stream a binary file to `POST /api/asr/create_task_upload`."""
    try:
        norm_base = normalize_asr_base_url(base_url)
    except ValueError as exc:
        raise AsrClientError(400, 'INVALID_ASR_URL', str(exc)) from exc

    params = build_asr_upload_params(
        filename,
        hotword_id=hotword_id,
        allowed_output_languages=allowed_output_languages,
    )
    headers = {
        'Content-Type': _media_type_for_filename(filename),
        'Accept': 'application/json',
    }

    owned_fh: BinaryIO | None = None
    fallback_bytes = 0
    if isinstance(audio_bytes, (bytes, bytearray)):
        if not audio_bytes:
            raise AsrClientError(422, 'EMPTY_AUDIO', '上传音频内容为空。')
        content: Any = bytes(audio_bytes)
        fallback_bytes = len(content)
    elif isinstance(audio_bytes, (str, Path)):
        path = Path(audio_bytes)
        try:
            file_size = path.stat().st_size
        except OSError as exc:
            raise AsrClientError(422, 'EMPTY_AUDIO', f'无法读取音频文件：{type(exc).__name__}') from exc
        if file_size <= 0:
            raise AsrClientError(422, 'EMPTY_AUDIO', '上传音频内容为空。')
        owned_fh = path.open('rb')
        headers['Content-Length'] = str(file_size)
        content = _iter_file_async(owned_fh)
        fallback_bytes = file_size
    elif hasattr(audio_bytes, 'read'):
        size = content_length
        if size is None and hasattr(audio_bytes, 'fileno'):
            try:
                size = os.fstat(audio_bytes.fileno()).st_size
            except (OSError, ValueError):
                size = None
        if size is not None:
            if size <= 0:
                raise AsrClientError(422, 'EMPTY_AUDIO', '上传音频内容为空。')
            headers['Content-Length'] = str(size)
            fallback_bytes = int(size)
        content = _iter_file_async(audio_bytes)
    else:
        raise AsrClientError(422, 'EMPTY_AUDIO', '上传音频内容无效。')

    try:
        resp = await client.post(
            f'{norm_base}/api/asr/create_task_upload',
            params=params,
            content=content,
            headers=headers,
            timeout=httpx.Timeout(timeout, connect=10.0),
        )
    except httpx.HTTPError as exc:
        _raise_http_error(exc)
    finally:
        if owned_fh is not None:
            try:
                owned_fh.close()
            except OSError:
                pass
    return _parse_create_response(resp, fallback_bytes=fallback_bytes)


async def get_asr_task_status(
    client: httpx.AsyncClient,
    base_url: str,
    task_id: int,
    *,
    start_seq: int = 1,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Query `GET /api/asr/task_status?TaskId={task_id}` and normalize progress/results."""
    try:
        norm_base = normalize_asr_base_url(base_url)
    except ValueError as exc:
        raise AsrClientError(400, 'INVALID_ASR_URL', str(exc)) from exc
    if start_seq < 1:
        raise AsrClientError(422, 'INVALID_START_SEQ', 'start_seq 须为正整数。')

    try:
        resp = await client.get(
            f'{norm_base}/api/asr/task_status',
            params={'TaskId': str(int(task_id))},
            headers={'Accept': 'application/json'},
            timeout=httpx.Timeout(timeout, connect=5.0),
        )
    except httpx.HTTPError as exc:
        _raise_http_error(exc)
    return _parse_status_response(resp, task_id, start_seq=start_seq)


async def cancel_asr_task(
    client: httpx.AsyncClient,
    base_url: str,
    task_id: int,
    *,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Cancel an in-flight ASR task via `POST /api/asr/cancel_task`."""
    try:
        norm_base = normalize_asr_base_url(base_url)
    except ValueError as exc:
        raise AsrClientError(400, 'INVALID_ASR_URL', str(exc)) from exc

    try:
        resp = await client.post(
            f'{norm_base}/api/asr/cancel_task',
            json={'TaskId': int(task_id)},
            headers={'Accept': 'application/json'},
            timeout=httpx.Timeout(timeout, connect=5.0),
        )
    except httpx.HTTPError as exc:
        _raise_http_error(exc)
    return _parse_cancel_response(resp, task_id)


def transcribe_audio_file_sync(
    base_url: str,
    audio_path: str | Path,
    *,
    hotword_id: str = '',
    poll_interval: float = 2.0,
    timeout_seconds: float = 600.0,
    start_seq: int = 1,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Blocking CLI helper: upload audio, poll until done, and attempt cancel on timeout."""
    try:
        norm_base = normalize_asr_base_url(base_url)
    except ValueError as exc:
        raise AsrClientError(400, 'INVALID_ASR_URL', str(exc)) from exc
    if start_seq < 1:
        raise AsrClientError(422, 'INVALID_START_SEQ', 'start_seq 须为正整数。')

    path = Path(audio_path)
    if not path.is_file():
        raise FileNotFoundError(f'音频文件不存在：{path}')
    ext = path.suffix.lower()
    if ext not in ALLOWED_AUDIO_EXTENSIONS:
        raise AsrClientError(
            422,
            'UNSUPPORTED_AUDIO_FORMAT',
            f'不支持的音频格式 {ext or "(无扩展名)"}，仅支持 {", ".join(sorted(ALLOWED_AUDIO_EXTENSIONS))}。',
        )
    file_size = path.stat().st_size
    if file_size <= 0:
        raise AsrClientError(422, 'EMPTY_AUDIO', '音频文件为空。')

    owned_client: httpx.Client | None = None
    active_client = client
    if active_client is None:
        owned_client = httpx.Client(trust_env=False, follow_redirects=False)
        active_client = owned_client

    try:
        params = build_asr_upload_params(path.name, hotword_id=hotword_id)
        headers = {
            'Content-Type': _media_type_for_filename(path.name),
            'Content-Length': str(file_size),
            'Accept': 'application/json',
        }
        try:
            with path.open('rb') as audio_fh:
                create_resp = active_client.post(
                    f'{norm_base}/api/asr/create_task_upload',
                    params=params,
                    content=_iter_file_sync(audio_fh),
                    headers=headers,
                    timeout=httpx.Timeout(120.0, connect=10.0),
                )
        except httpx.HTTPError as exc:
            _raise_http_error(exc)
        created = _parse_create_response(create_resp, fallback_bytes=file_size)
        task_id = created['task_id']

        deadline = monotonic() + max(0.0, float(timeout_seconds))
        while True:
            try:
                status_resp = active_client.get(
                    f'{norm_base}/api/asr/task_status',
                    params={'TaskId': str(task_id)},
                    headers={'Accept': 'application/json'},
                    timeout=httpx.Timeout(15.0, connect=5.0),
                )
            except httpx.HTTPError as exc:
                _raise_http_error(exc)
            status_data = _parse_status_response(status_resp, task_id, start_seq=start_seq)
            status = status_data['status']
            if status == 'succeeded':
                return status_data
            if status == 'failed':
                raise AsrClientError(
                    502,
                    'ASR_TASK_FAILED',
                    status_data.get('error_message') or f'ASR 任务 {task_id} 识别失败。',
                )
            if status == 'canceled':
                raise AsrClientError(499, 'ASR_TASK_CANCELED', f'ASR 任务 {task_id} 已取消。')

            remaining = deadline - monotonic()
            if remaining <= 0:
                try:
                    active_client.post(
                        f'{norm_base}/api/asr/cancel_task',
                        json={'TaskId': task_id},
                        headers={'Accept': 'application/json'},
                        timeout=httpx.Timeout(10.0, connect=5.0),
                    )
                except httpx.HTTPError:
                    pass
                raise AsrClientError(
                    504,
                    'ASR_TASK_TIMEOUT',
                    f'ASR 任务 {task_id} 在 {timeout_seconds} 秒内未完成，已尝试取消。',
                )
            sleep(min(max(0.0, float(poll_interval)), remaining))
    finally:
        if owned_client is not None:
            owned_client.close()
