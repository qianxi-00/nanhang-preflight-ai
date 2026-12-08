"""Persistent JSON snapshot archive store and shared SOP history summarizers."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from threading import Lock
from time import sleep
from typing import Any
from uuid import uuid4

log = logging.getLogger('test_console.history_store')

DEFAULT_MAX_HISTORY_BYTES = 10 * 1024 * 1024
RECORD_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
_MEETING_INFO_KEYS = (
    'flight_no',
    'flight_date',
    'aircraft_type',
    'departure',
    'arrival',
    'crew_leader_name',
    'crew_leader_employee_no',
    'department',
)
_TASK_STAGE_KEYS = ('main_final', 'supplement_final', 'minutes_generate')


class SnapshotTooLargeError(ValueError):
    """Raised when a serialized snapshot exceeds the configured max_bytes limit."""


def now_utc_iso() -> str:
    """Return current UTC timestamp formatted as ISO-8601Z."""
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def format_utc_iso(ts: float | int | None) -> str | None:
    """Convert a Unix epoch timestamp in seconds to ISO-8601Z, or None."""
    if ts is None or isinstance(ts, bool):
        return None
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    except (OSError, OverflowError, TypeError, ValueError):
        return None


def parse_iso_timestamp(value: Any) -> float:
    """Parse an ISO-8601 timestamp string to epoch seconds for stable sorting."""
    if not isinstance(value, str) or not value.strip():
        return 0.0
    raw = value.strip()
    if raw.endswith('Z'):
        raw = raw[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def validate_record_id(record_id: str, *, root_dir: Path | None = None) -> str:
    """Validate an archive record_id and verify it resolves strictly inside root_dir."""
    if not isinstance(record_id, str) or not record_id:
        raise ValueError('record_id 不能为空。')
    if record_id.startswith('db:') or '..' in record_id or '/' in record_id or '\\' in record_id:
        raise ValueError('record_id 包含非法前缀或路径字符。')
    if not RECORD_ID_RE.fullmatch(record_id):
        raise ValueError('record_id 格式无效（须以字母或数字开头，长度 1-128，仅支持字母、数字、._-）。')
    if root_dir is not None:
        resolved_root = Path(root_dir).resolve()
        candidate = (resolved_root / f'{record_id}.json').resolve()
        try:
            candidate.relative_to(resolved_root)
        except ValueError as exc:
            raise ValueError('record_id 解析路径越界。') from exc
    return record_id


def derive_archive_record_id(meeting_id: str) -> str:
    """Generate a safe, deterministic `arch-...` record_id from a meeting_id."""
    cleaned = re.sub(r'[^A-Za-z0-9._-]+', '-', meeting_id.strip())
    while '..' in cleaned:
        cleaned = cleaned.replace('..', '-')
    cleaned = re.sub(r'-{2,}', '-', cleaned).strip('._-')
    if not cleaned:
        return f'arch-{uuid4().hex[:12]}'
    candidate = f'arch-{cleaned}'
    if len(candidate) > 128:
        digest = sha256(meeting_id.encode('utf-8')).hexdigest()[:8]
        candidate = f"arch-{cleaned[:114].rstrip('._-')}-{digest}"
    return validate_record_id(candidate)


def normalize_meeting_info(raw_info: Any) -> dict[str, Any]:
    """Normalize meeting_info dict with standard string keys."""
    if raw_info is None:
        raw: dict[str, Any] = {}
    elif isinstance(raw_info, dict):
        raw = raw_info
    else:
        raise ValueError('meeting_info 须为 JSON 对象。')
    info: dict[str, Any] = {}
    for key in _MEETING_INFO_KEYS:
        val = raw.get(key)
        info[key] = '' if val is None else str(val).strip()
    for key, val in raw.items():
        if key not in info:
            info[key] = val
    return info


def format_route(meeting_info: dict[str, Any] | None) -> str:
    """Format departure -> arrival route string from meeting_info."""
    if not isinstance(meeting_info, dict):
        return ''
    dep = str(meeting_info.get('departure') or '').strip()
    arr = str(meeting_info.get('arrival') or '').strip()
    if dep and arr:
        return f'{dep} → {arr}'
    return dep or arr


def default_meeting_title(meeting_id: str, meeting_info: dict[str, Any] | None) -> str:
    """Build a readable default title from flight_no, route, and meeting_id."""
    flight_no = str((meeting_info or {}).get('flight_no') or '').strip()
    route = format_route(meeting_info)
    if flight_no and route:
        return f'{flight_no} · {route}'
    if flight_no:
        return flight_no
    if route:
        return f'{meeting_id} · {route}'
    return meeting_id


def extract_task_duration_ms(task: dict[str, Any] | None) -> int | None:
    """Extract processing_duration_ms from task field or numeric/ISO start/end timestamps."""
    if not isinstance(task, dict):
        return None
    raw_ms = task.get('processing_duration_ms')
    if isinstance(raw_ms, (int, float)) and not isinstance(raw_ms, bool):
        return max(0, round(float(raw_ms)))
    started = task.get('started_at')
    ended = task.get('ended_at')
    if (
        isinstance(started, (int, float))
        and not isinstance(started, bool)
        and isinstance(ended, (int, float))
        and not isinstance(ended, bool)
    ):
        return max(0, round((float(ended) - float(started)) * 1000))
    if isinstance(started, str) and isinstance(ended, str):
        s_ts = parse_iso_timestamp(started)
        e_ts = parse_iso_timestamp(ended)
        if s_ts > 0 and e_ts >= s_ts:
            return max(0, round((e_ts - s_ts) * 1000))
    return None


def extract_stage_coverage(task: dict[str, Any] | None, stage: str) -> str | None:
    """Extract `covered/total` string (e.g. `7/13`) from a task dict for a given stage."""
    if not isinstance(task, dict):
        return None
    result = task.get('result')
    if not isinstance(result, dict):
        return None

    stage_norm = (stage or '').strip().lower()
    is_minutes = stage_norm in ('minutes_generate', 'minutes_final', 'final', 'minutes') or (
        task.get('kind') == 'minutes_generate'
    )

    coverage: dict[str, Any] | None = None
    if is_minutes:
        for key in ('final_sop_coverage', 'sop_coverage', 'sop_review'):
            candidate = result.get(key)
            if isinstance(candidate, dict):
                coverage = candidate
                break
        if coverage is None and any(
            k in result for k in ('covered_rule_count', 'total_rule_count', 'rules')
        ):
            coverage = result
    else:
        if any(k in result for k in ('covered_rule_count', 'total_rule_count', 'rules')):
            coverage = result
        else:
            for key in ('sop_coverage', 'sop_review', 'final_sop_coverage'):
                candidate = result.get(key)
                if isinstance(candidate, dict):
                    coverage = candidate
                    break

    if not isinstance(coverage, dict):
        return None

    rules = coverage.get('rules') if isinstance(coverage.get('rules'), list) else None
    total = coverage.get('total_rule_count')
    if isinstance(total, bool) or not isinstance(total, (int, float)):
        total_int = len(rules) if rules is not None else None
    else:
        total_int = int(total)

    covered = coverage.get('covered_rule_count')
    if isinstance(covered, bool) or not isinstance(covered, (int, float)):
        covered_int = (
            sum(1 for item in rules if isinstance(item, dict) and item.get('status') == 'covered')
            if rules is not None
            else None
        )
    else:
        covered_int = int(covered)

    if total_int is None or covered_int is None or total_int <= 0:
        return None
    return f'{max(0, covered_int)}/{total_int}'


def _task_has_minutes(task: dict[str, Any] | None) -> bool:
    if not isinstance(task, dict):
        return False
    if task.get('status') != 'succeeded':
        return False
    result = task.get('result')
    return isinstance(result, dict) and bool(result)


def _overall_status(tasks: dict[str, Any]) -> str:
    for key in ('minutes_generate', 'supplement_final', 'main_final'):
        task = tasks.get(key)
        if isinstance(task, dict):
            status = task.get('status')
            if isinstance(status, str) and status.strip():
                return status.strip()
    return 'pending'


def build_history_summary(
    *,
    record_id: str,
    meeting_id: str,
    source: str,
    pinned: bool,
    title: str,
    notes: str,
    meeting_info: dict[str, Any],
    main_segment_count: int,
    supplement_segment_count: int,
    tasks: dict[str, Any],
    updated_at: str | None,
) -> dict[str, Any]:
    """Build the standardized summary item shared by archived and DB history records."""
    route = format_route(meeting_info)
    resolved_title = title.strip() if isinstance(title, str) and title.strip() else default_meeting_title(
        meeting_id, meeting_info
    )
    main_task = tasks.get('main_final') if isinstance(tasks, dict) else None
    supp_task = tasks.get('supplement_final') if isinstance(tasks, dict) else None
    min_task = tasks.get('minutes_generate') if isinstance(tasks, dict) else None

    return {
        'record_id': record_id,
        'meeting_id': meeting_id,
        'source': source,
        'pinned': bool(pinned),
        'title': resolved_title,
        'notes': notes if isinstance(notes, str) else '',
        'flight_no': str(meeting_info.get('flight_no') or ''),
        'flight_date': str(meeting_info.get('flight_date') or ''),
        'route': route,
        'aircraft_type': str(meeting_info.get('aircraft_type') or ''),
        'crew_leader_name': str(meeting_info.get('crew_leader_name') or ''),
        'main_segment_count': max(0, int(main_segment_count)),
        'supplement_segment_count': max(0, int(supplement_segment_count)),
        'main_cov': extract_stage_coverage(main_task, 'main_final'),
        'supplement_cov': extract_stage_coverage(supp_task, 'supplement_final'),
        'final_cov': extract_stage_coverage(min_task, 'minutes_generate'),
        'main_ms': extract_task_duration_ms(main_task),
        'supplement_ms': extract_task_duration_ms(supp_task),
        'minutes_ms': extract_task_duration_ms(min_task),
        'has_minutes': _task_has_minutes(min_task),
        'status': _overall_status(tasks if isinstance(tasks, dict) else {}),
        'updated_at': updated_at,
    }


def summarize_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Build a list-view summary dict from a full `schema_version: 1` snapshot."""
    if not isinstance(snapshot, dict):
        raise ValueError('快照须为 JSON 对象。')
    meeting_id = str(snapshot.get('meeting_id') or '').strip()
    if not meeting_id:
        raise ValueError('快照缺少非空 meeting_id。')
    info = normalize_meeting_info(snapshot.get('meeting_info'))
    main_segs = snapshot.get('main_segments')
    supp_segs = snapshot.get('supplement_segments')
    tasks = snapshot.get('tasks')
    if not isinstance(main_segs, list) or not isinstance(supp_segs, list) or not isinstance(tasks, dict):
        raise ValueError('快照缺少有效的分句或任务字段。')

    updated_at = snapshot.get('updated_at') or snapshot.get('created_at')
    return build_history_summary(
        record_id=str(snapshot.get('record_id') or ''),
        meeting_id=meeting_id,
        source=str(snapshot.get('source') or 'archived'),
        pinned=bool(snapshot.get('pinned', False)),
        title=str(snapshot.get('title') or ''),
        notes=str(snapshot.get('notes') or ''),
        meeting_info=info,
        main_segment_count=len(main_segs),
        supplement_segment_count=len(supp_segs),
        tasks=tasks,
        updated_at=updated_at if isinstance(updated_at, str) and updated_at.strip() else None,
    )


def normalize_snapshot(
    snapshot: dict[str, Any],
    *,
    record_id: str | None = None,
    title: str | None = None,
    notes: str | None = None,
    pinned: bool | None = None,
    existing: dict[str, Any] | None = None,
    root_dir: Path | None = None,
    copy_payload: bool = True,
) -> dict[str, Any]:
    """Validate and normalize an archived SOP snapshot into `schema_version: 1`."""
    if not isinstance(snapshot, dict):
        raise ValueError('快照须为 JSON 对象。')

    schema_ver = snapshot.get('schema_version')
    if schema_ver is not None and (isinstance(schema_ver, bool) or schema_ver != 1):
        raise ValueError('仅支持 schema_version=1 的快照格式。')

    raw_meeting_id = snapshot.get('meeting_id')
    if not isinstance(raw_meeting_id, str) or not raw_meeting_id.strip():
        raise ValueError('快照缺少非空 meeting_id。')
    meeting_id = raw_meeting_id.strip()

    rules = snapshot.get('rules')
    main_segments = snapshot.get('main_segments')
    supplement_segments = snapshot.get('supplement_segments')
    tasks_raw = snapshot.get('tasks')

    if not isinstance(rules, list):
        raise ValueError('快照字段 rules 须为数组。')
    if not isinstance(main_segments, list):
        raise ValueError('快照字段 main_segments 须为数组。')
    if not isinstance(supplement_segments, list):
        raise ValueError('快照字段 supplement_segments 须为数组。')
    if not isinstance(tasks_raw, dict):
        raise ValueError('快照字段 tasks 须为对象。')

    tasks: dict[str, Any] = {}
    for stage_key in _TASK_STAGE_KEYS:
        val = tasks_raw.get(stage_key)
        if val is not None and not isinstance(val, dict):
            raise ValueError(f'快照字段 tasks.{stage_key} 须为对象或 null。')
        tasks[stage_key] = deepcopy(val) if val is not None else None
    for extra_key, extra_val in tasks_raw.items():
        if extra_key not in tasks:
            tasks[extra_key] = deepcopy(extra_val)

    meeting_info = normalize_meeting_info(snapshot.get('meeting_info'))

    # Resolve record_id: explicit override wins; db:-prefixed imports convert to safe arch-* IDs.
    if record_id is not None:
        resolved_record_id = validate_record_id(record_id, root_dir=root_dir)
    else:
        snap_rid = snapshot.get('record_id')
        if snap_rid is None or (isinstance(snap_rid, str) and (not snap_rid.strip() or snap_rid.startswith('db:'))):
            resolved_record_id = derive_archive_record_id(meeting_id)
            validate_record_id(resolved_record_id, root_dir=root_dir)
        elif isinstance(snap_rid, str):
            resolved_record_id = validate_record_id(snap_rid, root_dir=root_dir)
        else:
            raise ValueError('快照 record_id 须为字符串。')

    now_iso = now_utc_iso()
    raw_created = snapshot.get('created_at')
    if isinstance(raw_created, str) and raw_created.strip():
        created_at = raw_created.strip()
    elif isinstance(existing, dict) and isinstance(existing.get('created_at'), str) and existing['created_at'].strip():
        created_at = existing['created_at'].strip()
    else:
        created_at = now_iso

    raw_updated = snapshot.get('updated_at')
    if isinstance(raw_updated, str) and raw_updated.strip():
        updated_at = raw_updated.strip()
    else:
        updated_at = now_iso

    if title is not None:
        if not isinstance(title, str):
            raise ValueError('title 须为字符串。')
        resolved_title = title.strip() or default_meeting_title(meeting_id, meeting_info)
    else:
        raw_title = snapshot.get('title')
        resolved_title = (
            raw_title.strip()
            if isinstance(raw_title, str) and raw_title.strip()
            else default_meeting_title(meeting_id, meeting_info)
        )

    if notes is not None:
        if not isinstance(notes, str):
            raise ValueError('notes 须为字符串。')
        resolved_notes = notes
    else:
        raw_notes = snapshot.get('notes')
        resolved_notes = raw_notes if isinstance(raw_notes, str) else ''

    if pinned is not None:
        resolved_pinned = bool(pinned)
    else:
        resolved_pinned = bool(snapshot.get('pinned', False))

    return {
        'schema_version': 1,
        'record_id': resolved_record_id,
        'source': 'archived',
        'pinned': resolved_pinned,
        'title': resolved_title,
        'notes': resolved_notes,
        'created_at': created_at,
        'updated_at': updated_at,
        'meeting_id': meeting_id,
        'meeting_info': meeting_info,
        'rules': deepcopy(rules) if copy_payload else rules,
        'main_segments': deepcopy(main_segments) if copy_payload else main_segments,
        'supplement_segments': deepcopy(supplement_segments) if copy_payload else supplement_segments,
        'tasks': tasks,
    }


def _resolve_sop_record_id(
    snapshot: dict[str, Any],
    *,
    record_id: str | None = None,
    root_dir: Path | None = None,
) -> str:
    if not isinstance(snapshot, dict):
        raise ValueError('快照须为 JSON 对象。')
    meeting_id = snapshot.get('meeting_id')
    if not isinstance(meeting_id, str) or not meeting_id.strip():
        raise ValueError('快照缺少非空 meeting_id。')
    meeting_id = meeting_id.strip()
    if record_id is not None:
        return validate_record_id(record_id, root_dir=root_dir)
    snap_rid = snapshot.get('record_id')
    if snap_rid is None or (isinstance(snap_rid, str) and (not snap_rid.strip() or snap_rid.startswith('db:'))):
        return validate_record_id(derive_archive_record_id(meeting_id), root_dir=root_dir)
    if isinstance(snap_rid, str):
        return validate_record_id(snap_rid, root_dir=root_dir)
    raise ValueError('快照 record_id 须为字符串。')


def _resolve_qa_record_id(
    snapshot: dict[str, Any],
    *,
    record_id: str | None = None,
    root_dir: Path | None = None,
) -> str:
    if not isinstance(snapshot, dict):
        raise ValueError('QA 快照须为 JSON 对象。')
    session_id = snapshot.get('session_id')
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError('QA 快照缺少非空 session_id。')
    session_id = session_id.strip()
    if record_id is not None:
        return validate_record_id(record_id, root_dir=root_dir)
    snap_rid = snapshot.get('record_id')
    if snap_rid is None or (isinstance(snap_rid, str) and (not snap_rid.strip() or snap_rid.startswith('db:'))):
        return _derive_prefixed_record_id('arch-qa', session_id, root_dir=root_dir)
    if isinstance(snap_rid, str):
        return validate_record_id(snap_rid, root_dir=root_dir)
    raise ValueError('快照 record_id 须为字符串。')


def _resolve_risk_record_id(
    snapshot: dict[str, Any],
    *,
    record_id: str | None = None,
    root_dir: Path | None = None,
) -> str:
    if not isinstance(snapshot, dict):
        raise ValueError('风险解读快照须为 JSON 对象。')
    req_payload = snapshot.get('request_payload')
    if not isinstance(req_payload, dict):
        raise ValueError('风险解读快照缺少合法的 request_payload 对象。')
    rule_obj = req_payload.get('rule') if isinstance(req_payload.get('rule'), dict) else {}
    request_id = str(snapshot.get('request_id') or req_payload.get('request_id') or '').strip()
    run_id = str(snapshot.get('run_id') or request_id).strip()
    rule_id = str(snapshot.get('rule_id') or rule_obj.get('rule_id') or '-').strip()
    if record_id is not None:
        return validate_record_id(record_id, root_dir=root_dir)
    snap_rid = snapshot.get('record_id')
    if snap_rid is None or (isinstance(snap_rid, str) and (not snap_rid.strip() or snap_rid.startswith('db:'))):
        return _derive_prefixed_record_id('arch-risk', run_id or rule_id, root_dir=root_dir)
    if isinstance(snap_rid, str):
        return validate_record_id(snap_rid, root_dir=root_dir)
    raise ValueError('快照 record_id 须为字符串。')


class HistoryStore:
    """File-backed atomic JSON store for archived SOP test snapshots with stat-keyed summary cache."""

    def __init__(self, root_dir: Path, max_bytes: int = DEFAULT_MAX_HISTORY_BYTES):
        self.root_dir = Path(root_dir)
        self.max_bytes = max(1, int(max_bytes))
        self._cache_lock = Lock()
        self._summary_cache: dict[str, tuple[tuple[int, int, int], dict[str, Any]]] = {}
        self._key_locks_guard = Lock()
        self._key_locks: dict[str, Lock] = {}

    def _lock_for(self, rid: str) -> Lock:
        with self._key_locks_guard:
            lock = self._key_locks.get(rid)
            if lock is None:
                lock = Lock()
                self._key_locks[rid] = lock
            return lock

    def _record_path(self, record_id: str) -> Path:
        rid = self.validate_record_id(record_id)
        return self.root_dir.resolve() / f'{rid}.json'

    def validate_record_id(self, record_id: str) -> str:
        return validate_record_id(record_id, root_dir=self.root_dir)

    def normalize_snapshot(
        self,
        snapshot: dict[str, Any],
        *,
        record_id: str | None = None,
        title: str | None = None,
        notes: str | None = None,
        pinned: bool | None = None,
        existing: dict[str, Any] | None = None,
        copy_payload: bool = True,
    ) -> dict[str, Any]:
        return normalize_snapshot(
            snapshot,
            record_id=record_id,
            title=title,
            notes=notes,
            pinned=pinned,
            existing=existing,
            root_dir=self.root_dir,
            copy_payload=copy_payload,
        )

    def _read_existing_raw(self, path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            if path.stat().st_size > self.max_bytes:
                return None
            raw = path.read_text(encoding='utf-8')
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            return None

    def list_summaries(self) -> list[dict[str, Any]]:
        if not self.root_dir.exists():
            with self._cache_lock:
                self._summary_cache.clear()
            return []
        resolved_root = self.root_dir.resolve()
        entries: list[tuple[str, Path, tuple[int, int, int]]] = []
        seen_names: set[str] = set()
        try:
            with os.scandir(resolved_root) as it:
                for entry in it:
                    if not entry.name.endswith('.json'):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=True):
                            continue
                        st = entry.stat(follow_symlinks=True)
                    except OSError:
                        continue
                    entries.append((entry.name, Path(entry.path), (st.st_ino, st.st_mtime_ns, st.st_size)))
        except OSError:
            return []

        entries.sort(key=lambda item: item[0])
        summaries: list[dict[str, Any]] = []
        for name, path, stat_key in entries:
            seen_names.add(name)
            try:
                path.resolve().relative_to(resolved_root)
                rid = self.validate_record_id(path.stem)
            except (OSError, ValueError):
                log.warning('skipping invalid history snapshot filename: %s', name)
                continue
            if stat_key[2] > self.max_bytes:
                log.warning('skipping oversized history snapshot: %s', name)
                continue
            with self._cache_lock:
                cached = self._summary_cache.get(name)
            if cached is not None and cached[0] == stat_key:
                summaries.append(dict(cached[1]))
                continue
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
                normalized = self.normalize_snapshot(data, record_id=rid, copy_payload=False)
                summary = summarize_snapshot(normalized)
            except (OSError, UnicodeDecodeError, ValueError, TypeError, RecursionError) as exc:
                log.warning('skipping invalid history snapshot %s: %s', name, exc)
                continue
            with self._cache_lock:
                self._summary_cache[name] = (stat_key, summary)
            summaries.append(dict(summary))

        with self._cache_lock:
            for stale in [k for k in self._summary_cache if k not in seen_names]:
                del self._summary_cache[stale]
        return summaries

    def get_snapshot(self, record_id: str) -> dict[str, Any] | None:
        rid = self.validate_record_id(record_id)
        path = self._record_path(rid)
        if not path.is_file():
            return None
        if path.stat().st_size > self.max_bytes:
            raise SnapshotTooLargeError('归档快照文件超过大小上限。')
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise ValueError(f'归档快照读取失败：{type(exc).__name__}') from exc
        return self.normalize_snapshot(data, record_id=rid)

    def save_snapshot(
        self,
        snapshot: dict[str, Any],
        *,
        record_id: str | None = None,
        title: str | None = None,
        notes: str | None = None,
        pinned: bool | None = None,
    ) -> dict[str, Any]:
        rid = _resolve_sop_record_id(snapshot, record_id=record_id, root_dir=self.root_dir)
        target = self._record_path(rid)
        with self._lock_for(rid):
            existing = self._read_existing_raw(target)
            normalized = self.normalize_snapshot(
                snapshot,
                record_id=rid,
                title=title,
                notes=notes,
                pinned=pinned,
                existing=existing,
            )
            payload_bytes = json.dumps(normalized, ensure_ascii=False, indent=2).encode('utf-8')
            if len(payload_bytes) > self.max_bytes:
                raise SnapshotTooLargeError(f'归档快照超过上限（{self.max_bytes} 字节）。')
            _write_json_atomic(self.root_dir, target, rid, payload_bytes)
            with self._cache_lock:
                self._summary_cache.pop(target.name, None)
        return normalized

    def delete_snapshot(self, record_id: str) -> bool:
        rid = self.validate_record_id(record_id)
        path = self._record_path(rid)
        with self._lock_for(rid):
            if not path.is_file():
                return False
            path.unlink()
            with self._cache_lock:
                self._summary_cache.pop(path.name, None)
        return True


def _write_json_atomic(root_dir: Path, target: Path, rid: str, payload_bytes: bytes) -> None:
    resolved_root = root_dir.resolve()
    resolved_root.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode='wb',
            dir=resolved_root,
            prefix=f'.{rid}-',
            suffix='.tmp',
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(payload_bytes)
            tmp.flush()
            os.fsync(tmp.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp_path, target)
                tmp_path = None
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                sleep(0.02 * (attempt + 1))
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _derive_prefixed_record_id(prefix: str, key: str, *, root_dir: Path | None = None) -> str:
    cleaned = re.sub(r'[^A-Za-z0-9._-]+', '-', (key or '').strip())
    while '..' in cleaned:
        cleaned = cleaned.replace('..', '-')
    cleaned = re.sub(r'-{2,}', '-', cleaned).strip('._-')
    if not cleaned:
        return validate_record_id(f'{prefix}-{uuid4().hex[:12]}', root_dir=root_dir)
    candidate = f'{prefix}-{cleaned}'
    if len(candidate) > 128:
        digest = sha256(key.encode('utf-8')).hexdigest()[:8]
        keep = max(8, 128 - len(prefix) - 10)
        candidate = f"{prefix}-{cleaned[:keep].rstrip('._-')}-{digest}"
    return validate_record_id(candidate, root_dir=root_dir)


def _default_qa_title(session_id: str, turns: list[dict[str, Any]]) -> str:
    for turn in turns:
        q = str(turn.get('question') or '').strip()
        if q:
            return q if len(q) <= 36 else f'{q[:36]}…'
    return session_id


def normalize_qa_snapshot(
    snapshot: dict[str, Any],
    *,
    record_id: str | None = None,
    title: str | None = None,
    notes: str | None = None,
    pinned: bool | None = None,
    existing: dict[str, Any] | None = None,
    root_dir: Path | None = None,
    copy_payload: bool = True,
) -> dict[str, Any]:
    """Validate and normalize an archived QA session snapshot (`schema_version: 1, module: 'qa'`)."""
    if not isinstance(snapshot, dict):
        raise ValueError('QA 快照须为 JSON 对象。')
    schema_ver = snapshot.get('schema_version')
    if schema_ver is not None and (isinstance(schema_ver, bool) or schema_ver != 1):
        raise ValueError('仅支持 schema_version=1 的快照格式。')
    module_val = snapshot.get('module')
    if module_val is not None and module_val != 'qa':
        raise ValueError('快照 module 字段必须为 qa。')

    raw_session_id = snapshot.get('session_id')
    if not isinstance(raw_session_id, str) or not raw_session_id.strip():
        raise ValueError('QA 快照缺少非空 session_id。')
    session_id = raw_session_id.strip()

    raw_turns = snapshot.get('turns')
    if not isinstance(raw_turns, list) or not raw_turns:
        raise ValueError('QA 快照字段 turns 须为非空数组。')
    turns: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_turns):
        if not isinstance(item, dict):
            raise ValueError(f'QA 快照 turns[{idx}] 须为对象。')
        question = str(item.get('question') or '').strip()
        if not question:
            raise ValueError(f'QA 快照 turns[{idx}] 缺少非空 question。')
        req_id = str(item.get('request_id') or f'turn-{idx + 1}').strip()
        status = str(item.get('status') or 'supported').strip() or 'supported'
        answer = str(item.get('answer') or '')
        sources = item.get('sources') if isinstance(item.get('sources'), list) else []
        uncovered = item.get('uncovered') if isinstance(item.get('uncovered'), list) else []
        error = item.get('error') if isinstance(item.get('error'), dict) else None
        latency_raw = item.get('latency_ms')
        latency_ms = (
            max(0, round(float(latency_raw)))
            if isinstance(latency_raw, (int, float)) and not isinstance(latency_raw, bool)
            else None
        )
        created = item.get('created_at')
        turns.append(
            {
                'request_id': req_id,
                'question': question,
                'status': status,
                'answer': answer,
                'sources': deepcopy(sources) if copy_payload else sources,
                'uncovered': deepcopy(uncovered) if copy_payload else uncovered,
                'error': (deepcopy(error) if copy_payload else error),
                'latency_ms': latency_ms,
                'created_at': created if isinstance(created, str) and created.strip() else None,
            }
        )

    if record_id is not None:
        resolved_rid = validate_record_id(record_id, root_dir=root_dir)
    else:
        snap_rid = snapshot.get('record_id')
        if snap_rid is None or (isinstance(snap_rid, str) and (not snap_rid.strip() or snap_rid.startswith('db:'))):
            resolved_rid = _derive_prefixed_record_id('arch-qa', session_id, root_dir=root_dir)
        elif isinstance(snap_rid, str):
            resolved_rid = validate_record_id(snap_rid, root_dir=root_dir)
        else:
            raise ValueError('快照 record_id 须为字符串。')

    now_iso = now_utc_iso()
    raw_created = snapshot.get('created_at')
    if isinstance(raw_created, str) and raw_created.strip():
        created_at = raw_created.strip()
    elif isinstance(existing, dict) and isinstance(existing.get('created_at'), str) and existing['created_at'].strip():
        created_at = existing['created_at'].strip()
    else:
        created_at = now_iso

    raw_updated = snapshot.get('updated_at')
    updated_at = raw_updated.strip() if isinstance(raw_updated, str) and raw_updated.strip() else now_iso

    if title is not None:
        if not isinstance(title, str):
            raise ValueError('title 须为字符串。')
        resolved_title = title.strip() or _default_qa_title(session_id, turns)
    else:
        raw_title = snapshot.get('title')
        resolved_title = (
            raw_title.strip()
            if isinstance(raw_title, str) and raw_title.strip()
            else _default_qa_title(session_id, turns)
        )

    if notes is not None:
        if not isinstance(notes, str):
            raise ValueError('notes 须为字符串。')
        resolved_notes = notes
    else:
        raw_notes = snapshot.get('notes')
        resolved_notes = raw_notes if isinstance(raw_notes, str) else ''

    resolved_pinned = bool(pinned) if pinned is not None else bool(snapshot.get('pinned', False))

    return {
        'schema_version': 1,
        'module': 'qa',
        'record_id': resolved_rid,
        'source': 'archived',
        'pinned': resolved_pinned,
        'title': resolved_title,
        'notes': resolved_notes,
        'created_at': created_at,
        'updated_at': updated_at,
        'session_id': session_id,
        'turns': turns,
    }


def summarize_qa_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Build list-view summary for a QA session snapshot."""
    turns = snapshot.get('turns') if isinstance(snapshot.get('turns'), list) else []
    last_turn = turns[-1] if turns and isinstance(turns[-1], dict) else {}
    first_turn = turns[0] if turns and isinstance(turns[0], dict) else {}
    source_count = sum(
        len(t.get('sources') or []) for t in turns if isinstance(t, dict) and isinstance(t.get('sources'), list)
    )
    return {
        'module': 'qa',
        'record_id': str(snapshot.get('record_id') or ''),
        'session_id': str(snapshot.get('session_id') or ''),
        'source': str(snapshot.get('source') or 'archived'),
        'pinned': bool(snapshot.get('pinned', False)),
        'title': str(snapshot.get('title') or _default_qa_title(str(snapshot.get('session_id') or ''), turns)),
        'notes': str(snapshot.get('notes') or ''),
        'turn_count': len(turns),
        'first_question': str(first_turn.get('question') or ''),
        'last_question': str(last_turn.get('question') or ''),
        'status': str(last_turn.get('status') or 'pending'),
        'source_count': source_count,
        'updated_at': snapshot.get('updated_at') or snapshot.get('created_at'),
    }


def _default_risk_title(rule_name: str, rule_id: str, flight_no: str) -> str:
    label = rule_name.strip() or rule_id.strip() or 'AI 风险解读'
    return f'{flight_no.strip()} · {label}' if flight_no.strip() else label


def normalize_risk_snapshot(
    snapshot: dict[str, Any],
    *,
    record_id: str | None = None,
    title: str | None = None,
    notes: str | None = None,
    pinned: bool | None = None,
    existing: dict[str, Any] | None = None,
    root_dir: Path | None = None,
    copy_payload: bool = True,
) -> dict[str, Any]:
    """Validate and normalize an archived AI risk interpretation snapshot (`schema_version: 1, module: 'risk'`)."""
    if not isinstance(snapshot, dict):
        raise ValueError('风险解读快照须为 JSON 对象。')
    schema_ver = snapshot.get('schema_version')
    if schema_ver is not None and (isinstance(schema_ver, bool) or schema_ver != 1):
        raise ValueError('仅支持 schema_version=1 的快照格式。')
    module_val = snapshot.get('module')
    if module_val is not None and module_val != 'risk':
        raise ValueError('快照 module 字段必须为 risk。')

    req_payload = snapshot.get('request_payload')
    if not isinstance(req_payload, dict):
        raise ValueError('风险解读快照缺少合法的 request_payload 对象。')
    resp_payload = snapshot.get('response_payload')
    if resp_payload is not None and not isinstance(resp_payload, dict):
        raise ValueError('风险解读快照 response_payload 须为 JSON 对象或 null。')

    flight_obj = req_payload.get('flight') if isinstance(req_payload.get('flight'), dict) else {}
    rule_obj = req_payload.get('rule') if isinstance(req_payload.get('rule'), dict) else {}

    request_id = str(snapshot.get('request_id') or req_payload.get('request_id') or '').strip()
    if not request_id:
        request_id = f'risk-req-{uuid4().hex[:8]}'
    run_id = str(snapshot.get('run_id') or request_id).strip()
    rule_id = str(snapshot.get('rule_id') or rule_obj.get('rule_id') or '-').strip()
    rule_name = str(snapshot.get('rule_name') or rule_obj.get('rule_name') or '').strip()
    flight_no = str(snapshot.get('flight_no') or flight_obj.get('flight_no') or '').strip()
    flight_date = str(snapshot.get('flight_date') or flight_obj.get('flight_date') or '').strip()

    http_status_raw = snapshot.get('http_status')
    if isinstance(http_status_raw, int) and not isinstance(http_status_raw, bool):
        http_status = http_status_raw
    else:
        http_status = 200 if str(snapshot.get('status') or '') == 'succeeded' else 500

    status = str(snapshot.get('status') or ('succeeded' if 200 <= http_status < 300 else 'failed')).strip()
    if status not in ('succeeded', 'failed'):
        status = 'succeeded' if 200 <= http_status < 300 else 'failed'

    error_code_raw = snapshot.get('error_code')
    if error_code_raw is None and status == 'failed' and isinstance(resp_payload, dict):
        error_code_raw = resp_payload.get('code')
    error_code = str(error_code_raw).strip() if isinstance(error_code_raw, str) and error_code_raw.strip() else None

    retryable_raw = snapshot.get('retryable')
    if retryable_raw is None and status == 'failed' and isinstance(resp_payload, dict):
        retryable_raw = resp_payload.get('retryable')
    retryable = bool(retryable_raw) if isinstance(retryable_raw, bool) else None

    truncated_raw = snapshot.get('knowledge_truncated')
    if truncated_raw is None and isinstance(resp_payload, dict):
        truncated_raw = resp_payload.get('knowledge_truncated')
    knowledge_truncated = bool(truncated_raw)

    dur_raw = snapshot.get('processing_duration_ms')
    if dur_raw is None and isinstance(resp_payload, dict):
        dur_raw = resp_payload.get('processing_duration_ms')
    processing_duration_ms = (
        max(0, round(float(dur_raw)))
        if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool)
        else None
    )

    if record_id is not None:
        resolved_rid = validate_record_id(record_id, root_dir=root_dir)
    else:
        snap_rid = snapshot.get('record_id')
        if snap_rid is None or (isinstance(snap_rid, str) and (not snap_rid.strip() or snap_rid.startswith('db:'))):
            resolved_rid = _derive_prefixed_record_id('arch-risk', run_id or rule_id, root_dir=root_dir)
        elif isinstance(snap_rid, str):
            resolved_rid = validate_record_id(snap_rid, root_dir=root_dir)
        else:
            raise ValueError('快照 record_id 须为字符串。')

    now_iso = now_utc_iso()
    raw_created = snapshot.get('created_at')
    if isinstance(raw_created, str) and raw_created.strip():
        created_at = raw_created.strip()
    elif isinstance(existing, dict) and isinstance(existing.get('created_at'), str) and existing['created_at'].strip():
        created_at = existing['created_at'].strip()
    else:
        created_at = now_iso

    raw_updated = snapshot.get('updated_at')
    updated_at = raw_updated.strip() if isinstance(raw_updated, str) and raw_updated.strip() else now_iso

    if title is not None:
        if not isinstance(title, str):
            raise ValueError('title 须为字符串。')
        resolved_title = title.strip() or _default_risk_title(rule_name, rule_id, flight_no)
    else:
        raw_title = snapshot.get('title')
        resolved_title = (
            raw_title.strip()
            if isinstance(raw_title, str) and raw_title.strip()
            else _default_risk_title(rule_name, rule_id, flight_no)
        )

    if notes is not None:
        if not isinstance(notes, str):
            raise ValueError('notes 须为字符串。')
        resolved_notes = notes
    else:
        raw_notes = snapshot.get('notes')
        resolved_notes = raw_notes if isinstance(raw_notes, str) else ''

    resolved_pinned = bool(pinned) if pinned is not None else bool(snapshot.get('pinned', False))

    return {
        'schema_version': 1,
        'module': 'risk',
        'record_id': resolved_rid,
        'source': 'archived',
        'pinned': resolved_pinned,
        'title': resolved_title,
        'notes': resolved_notes,
        'created_at': created_at,
        'updated_at': updated_at,
        'run_id': run_id,
        'request_id': request_id,
        'rule_id': rule_id,
        'rule_name': rule_name,
        'flight_no': flight_no,
        'flight_date': flight_date,
        'status': status,
        'http_status': http_status,
        'error_code': error_code,
        'retryable': retryable,
        'knowledge_truncated': knowledge_truncated,
        'processing_duration_ms': processing_duration_ms,
        'request_payload': deepcopy(req_payload) if copy_payload else req_payload,
        'response_payload': (deepcopy(resp_payload) if copy_payload else resp_payload) if resp_payload is not None else None,
    }


def summarize_risk_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Build list-view summary for an AI risk interpretation snapshot."""
    resp = snapshot.get('response_payload') if isinstance(snapshot.get('response_payload'), dict) else {}
    req = snapshot.get('request_payload') if isinstance(snapshot.get('request_payload'), dict) else {}
    factors = req.get('factors') if isinstance(req.get('factors'), list) else []
    rule_obj = req.get('rule') if isinstance(req.get('rule'), dict) else {}
    points = resp.get('briefing_points') if isinstance(resp.get('briefing_points'), list) else []
    refs = resp.get('references') if isinstance(resp.get('references'), list) else []
    return {
        'module': 'risk',
        'record_id': str(snapshot.get('record_id') or ''),
        'run_id': str(snapshot.get('run_id') or ''),
        'request_id': str(snapshot.get('request_id') or ''),
        'source': str(snapshot.get('source') or 'archived'),
        'pinned': bool(snapshot.get('pinned', False)),
        'title': str(
            snapshot.get('title')
            or _default_risk_title(
                str(snapshot.get('rule_name') or ''),
                str(snapshot.get('rule_id') or ''),
                str(snapshot.get('flight_no') or ''),
            )
        ),
        'notes': str(snapshot.get('notes') or ''),
        'rule_id': str(snapshot.get('rule_id') or ''),
        'rule_name': str(snapshot.get('rule_name') or ''),
        'combination_logic': rule_obj.get('combination_logic'),
        'flight_no': str(snapshot.get('flight_no') or ''),
        'flight_date': str(snapshot.get('flight_date') or ''),
        'factor_count': len(factors),
        'status': str(snapshot.get('status') or 'failed'),
        'http_status': int(snapshot.get('http_status') or 0),
        'error_code': snapshot.get('error_code'),
        'retryable': snapshot.get('retryable'),
        'knowledge_truncated': bool(snapshot.get('knowledge_truncated', False)),
        'processing_duration_ms': snapshot.get('processing_duration_ms'),
        'point_count': len(points),
        'reference_count': len(refs),
        'updated_at': snapshot.get('updated_at') or snapshot.get('created_at'),
    }


class _BaseSubHistoryStore:
    """Shared file-backed JSON archive store with stat-keyed summary cache and per-key locking."""

    def __init__(
        self,
        root_dir: Path,
        *,
        normalizer,
        summarizer,
        id_resolver,
        max_bytes: int = DEFAULT_MAX_HISTORY_BYTES,
    ):
        self.root_dir = Path(root_dir)
        self.max_bytes = max(1, int(max_bytes))
        self._normalizer = normalizer
        self._summarizer = summarizer
        self._id_resolver = id_resolver
        self._cache_lock = Lock()
        self._summary_cache: dict[str, tuple[tuple[int, int, int], dict[str, Any]]] = {}
        self._key_locks_guard = Lock()
        self._key_locks: dict[str, Lock] = {}

    def _lock_for(self, rid: str) -> Lock:
        with self._key_locks_guard:
            lock = self._key_locks.get(rid)
            if lock is None:
                lock = Lock()
                self._key_locks[rid] = lock
            return lock

    def _record_path(self, record_id: str) -> Path:
        rid = validate_record_id(record_id, root_dir=self.root_dir)
        return self.root_dir.resolve() / f'{rid}.json'

    def _read_existing_raw(self, path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            if path.stat().st_size > self.max_bytes:
                return None
            data = json.loads(path.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else None
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            return None

    def list_summaries(self) -> list[dict[str, Any]]:
        if not self.root_dir.exists():
            with self._cache_lock:
                self._summary_cache.clear()
            return []
        resolved_root = self.root_dir.resolve()
        entries: list[tuple[str, Path, tuple[int, int, int]]] = []
        seen_names: set[str] = set()
        try:
            with os.scandir(resolved_root) as it:
                for entry in it:
                    if not entry.name.endswith('.json'):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=True):
                            continue
                        st = entry.stat(follow_symlinks=True)
                    except OSError:
                        continue
                    entries.append((entry.name, Path(entry.path), (st.st_ino, st.st_mtime_ns, st.st_size)))
        except OSError:
            return []

        entries.sort(key=lambda item: item[0])
        summaries: list[dict[str, Any]] = []
        for name, path, stat_key in entries:
            seen_names.add(name)
            try:
                path.resolve().relative_to(resolved_root)
                rid = validate_record_id(path.stem, root_dir=self.root_dir)
            except (OSError, ValueError):
                continue
            if stat_key[2] > self.max_bytes:
                continue
            with self._cache_lock:
                cached = self._summary_cache.get(name)
            if cached is not None and cached[0] == stat_key:
                summaries.append(dict(cached[1]))
                continue
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
                normalized = self._normalizer(data, record_id=rid, root_dir=self.root_dir, copy_payload=False)
                summary = self._summarizer(normalized)
            except (OSError, UnicodeDecodeError, ValueError, TypeError, RecursionError) as exc:
                log.warning('skipping invalid snapshot %s: %s', name, exc)
                continue
            with self._cache_lock:
                self._summary_cache[name] = (stat_key, summary)
            summaries.append(dict(summary))

        with self._cache_lock:
            for stale in [k for k in self._summary_cache if k not in seen_names]:
                del self._summary_cache[stale]
        return summaries

    def get_snapshot(self, record_id: str) -> dict[str, Any] | None:
        rid = validate_record_id(record_id, root_dir=self.root_dir)
        path = self._record_path(rid)
        if not path.is_file():
            return None
        if path.stat().st_size > self.max_bytes:
            raise SnapshotTooLargeError('归档快照文件超过大小上限。')
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise ValueError(f'归档快照读取失败：{type(exc).__name__}') from exc
        return self._normalizer(data, record_id=rid, root_dir=self.root_dir)

    def save_snapshot(
        self,
        snapshot: dict[str, Any],
        *,
        record_id: str | None = None,
        title: str | None = None,
        notes: str | None = None,
        pinned: bool | None = None,
    ) -> dict[str, Any]:
        rid = self._id_resolver(snapshot, record_id=record_id, root_dir=self.root_dir)
        target = self._record_path(rid)
        with self._lock_for(rid):
            existing = self._read_existing_raw(target)
            normalized = self._normalizer(
                snapshot,
                record_id=rid,
                title=title,
                notes=notes,
                pinned=pinned,
                existing=existing,
                root_dir=self.root_dir,
            )
            payload_bytes = json.dumps(normalized, ensure_ascii=False, indent=2).encode('utf-8')
            if len(payload_bytes) > self.max_bytes:
                raise SnapshotTooLargeError(f'归档快照超过上限（{self.max_bytes} 字节）。')
            _write_json_atomic(self.root_dir, target, rid, payload_bytes)
            with self._cache_lock:
                self._summary_cache.pop(target.name, None)
        return normalized

    def delete_snapshot(self, record_id: str) -> bool:
        rid = validate_record_id(record_id, root_dir=self.root_dir)
        path = self._record_path(rid)
        with self._lock_for(rid):
            if not path.is_file():
                return False
            path.unlink()
            with self._cache_lock:
                self._summary_cache.pop(path.name, None)
        return True


class QaHistoryStore(_BaseSubHistoryStore):
    """File-backed atomic JSON store for archived QA session benchmarks."""

    def __init__(self, root_dir: Path, max_bytes: int = DEFAULT_MAX_HISTORY_BYTES):
        super().__init__(
            root_dir,
            normalizer=normalize_qa_snapshot,
            summarizer=summarize_qa_snapshot,
            id_resolver=_resolve_qa_record_id,
            max_bytes=max_bytes,
        )


class RiskHistoryStore(_BaseSubHistoryStore):
    """File-backed atomic JSON store for archived AI risk interpretation benchmarks."""

    def __init__(self, root_dir: Path, max_bytes: int = DEFAULT_MAX_HISTORY_BYTES):
        super().__init__(
            root_dir,
            normalizer=normalize_risk_snapshot,
            summarizer=summarize_risk_snapshot,
            id_resolver=_resolve_risk_record_id,
            max_bytes=max_bytes,
        )
