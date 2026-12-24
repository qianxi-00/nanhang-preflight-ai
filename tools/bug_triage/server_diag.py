"""Read-only SSH diagnostics and business transcript export for test host 192.168.16.69."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any

DEFAULT_DIAG_HOST = '192.168.16.69'
DEFAULT_ENV_DIR = '/data/caoke/.nanhang-sop-v07'
FALLBACK_SENDER_ENV = '/data/caoke/.nanhang-sop-v08-candidate/sender.env'
API_CONTAINER = 'nanhang-sop-v07-api-1'
INGRESS_CONTAINER = 'nanhang-sop-v07-ingress-1'
BACKGROUND_CONTAINERS: tuple[str, ...] = (
    'nanhang-sop-v07-worker-1',
    'nanhang-sop-v07-sender-1',
    'nanhang-sop-v07-qa-worker-1',
)

_HOST_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$')
_FLIGHT_RE = re.compile(r'^[A-Za-z0-9_-]{1,32}$')
_ISO_TS_RE = re.compile(
    r'^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?$'
)


class ServerDiagError(RuntimeError):
    """Raised when remote read-only SSH diagnostic collection fails."""


def _is_posix() -> bool:
    return os.name == 'posix'


def _validate_host(host: str) -> str:
    cleaned = (host or '').strip()
    if not cleaned or not _HOST_RE.match(cleaned):
        raise ValueError(f'Invalid SSH host: {host!r}')
    return cleaned


def _validate_utc_iso(value: str, field_name: str) -> str:
    cleaned = (value or '').strip()
    if not cleaned or not _ISO_TS_RE.match(cleaned):
        raise ValueError(f'Invalid UTC ISO timestamp for {field_name}: {value!r}')
    normalized = cleaned.replace(' ', 'T')
    try:
        dt = datetime.fromisoformat(normalized.replace('Z', '+00:00'))
    except ValueError as exc:
        raise ValueError(f'Invalid UTC ISO timestamp for {field_name}: {value!r}') from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat().replace('+00:00', 'Z')


def _validate_flight_no(flight_no: str | None) -> str | None:
    if flight_no is None:
        return None
    cleaned = flight_no.strip().upper()
    if not cleaned:
        return None
    if not _FLIGHT_RE.match(cleaned):
        raise ValueError(f'Invalid flight_no: {flight_no!r}')
    return cleaned


def _validate_record_id(record_id: int | None) -> int | None:
    if record_id is None:
        return None
    val = int(record_id)
    if val <= 0:
        raise ValueError(f'record_id must be a positive integer, got {record_id!r}')
    return val


def _run_remote_python(
    host: str,
    python_source: str,
    params: dict[str, Any],
    *,
    timeout: float = 90.0,
) -> dict[str, Any]:
    """Execute a read-only Python payload over SSH via stdin with CRLF stripping."""
    params_b64 = base64.b64encode(
        json.dumps(params, ensure_ascii=True, separators=(',', ':')).encode('utf-8')
    ).decode('ascii')
    script = (
        f"PARAMS_B64='{params_b64}' python3 - <<'PYEOF'\n"
        f'{python_source.rstrip()}\n'
        'PYEOF\n'
    )
    proc = subprocess.run(
        ['ssh', '--', host, "tr -d '\\r' | bash"],
        input=script,
        text=True,
        capture_output=True,
        encoding='utf-8',
        timeout=timeout,
    )
    if proc.returncode != 0:
        stderr_snippet = (proc.stderr or '').strip()[:400]
        raise ServerDiagError(
            f'SSH command on {host} exited with code {proc.returncode}: {stderr_snippet}'
        )
    stdout = (proc.stdout or '').strip()
    if not stdout:
        raise ServerDiagError(f'Empty JSON output from remote host {host}')
    try:
        decoded = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ServerDiagError(
            f'Invalid JSON output from remote host {host}: {stdout[:200]}'
        ) from exc
    if not isinstance(decoded, dict):
        raise ServerDiagError(f'Expected JSON object from remote host {host}')
    return decoded


def normalize_business_transcript_rows(
    record_id: int,
    rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Normalize OceanBase `icc_collab_transcript` rows into standard SOP segment JSON."""
    main_segments: list[dict[str, Any]] = []
    supplement_segments: list[dict[str, Any]] = []
    all_segments: list[dict[str, Any]] = []

    def _to_int_ms(val: Any) -> int | None:
        if val is None or isinstance(val, bool):
            return None
        try:
            num = int(round(float(val)))
        except (TypeError, ValueError):
            return None
        return num if num >= 0 else None

    for idx, row in enumerate(rows, start=1):
        text = str(row.get('text') or '').strip()
        if not text:
            continue
        raw_audio_type = str(row.get('audio_type') or '').strip().upper()
        phase = 'supplement' if 'SUPP' in raw_audio_type else 'main'

        raw_speaker = row.get('speaker_id')
        speaker_id: str | None
        if raw_speaker is None or isinstance(raw_speaker, bool):
            speaker_id = None
        elif isinstance(raw_speaker, int):
            speaker_id = f'Speaker{raw_speaker}'
        else:
            cleaned_spk = str(raw_speaker).strip()
            speaker_id = cleaned_spk or None

        start_ms = _to_int_ms(row.get('audio_start_ms'))
        end_ms = _to_int_ms(row.get('audio_end_ms'))

        phase_list = supplement_segments if phase == 'supplement' else main_segments
        phase_seq = len(phase_list) + 1
        seg: dict[str, Any] = {
            'segment_id': f'seg-{idx:04d}',
            'seq': idx,
            'phase': phase,
            'phase_seq': phase_seq,
            'text': text,
            'speaker_id': speaker_id,
        }
        if start_ms is not None and end_ms is not None and end_ms >= start_ms:
            seg['audio_start_ms'] = start_ms
            seg['audio_end_ms'] = end_ms
        if row.get('audio_id') is not None:
            seg['audio_id'] = row['audio_id']
        if row.get('audio_type'):
            seg['audio_type'] = str(row['audio_type'])

        phase_list.append(seg)
        all_segments.append(seg)

    return {
        'record_id': int(record_id),
        'segment_count': len(all_segments),
        'main_count': len(main_segments),
        'supplement_count': len(supplement_segments),
        'main_segments': main_segments,
        'supplement_segments': supplement_segments,
        'segments': all_segments,
    }


_REMOTE_COLLECT_SCRIPT = r'''
import base64
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit, urlunsplit

PARAMS = json.loads(base64.b64decode(os.environ['PARAMS_B64']).decode('utf-8'))
START_UTC = PARAMS['start_utc']
END_UTC = PARAMS['end_utc']
FLIGHT_NO = PARAMS.get('flight_no')
RECORD_ID = PARAMS.get('record_id')
ENV_DIR = Path(PARAMS['env_dir'])
FALLBACK_SENDER_ENV = (
    Path(PARAMS['fallback_sender_env']) if PARAMS.get('fallback_sender_env') else None
)
API_CONTAINER = PARAMS['api_container']
INGRESS_CONTAINER = PARAMS['ingress_container']
BG_CONTAINERS = PARAMS['background_containers']

_SECRET_LINE_RE = re.compile(
    r'(Bearer\s+\S+|PRIVATE-TOKEN\s*[:=]\s*\S+|glpat-\S+|sk-\S+|'
    r'(?:mysql(?:\+pymysql)?|postgres(?:ql)?(?:\+psycopg)?)://\S+)',
    re.IGNORECASE,
)
_TS_PREFIX_RE = re.compile(r'^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)\s+(.*)$')
_ACCESS_RE = re.compile(r'(?:api|sop|qa|risk)_access\b.*?\bpath=(\S+)\s+status=(\d{3})')
_AUTH_REJ_RE = re.compile(r'_auth_rejected\b.*?\bpath=(\S+)\s+status=(\d{3})\s+reason=(\S+)')
_CLIENT_RE = re.compile(r'\bclient=([^\s]+)')
_STATUS_RE = re.compile(r'\bstatus=(\d{3})')
_URL_ALLOWLIST = frozenset({
    'SOP_RESULT_URL',
    'SOP_RESULT_ALLOW_HTTP_URLS',
    'QA_CALLBACK_URL',
    'QA_BASE_URL',
    'HIAGENT_BASE_URL',
    'CONSOLE_ASR_BASE_URL',
})


def redact_line(line: str, limit: int = 240) -> str:
    cleaned = _SECRET_LINE_RE.sub('[REDACTED]', line.strip())
    return cleaned[:limit]


def strip_url_userinfo(raw: str) -> str:
    parts = []
    for item in raw.split(','):
        candidate = item.strip()
        if not candidate:
            continue
        try:
            parsed = urlsplit(candidate)
            if parsed.username or parsed.password:
                netloc = parsed.hostname or ''
                if parsed.port:
                    netloc = f'{netloc}:{parsed.port}'
                candidate = urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, ''))
        except Exception:
            pass
        parts.append(candidate)
    return ','.join(parts)


def run_docker_logs(container: str, *, timestamps: bool = True) -> tuple[list[str], str | None]:
    cmd = ['docker', 'logs', '--since', START_UTC, '--until', END_UTC]
    if timestamps:
        cmd.append('--timestamps')
    cmd.append(container)
    proc = subprocess.run(cmd, text=True, capture_output=True, encoding='utf-8', errors='replace', timeout=30)
    combined = ((proc.stdout or '') + '\n' + (proc.stderr or '')).splitlines()
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or '').strip()[:240]
        return [], err or f'docker logs exited {proc.returncode}'
    return [line for line in combined if line.strip()], None


def collect_api_logs() -> dict:
    lines, err = run_docker_logs(API_CONTAINER, timestamps=True)
    if err is not None:
        return {'container': API_CONTAINER, 'error': err}
    path_status = Counter()
    auth_count = 0
    auth_first = None
    auth_last = None
    auth_reasons = Counter()
    auth_paths = Counter()
    error_samples = []

    for raw in lines:
        ts = None
        body = raw
        m_ts = _TS_PREFIX_RE.match(raw)
        if m_ts:
            ts, body = m_ts.group(1), m_ts.group(2)

        m_auth = _AUTH_REJ_RE.search(body)
        if m_auth:
            auth_count += 1
            if auth_first is None:
                auth_first = ts
            auth_last = ts
            auth_paths[m_auth.group(1)] += 1
            auth_reasons[m_auth.group(3)] += 1

        m_acc = _ACCESS_RE.search(body)
        if m_acc:
            path, status = m_acc.group(1), int(m_acc.group(2))
            path_status[f'{path}:{status}'] += 1
            if (status < 200 or status >= 300) and status != 401 and len(error_samples) < 20:
                error_samples.append(redact_line(raw))
        elif any(tok in body for tok in ('ERROR', 'CRITICAL', 'Traceback', 'Exception', 'api_storage_error', 'api_validation_error')):
            if '_auth_rejected' not in body and len(error_samples) < 20:
                error_samples.append(redact_line(raw))

    return {
        'container': API_CONTAINER,
        'total_lines': len(lines),
        'path_status_counts': dict(path_status.most_common(50)),
        'auth_rejected': {
            'count': auth_count,
            'first_ts': auth_first,
            'last_ts': auth_last,
            'reasons': dict(auth_reasons),
            'paths': dict(auth_paths),
        },
        'non_2xx_non_401_samples': error_samples,
    }


def collect_ingress_logs() -> dict:
    lines, err = run_docker_logs(INGRESS_CONTAINER, timestamps=False)
    if err is not None:
        return {'container': INGRESS_CONTAINER, 'error': err}
    clients = Counter()
    statuses = Counter()
    for line in lines:
        m_cli = _CLIENT_RE.search(line)
        if m_cli:
            ip = m_cli.group(1)
            if ip not in ('127.0.0.1', '::1', 'localhost'):
                clients[ip] += 1
        m_st = _STATUS_RE.search(line)
        if m_st:
            statuses[m_st.group(1)] += 1
    return {
        'container': INGRESS_CONTAINER,
        'total_lines': len(lines),
        'client_ip_counts': dict(clients.most_common(30)),
        'status_counts': dict(statuses),
    }


def collect_background_logs() -> dict:
    summary = {}
    for container in BG_CONTAINERS:
        lines, err = run_docker_logs(container, timestamps=True)
        if err is not None:
            summary[container] = {'error': err}
            continue
        error_count = 0
        warning_count = 0
        backlog_mentions = 0
        samples = []
        for line in lines:
            upper = line.upper()
            is_err = any(k in upper for k in ('ERROR', 'CRITICAL', 'EXCEPTION', 'TRACEBACK', 'FAILED'))
            is_warn = 'WARNING' in upper or 'RETRY' in upper or '405' in line or '502' in line or '503' in line
            if any(k in upper for k in ('BACKLOG', 'OUTBOX', 'PENDING', 'QUEUED', 'STALE')):
                backlog_mentions += 1
            if is_err:
                error_count += 1
            elif is_warn:
                warning_count += 1
            if (is_err or is_warn) and len(samples) < 10:
                samples.append(redact_line(line))
        summary[container] = {
            'total_lines': len(lines),
            'error_count': error_count,
            'warning_count': warning_count,
            'backlog_mentions': backlog_mentions,
            'recent_error_samples': samples,
        }
    return summary


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding='utf-8', errors='replace').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, val = line.split('=', 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def collect_env_metadata() -> dict:
    filenames = (
        'api.env',
        'api.env.bak-20261207',
        'sender.env',
        'qa-worker.env',
        'qa-api.env',
        'database.env',
        'console.env',
    )
    files_meta = {}
    parsed_cache: dict[str, dict[str, str]] = {}
    for name in filenames:
        path = ENV_DIR / name
        if (
            name == 'sender.env'
            and not path.is_file()
            and FALLBACK_SENDER_ENV is not None
            and FALLBACK_SENDER_ENV.is_file()
        ):
            path = FALLBACK_SENDER_ENV
        if not path.is_file():
            files_meta[name] = {'exists': False, 'path': str(path), 'mtime_utc': None, 'key_names': []}
            parsed_cache[name] = {}
            continue
        stat = path.stat()
        mtime = datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat().replace('+00:00', 'Z')
        kv = parse_env_file(path)
        parsed_cache[name] = kv
        files_meta[name] = {
            'exists': True,
            'path': str(path),
            'mtime_utc': mtime,
            'key_names': sorted(kv.keys()),
        }

    api_tok = parsed_cache['api.env'].get('SERVICE_TOKEN')
    bak_tok = parsed_cache['api.env.bak-20261207'].get('SERVICE_TOKEN')
    sender_tok = parsed_cache['sender.env'].get('SOP_RESULT_TOKEN')

    callback_urls = {}
    for src_name in ('sender.env', 'qa-worker.env'):
        src_urls = {}
        for key, val in parsed_cache[src_name].items():
            if key in _URL_ALLOWLIST and val:
                src_urls[key] = strip_url_userinfo(val)
        callback_urls[src_name] = src_urls

    return {
        'env_dir': str(ENV_DIR),
        'files': files_meta,
        'token_consistency': {
            'api_service_token_present': bool(api_tok),
            'api_service_token_length': len(api_tok) if api_tok else None,
            'bak_20261207_service_token_present': bool(bak_tok),
            'bak_20261207_service_token_length': len(bak_tok) if bak_tok else None,
            'api_service_token_matches_bak_20261207': (
                (api_tok == bak_tok) if (api_tok is not None and bak_tok is not None) else None
            ),
            'sender_result_token_equals_api_service_token': (
                (sender_tok == api_tok) if (sender_tok and api_tok) else None
            ),
            'api_auth_disabled': parsed_cache['api.env'].get('AUTH_DISABLED'),
        },
        'callback_urls': callback_urls,
    }


_DB_QUERY_SCRIPT = r"""
import base64, json, os
from datetime import date, datetime
from decimal import Decimal
from sqlalchemy import create_engine, event, text

PARAMS = json.loads(base64.b64decode(os.environ['DB_PARAMS_B64']).decode('utf-8'))
FLIGHT_NO = PARAMS.get('flight_no')
RECORD_ID = PARAMS.get('record_id')

raw_url = (os.environ.get('DATABASE_URL') or os.environ.get('SOP_V07_DATABASE_URL') or '').strip()
if not raw_url:
    print(json.dumps({'error': 'DATABASE_URL not set in api container'}, ensure_ascii=True))
    raise SystemExit(0)

try:
    from preflight_ai.platform.db_compat import normalize_database_url, safe_set_mysql_readonly
    db_url = normalize_database_url(raw_url)
except Exception:
    db_url = raw_url
    safe_set_mysql_readonly = None

SENSITIVE_COL_TOKENS = (
    'text', 'content', 'transcript', 'sentence', 'minutes', 'summary',
    'body', 'payload', 'prompt', 'answer', 'raw', 'password', 'token', 'secret',
)

def serialize_val(v):
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    return str(v)[:120]

def table_columns(conn, table_name):
    rows = conn.execute(text(f'SHOW COLUMNS FROM `{table_name}`')).fetchall()
    return [str(r[0]) for r in rows]

def safe_columns(cols):
    out = []
    for c in cols:
        low = c.lower()
        if any(tok in low for tok in SENSITIVE_COL_TOKENS):
            continue
        out.append(c)
    return out[:20]

def query_safe(fn):
    try:
        return fn()
    except Exception as exc:
        return {'error': f'{type(exc).__name__}: {str(exc)[:180]}'}

engine = create_engine(db_url, pool_pre_ping=True)
if safe_set_mysql_readonly is not None:
    event.listen(engine, 'connect', safe_set_mysql_readonly)
report = {}
try:
    with engine.connect() as conn:
        if safe_set_mysql_readonly is None:
            try:
                conn.execute(text('SET SESSION TRANSACTION READ ONLY'))
            except Exception:
                pass

        def has_table(table_name):
            try:
                rows = conn.execute(text('SHOW TABLES LIKE :t'), {'t': table_name}).fetchall()
                return bool(rows)
            except Exception:
                return False

        def q_meetings():
            if has_table('icc_ai_sop_meeting'):
                tbl, code_col = 'icc_ai_sop_meeting', 'meeting_code'
            else:
                tbl, code_col = 'sop_v07_meetings', 'id'
            rows = conn.execute(
                text(f'SELECT {code_col} AS meeting_code, snapshot_id, state FROM {tbl} ORDER BY {code_col} DESC LIMIT 10')
            ).mappings().all()
            items = []
            for r in rows:
                st = r.get('state')
                if isinstance(st, str):
                    try:
                        st = json.loads(st)
                    except Exception:
                        st = {}
                st = st if isinstance(st, dict) else {}
                items.append({
                    'meeting_code': r.get('meeting_code'),
                    'id': r.get('meeting_code'),
                    'snapshot_id': r.get('snapshot_id'),
                    'phase': st.get('phase'),
                    'status': st.get('status'),
                    'closed': st.get('closed'),
                    'updated_at': st.get('updated_at'),
                })
            return {'table': tbl, 'recent': items}

        def q_tasks():
            if has_table('icc_ai_sop_task'):
                tbl, code_col = 'icc_ai_sop_task', 'task_code'
            else:
                tbl, code_col = 'sop_v07_tasks', 'id'
            counts = {
                str(r[0]): int(r[1])
                for r in conn.execute(text(f'SELECT status, COUNT(*) FROM {tbl} GROUP BY status')).fetchall()
            }
            recent = [
                {k: serialize_val(v) for k, v in dict(r).items()}
                for r in conn.execute(
                    text(
                        f'SELECT {code_col} AS task_code, meeting_id, kind, phase, status, error_code, created_at, ended_at '
                        f'FROM {tbl} ORDER BY created_at DESC LIMIT 10'
                    )
                ).mappings().all()
            ]
            return {'table': tbl, 'status_counts': counts, 'recent': recent}

        def q_outbox():
            if has_table('icc_ai_sop_outbox'):
                tbl, code_col = 'icc_ai_sop_outbox', 'event_code'
            else:
                tbl, code_col = 'sop_v08_outbox', 'id'
            counts = {
                str(r[0]): int(r[1])
                for r in conn.execute(text(f'SELECT status, COUNT(*) FROM {tbl} GROUP BY status')).fetchall()
            }
            recent = [
                {k: serialize_val(v) for k, v in dict(r).items()}
                for r in conn.execute(
                    text(
                        f'SELECT {code_col} AS event_code, meeting_id, status, attempt_count, last_error, ready_at '
                        f'FROM {tbl} ORDER BY ready_at DESC LIMIT 10'
                    )
                ).mappings().all()
            ]
            return {'table': tbl, 'status_counts': counts, 'recent': recent}

        def q_icc_record():
            cols = safe_columns(table_columns(conn, 'icc_collab_record'))
            if not cols:
                return {'rows': []}
            select_sql = ', '.join(f'`{c}`' for c in cols)
            order_col = 'id' if 'id' in cols else cols[0]
            where_parts = []
            bind = {}
            if RECORD_ID is not None and 'id' in cols:
                where_parts.append('`id` = :rid')
                bind['rid'] = RECORD_ID
            flight_col = next((c for c in cols if c.lower() in ('flight_no', 'flight_number', 'flt_no')), None)
            if FLIGHT_NO and flight_col:
                where_parts.append(f'`{flight_col}` = :fno')
                bind['fno'] = FLIGHT_NO
            where_sql = f" WHERE {' OR '.join(where_parts)}" if where_parts else ''
            rows = conn.execute(
                text(f'SELECT {select_sql} FROM `icc_collab_record`{where_sql} ORDER BY `{order_col}` DESC LIMIT 10'),
                bind,
            ).mappings().all()
            return {'rows': [{k: serialize_val(v) for k, v in dict(r).items()} for r in rows]}

        def q_icc_transcript():
            cols = table_columns(conn, 'icc_collab_transcript')
            rid_col = next((c for c in cols if c.lower() in ('record_id', 'collab_record_id')), None)
            ts_col = next((c for c in cols if c.lower() in ('create_time', 'created_at', 'update_time', 'start_time')), None)
            if not rid_col:
                total = conn.execute(text('SELECT COUNT(*) FROM `icc_collab_transcript`')).scalar()
                return {'total_rows': int(total or 0)}
            ts_select = f', MIN(`{ts_col}`) AS min_ts, MAX(`{ts_col}`) AS max_ts' if ts_col else ''
            if RECORD_ID is not None:
                rows = conn.execute(
                    text(
                        f'SELECT `{rid_col}` AS record_id, COUNT(*) AS segment_count{ts_select} '
                        f'FROM `icc_collab_transcript` WHERE `{rid_col}` = :rid GROUP BY `{rid_col}`'
                    ),
                    {'rid': RECORD_ID},
                ).mappings().all()
            else:
                rows = conn.execute(
                    text(
                        f'SELECT `{rid_col}` AS record_id, COUNT(*) AS segment_count{ts_select} '
                        f'FROM `icc_collab_transcript` GROUP BY `{rid_col}` ORDER BY `{rid_col}` DESC LIMIT 10'
                    )
                ).mappings().all()
            return {'groups': [{k: serialize_val(v) for k, v in dict(r).items()} for r in rows]}

        def q_icc_table_by_record(table_name, limit=20):
            cols = safe_columns(table_columns(conn, table_name))
            if not cols:
                return {'rows': []}
            select_sql = ', '.join(f'`{c}`' for c in cols)
            rid_col = next((c for c in cols if c.lower() in ('record_id', 'collab_record_id')), None)
            order_col = 'id' if 'id' in cols else cols[0]
            if RECORD_ID is not None and rid_col:
                rows = conn.execute(
                    text(f'SELECT {select_sql} FROM `{table_name}` WHERE `{rid_col}` = :rid ORDER BY `{order_col}` DESC LIMIT {limit}'),
                    {'rid': RECORD_ID},
                ).mappings().all()
            else:
                rows = conn.execute(
                    text(f'SELECT {select_sql} FROM `{table_name}` ORDER BY `{order_col}` DESC LIMIT 10')
                ).mappings().all()
            return {'rows': [{k: serialize_val(v) for k, v in dict(r).items()} for r in rows]}

        report['icc_ai_sop_meeting'] = query_safe(q_meetings)
        report['icc_ai_sop_task'] = query_safe(q_tasks)
        report['icc_ai_sop_outbox'] = query_safe(q_outbox)
        report['icc_collab_record'] = query_safe(q_icc_record)
        report['icc_collab_transcript'] = query_safe(q_icc_transcript)
        report['icc_collab_event'] = query_safe(lambda: q_icc_table_by_record('icc_collab_event', 50))
        report['icc_collab_sop_snapshot'] = query_safe(lambda: q_icc_table_by_record('icc_collab_sop_snapshot', 20))
        report['icc_collab_audio'] = query_safe(lambda: q_icc_table_by_record('icc_collab_audio', 20))
finally:
    engine.dispose()

print(json.dumps(report, ensure_ascii=True))
"""


def collect_oceanbase() -> dict:
    db_params_b64 = base64.b64encode(
        json.dumps({'flight_no': FLIGHT_NO, 'record_id': RECORD_ID}, ensure_ascii=True).encode('utf-8')
    ).decode('ascii')
    proc = subprocess.run(
        ['docker', 'exec', '-i', '-e', f'DB_PARAMS_B64={db_params_b64}', API_CONTAINER, 'python', '-'],
        input=_DB_QUERY_SCRIPT,
        text=True,
        capture_output=True,
        encoding='utf-8',
        errors='replace',
        timeout=45,
    )
    if proc.returncode != 0:
        return {'error': redact_line((proc.stderr or proc.stdout or f'exit {proc.returncode}').strip(), 300)}
    try:
        return json.loads((proc.stdout or '').strip())
    except Exception as exc:
        return {'error': f'Failed to parse OceanBase JSON: {type(exc).__name__}'}


result = {
    'window': {'start_utc': START_UTC, 'end_utc': END_UTC},
    'filters': {'flight_no': FLIGHT_NO, 'record_id': RECORD_ID},
    'api_logs': collect_api_logs(),
    'ingress_logs': collect_ingress_logs(),
    'background_services': collect_background_logs(),
    'env_metadata': collect_env_metadata(),
    'oceanbase': collect_oceanbase(),
}
print(json.dumps(result, ensure_ascii=True))
'''


_REMOTE_EXPORT_TRANSCRIPT_SCRIPT = r'''
import base64
import json
import os
import subprocess

PARAMS = json.loads(base64.b64decode(os.environ['PARAMS_B64']).decode('utf-8'))
RECORD_ID = int(PARAMS['record_id'])
API_CONTAINER = PARAMS['api_container']

_DB_EXPORT_SCRIPT = r"""
import base64, json, os
from sqlalchemy import create_engine, event, text

PARAMS = json.loads(base64.b64decode(os.environ['DB_PARAMS_B64']).decode('utf-8'))
RECORD_ID = int(PARAMS['record_id'])

raw_url = (os.environ.get('DATABASE_URL') or os.environ.get('SOP_V07_DATABASE_URL') or '').strip()
if not raw_url:
    raise RuntimeError('DATABASE_URL not set in api container')

try:
    from preflight_ai.platform.db_compat import normalize_database_url, safe_set_mysql_readonly
    db_url = normalize_database_url(raw_url)
except Exception:
    db_url = raw_url
    safe_set_mysql_readonly = None

def pick_col(cols, candidates):
    lookup = {c.lower(): c for c in cols}
    for cand in candidates:
        if cand in lookup:
            return lookup[cand]
    return None

engine = create_engine(db_url, pool_pre_ping=True)
if safe_set_mysql_readonly is not None:
    event.listen(engine, 'connect', safe_set_mysql_readonly)
try:
    with engine.connect() as conn:
        if safe_set_mysql_readonly is None:
            try:
                conn.execute(text('SET SESSION TRANSACTION READ ONLY'))
            except Exception:
                pass

        t_cols = [str(r[0]) for r in conn.execute(text('SHOW COLUMNS FROM `icc_collab_transcript`')).fetchall()]
        a_cols = []
        try:
            a_cols = [str(r[0]) for r in conn.execute(text('SHOW COLUMNS FROM `icc_collab_audio`')).fetchall()]
        except Exception:
            a_cols = []

        rid_col = pick_col(t_cols, ('record_id', 'collab_record_id'))
        text_col = pick_col(t_cols, ('content', 'text', 'transcript_text', 'sentence', 'final_sentence'))
        if not rid_col or not text_col:
            raise RuntimeError(f'Required columns not found in icc_collab_transcript: {t_cols}')

        spk_col = pick_col(t_cols, ('speaker_name', 'speaker_id', 'speaker', 'role_name'))
        start_col = pick_col(t_cols, ('audio_start_ms', 'start_ms', 'start_offset_ms', 'begin_time'))
        end_col = pick_col(t_cols, ('audio_end_ms', 'end_ms', 'end_offset_ms', 'end_time'))
        t_audio_col = pick_col(t_cols, ('audio_id', 'collab_audio_id'))
        t_audio_type_col = pick_col(t_cols, ('audio_type', 'phase', 'stage'))
        seq_col = pick_col(t_cols, ('seq', 'segment_seq', 'sort_order', 'id'))

        a_id_col = pick_col(a_cols, ('id', 'audio_id')) if a_cols else None
        a_type_col = pick_col(a_cols, ('audio_type', 'type', 'phase')) if a_cols else None

        select_parts = [f't.`{text_col}` AS text']
        select_parts.append(f't.`{spk_col}` AS speaker_id' if spk_col else 'NULL AS speaker_id')
        select_parts.append(f't.`{start_col}` AS audio_start_ms' if start_col else 'NULL AS audio_start_ms')
        select_parts.append(f't.`{end_col}` AS audio_end_ms' if end_col else 'NULL AS audio_end_ms')
        select_parts.append(f't.`{t_audio_col}` AS audio_id' if t_audio_col else 'NULL AS audio_id')

        join_sql = ''
        if t_audio_col and a_id_col and a_type_col:
            join_sql = f' LEFT JOIN `icc_collab_audio` a ON t.`{t_audio_col}` = a.`{a_id_col}`'
            if t_audio_type_col:
                select_parts.append(f'COALESCE(a.`{a_type_col}`, t.`{t_audio_type_col}`) AS audio_type')
            else:
                select_parts.append(f'a.`{a_type_col}` AS audio_type')
        elif t_audio_type_col:
            select_parts.append(f't.`{t_audio_type_col}` AS audio_type')
        else:
            select_parts.append("'NORMAL' AS audio_type")

        order_parts = []
        if t_audio_col:
            order_parts.append(f't.`{t_audio_col}` ASC')
        if start_col:
            order_parts.append(f't.`{start_col}` ASC')
        if seq_col:
            order_parts.append(f't.`{seq_col}` ASC')
        order_sql = f" ORDER BY {', '.join(order_parts)}" if order_parts else ''

        sql = (
            f"SELECT {', '.join(select_parts)} "
            f"FROM `icc_collab_transcript` t{join_sql} "
            f"WHERE t.`{rid_col}` = :rid{order_sql}"
        )
        rows = [dict(r) for r in conn.execute(text(sql), {'rid': RECORD_ID}).mappings().all()]
finally:
    engine.dispose()

print(json.dumps({'record_id': RECORD_ID, 'rows': rows}, ensure_ascii=True))
"""

db_params_b64 = base64.b64encode(
    json.dumps({'record_id': RECORD_ID}, ensure_ascii=True).encode('utf-8')
).decode('ascii')
proc = subprocess.run(
    ['docker', 'exec', '-i', '-e', f'DB_PARAMS_B64={db_params_b64}', API_CONTAINER, 'python', '-'],
    input=_DB_EXPORT_SCRIPT,
    text=True,
    capture_output=True,
    encoding='utf-8',
    errors='replace',
    timeout=60,
)
if proc.returncode != 0:
    raise SystemExit((proc.stderr or proc.stdout or f'exit {proc.returncode}').strip()[:300])
print((proc.stdout or '').strip())
'''


def collect_diagnostics(
    start_utc: str,
    end_utc: str,
    *,
    host: str = DEFAULT_DIAG_HOST,
    flight_no: str | None = None,
    record_id: int | None = None,
    timeout: float = 90.0,
) -> dict[str, Any]:
    """Collect read-only log, safe env metadata, and OceanBase diagnostics from 192.168.16.69."""
    validated_host = _validate_host(host)
    validated_start = _validate_utc_iso(start_utc, 'start_utc')
    validated_end = _validate_utc_iso(end_utc, 'end_utc')
    validated_flight = _validate_flight_no(flight_no)
    validated_record_id = _validate_record_id(record_id)

    params = {
        'start_utc': validated_start,
        'end_utc': validated_end,
        'flight_no': validated_flight,
        'record_id': validated_record_id,
        'env_dir': DEFAULT_ENV_DIR,
        'fallback_sender_env': FALLBACK_SENDER_ENV,
        'api_container': API_CONTAINER,
        'ingress_container': INGRESS_CONTAINER,
        'background_containers': list(BACKGROUND_CONTAINERS),
    }
    return _run_remote_python(validated_host, _REMOTE_COLLECT_SCRIPT, params, timeout=timeout)


def export_business_transcript(
    record_id: int,
    out_dir: str | Path,
    *,
    host: str = DEFAULT_DIAG_HOST,
    timeout: float = 90.0,
) -> dict[str, Any]:
    """Export OceanBase `icc_collab_transcript` rows to local JSON and return metadata only."""
    validated_record_id = _validate_record_id(record_id)
    assert validated_record_id is not None
    validated_host = _validate_host(host)

    raw_payload = _run_remote_python(
        validated_host,
        _REMOTE_EXPORT_TRANSCRIPT_SCRIPT,
        {'record_id': validated_record_id, 'api_container': API_CONTAINER},
        timeout=timeout,
    )
    rows = raw_payload.get('rows')
    if not isinstance(rows, list):
        raise ServerDiagError('Remote transcript export did not return a rows list')

    normalized = normalize_business_transcript_rows(validated_record_id, rows)
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = target_dir / f'record-{validated_record_id}-transcript.json'
    payload_text = json.dumps(normalized, ensure_ascii=False, indent=2)
    if _is_posix():
        fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            fh.write(payload_text)
        try:
            os.chmod(out_path, 0o600)
        except OSError:
            pass
    else:
        out_path.write_text(payload_text, encoding='utf-8')

    return {
        'path': str(out_path),
        'record_id': validated_record_id,
        'segment_count': normalized['segment_count'],
        'main_count': normalized['main_count'],
        'supplement_count': normalized['supplement_count'],
    }
