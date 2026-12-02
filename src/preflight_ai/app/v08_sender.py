"""Deliver immutable task events in meeting order to the configured receiver."""
import argparse
import json
import logging
import random
import ssl
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import psycopg
from sqlalchemy import exists, func, select, update
from sqlalchemy.exc import SQLAlchemyError

from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_store import Store, outbox, tasks


log = logging.getLogger('sop.v08.sender')
DEV_HTTP_RECEIVER = 'http://192.168.16.102:8088/api/v1/sop-provider/task-results'


def backlog(store):
    with store.engine.connect() as conn:
        counts = dict(conn.execute(select(outbox.c.status, func.count()).group_by(outbox.c.status)).all())
        oldest = conn.scalar(select(func.min(tasks.c.ended_at)).join(outbox, outbox.c.task_id == tasks.c.id)
                             .where(outbox.c.status != 'confirmed'))
        age = max(0, store.now(conn) - oldest) if oldest is not None else 0
    return {**dict.fromkeys(('pending', 'sending', 'quarantined', 'confirmed'), 0), **counts,
            'oldest_unconfirmed_seconds': round(age, 3)}


def response_excerpt(reply):
    body = bytearray()
    if reply.is_stream_consumed:
        return reply.content[:300].decode('utf-8', errors='replace')
    try:
        for part in reply.iter_raw(chunk_size=300):
            body.extend(part[:300 - len(body)])
            if len(body) == 300:
                break
    except httpx.TransportError:
        pass
    return body.decode('utf-8', errors='replace')


class Sender:
    def __init__(self, store, client, url, token):
        parsed = urlsplit(url)
        allowed_transport = parsed.scheme == 'https' or url == DEV_HTTP_RECEIVER
        if not allowed_transport or not parsed.hostname or parsed.username or parsed.password or parsed.fragment or not token:
            raise ValueError('A fixed approved receiver and a dedicated credential are required')
        self.store, self.client, self.url, self.token = store, client, url, token
        self.next_backlog_report = 0

    def claim(self):
        earlier = outbox.alias('earlier')
        with self.store.transaction() as conn:
            now = self.store.now(conn)
            row = conn.execute(select(outbox).where(
                outbox.c.status.in_(('pending', 'sending')), outbox.c.ready_at <= now,
                ~exists(select(earlier.c.id).where(earlier.c.meeting_id == outbox.c.meeting_id,
                                                   earlier.c.event_seq < outbox.c.event_seq,
                                                   earlier.c.status != 'confirmed')),
            ).order_by(outbox.c.ready_at, outbox.c.id).limit(1).with_for_update(skip_locked=True)).mappings().first()
            if row is None:
                return None
            lease = uuid4().hex
            attempt = row['attempt_count'] + 1
            conn.execute(update(outbox).where(outbox.c.id == row['id']).values(
                status='sending', ready_at=now + 60, lease=lease, attempt_count=attempt))
            return row['body'], lease, attempt

    def once(self):
        work = self.claim()
        if work is None:
            return False
        event, lease, attempt = work
        excerpt = ''
        try:
            with self.client.stream('POST', self.url, headers={'Authorization': 'Bearer ' + self.token},
                                    json=event, follow_redirects=False, timeout=10) as reply:
                code = reply.status_code
                if code != 204:
                    excerpt = response_excerpt(reply)
        except httpx.TransportError:
            code = 0
        if code == 204:
            status = 'confirmed'
        elif code in (0, 408, 425, 429) or 500 <= code < 600:
            status = 'pending'
        else:
            status = 'quarantined'
        delay = random.uniform(0.5, 1) * min(300, 2 ** min(attempt, 9)) if status == 'pending' else 0
        with self.store.transaction() as conn:
            conn.execute(update(outbox).where(outbox.c.id == event['event_id'], outbox.c.lease == lease).values(
                status=status, ready_at=self.store.now(conn) + delay, lease=None,
                last_error=None if code == 204 else f'HTTP_{code}' if code else 'NETWORK_ERROR'))
        if status != 'confirmed':
            level = logging.ERROR if status == 'quarantined' else logging.WARNING
            log.log(level, 'delivery_%s event=%s meeting_id=%r code=%s response=%r',
                    status, event['event_id'], event['task']['meeting_id'], code, excerpt)
        return True

    def replay(self, event_id):
        with self.store.transaction() as conn:
            return conn.execute(update(outbox).where(outbox.c.id == event_id, outbox.c.status == 'quarantined').values(
                status='pending', ready_at=self.store.now(conn), lease=None)).rowcount == 1

    def replay_meeting(self, meeting_id):
        with self.store.transaction() as conn:
            return conn.execute(update(outbox).where(
                outbox.c.meeting_id == meeting_id, outbox.c.status == 'quarantined',
            ).values(status='pending', ready_at=self.store.now(conn), lease=None)).rowcount

    def status(self):
        return backlog(self.store)

    def report_backlog(self):
        if monotonic() < self.next_backlog_report:
            return
        report = self.status()
        self.next_backlog_report = monotonic() + 300
        if report['quarantined'] or report['oldest_unconfirmed_seconds'] > 900:
            log.error('delivery_backlog pending=%s sending=%s quarantined=%s oldest_seconds=%s',
                      report['pending'], report['sending'], report['quarantined'], report['oldest_unconfirmed_seconds'])

    def run(self):
        failures = 0
        while True:
            try:
                if self.store.postgres:
                    with psycopg.connect(self.store.postgres_dsn, autocommit=True, connect_timeout=5) as db:
                        db.execute('LISTEN sop_v08_result')
                        while True:
                            self.report_backlog()
                            if not self.once():
                                for _ in db.notifies(timeout=1, stop_after=1):
                                    break
                            failures = 0
                else:
                    self.report_backlog()
                    if not self.once():
                        sleep(0.25)
                    failures = 0
            except (SQLAlchemyError, psycopg.Error) as exc:
                failures = min(failures + 1, 6)
                delay = min(30, 2 ** (failures - 1))
                log.error('sender_storage_error error=%s delay=%s', type(exc).__name__, delay)
                sleep(delay)


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument('--replay', metavar='EVENT_ID')
    commands.add_argument('--replay-meeting', metavar='MEETING_ID')
    commands.add_argument('--status', action='store_true')
    args = parser.parse_args()
    settings = Settings()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    if args.status:
        print(json.dumps(backlog(Store(settings.database_url)), ensure_ascii=False))
        return
    token = settings.sop_result_token.get_secret_value()
    if token and token == settings.service_token.get_secret_value():
        parser.error('Use independent inbound and receiver credentials')
    context = ssl.create_default_context(cafile=settings.sop_result_ca_file or None)
    with httpx.Client(verify=context, trust_env=False) as client:
        sender = Sender(Store(settings.database_url), client, settings.sop_result_url, token)
        if args.replay:
            if not sender.replay(args.replay):
                parser.exit(1, 'No quarantined event matches this ID\n')
        elif args.replay_meeting:
            count = sender.replay_meeting(args.replay_meeting)
            print(json.dumps({'replayed': count}))
        else:
            sender.run()


if __name__ == '__main__':
    main()
