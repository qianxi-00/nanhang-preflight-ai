"""Local business receiver for V0.8 acceptance. Keep the inbox on a private volume."""
import hashlib
import json
import os
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path
from time import time

from fastapi import FastAPI, Request, Response


KINDS = {'main.final': 'main_final_review', 'supplement.live': 'supplement_review',
         'supplement.final': 'supplement_review', 'minutes.final': 'minutes_generate'}


def create_app(path=None, token=None):
    """Validate Compose callbacks against the published schema and meeting sequence."""
    return create_isolated_app(path, token)


def create_isolated_app(path=None, token=None):
    """Use the repository's published event schema in the SQLite mock."""
    from jsonschema import Draft202012Validator, FormatChecker

    path_to_spec = Path(__file__).resolve().parents[2] / 'docs/modules/sop_review/openapi.json'
    spec = json.loads(path_to_spec.read_text(encoding='utf-8'))
    event_schema = spec['paths']['/api/v1/sop-provider/task-results']['post']['requestBody'][
        'content']['application/json']['schema']
    validator = Draft202012Validator(
        {**event_schema, 'components': spec['components']},
        format_checker=FormatChecker(formats=('date', 'date-time')),
    )
    return _create_app(path, token, validator=validator)


def _create_app(path, token, *, validator):
    path = Path(path or os.environ['SOP_TEST_INBOX'])
    token = token or os.environ['SOP_RESULT_TOKEN']
    if not token:
        raise ValueError('Receiver credential is required')
    with closing(sqlite3.connect(path)) as db:
        db.executescript('''PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, meeting TEXT NOT NULL, seq INTEGER NOT NULL,
            digest TEXT NOT NULL, body TEXT NOT NULL, received REAL NOT NULL, UNIQUE(meeting, seq));
        CREATE TABLE IF NOT EXISTS projection(meeting TEXT PRIMARY KEY, priority INTEGER NOT NULL,
            cursor INTEGER NOT NULL, seq INTEGER NOT NULL, event TEXT NOT NULL);''')
    api = FastAPI(openapi_url=None)

    @api.get('/healthz')
    def health():
        return {'status': 'ok'}

    @api.post('/api/v1/sop-provider/task-results')
    async def receive(request: Request):
        if not secrets.compare_digest(request.headers.get('Authorization', '').encode(), ('Bearer ' + token).encode()):
            return Response(status_code=401)
        try:
            data = bytearray()
            async for part in request.stream():
                if len(data) + len(part) > 16 * 1024 * 1024:
                    return Response(status_code=413)
                data.extend(part)
            obj = json.loads(data)
            if validator is not None and not validator.is_valid(obj):
                return Response(status_code=400)
            tid, seq, typ, task = obj['event_id'], obj['event_seq'], obj['event_type'], obj['task']
            meeting = task['meeting_id']
            if validator is None and (
                obj['schema_version'] != '1' or type(seq) is not int or seq < 1 or not isinstance(tid, str)
                or not tid or not isinstance(meeting, str) or not meeting or not task['task_id']
                or task['kind'] != KINDS[typ] or task['status'] not in ('succeeded', 'failed')
            ):
                return Response(status_code=400)
            if task['status'] == 'failed':
                if validator is None and (not task.get('error_code') or 'result' in task):
                    return Response(status_code=400)
                cursor = None
            else:
                result = task['result']['final_sop_coverage'] if typ == 'minutes.final' else task['result']
                cursor = result['through_seq']
                if validator is None and result['phase_final'] != (typ != 'supplement.live'):
                    return Response(status_code=400)
            if validator is not None:
                # JSON Schema also permits integer-valued JSON numbers such as 1.0.
                seq = int(seq)
                cursor = int(cursor) if cursor is not None else None
                if max(seq, cursor or 0) >= 2**63:
                    return Response(status_code=400)
            body = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
            digest = hashlib.sha256(body.encode()).hexdigest()
        except (KeyError, TypeError, ValueError, RecursionError):
            return Response(status_code=400)
        with closing(sqlite3.connect(path, timeout=15)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            existing = db.execute('SELECT digest FROM events WHERE id=?', (tid,)).fetchone()
            if existing:
                return Response(status_code=204 if existing[0] == digest else 409)
            if validator is not None:
                last_seq, = db.execute('SELECT COALESCE(MAX(seq), 0) FROM events WHERE meeting=?', (meeting,)).fetchone()
                if seq != last_seq + 1:
                    return Response(status_code=409)
            try:
                db.execute('INSERT INTO events VALUES(?,?,?,?,?,?)', (tid, meeting, seq, digest, body, time()))
            except sqlite3.IntegrityError:
                return Response(status_code=409)
            if cursor is not None:
                priority = {'main.final': 1, 'supplement.live': 2, 'supplement.final': 3, 'minutes.final': 4}[typ]
                db.execute('''INSERT INTO projection VALUES(?,?,?,?,?) ON CONFLICT(meeting) DO UPDATE SET
                    priority=excluded.priority,cursor=excluded.cursor,seq=excluded.seq,event=excluded.event
                    WHERE (excluded.priority,excluded.cursor,excluded.seq) > (priority,cursor,seq)''',
                           (meeting, priority, cursor, seq, tid))
        return Response(status_code=204)

    return api
