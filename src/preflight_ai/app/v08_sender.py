"""Deliver immutable task events in meeting order to the configured receiver."""
import argparse
import logging
import random
import ssl
from time import sleep
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import psycopg
from sqlalchemy import exists, select, update

from preflight_ai.platform.config import Settings
from preflight_ai.platform.sop_v07_store import Store, outbox


log = logging.getLogger('sop.v08.sender')
DEV_HTTP_RECEIVER = 'http://192.168.16.102:8088/api/v1/sop-provider/task-results'


class Sender:
    def __init__(self, store, client, url, token):
        parsed = urlsplit(url)
        allowed_transport = parsed.scheme == 'https' or url == DEV_HTTP_RECEIVER
        if not allowed_transport or not parsed.hostname or parsed.username or parsed.password or parsed.fragment or not token:
            raise ValueError('A fixed approved receiver and a dedicated credential are required')
        self.store, self.client, self.url, self.token = store, client, url, token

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
        try:
            # The receiver only returns status. Avoid buffering an arbitrary response body.
            with self.client.stream('POST', self.url, headers={'Authorization': 'Bearer ' + self.token},
                                    json=event, follow_redirects=False, timeout=10) as reply:
                code = reply.status_code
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
            log.warning('delivery_%s event=%s code=%s', status, event['event_id'], code)
        return True

    def replay(self, event_id):
        with self.store.transaction() as conn:
            return conn.execute(update(outbox).where(outbox.c.id == event_id, outbox.c.status == 'quarantined').values(
                status='pending', ready_at=self.store.now(conn), lease=None)).rowcount == 1

    def run(self):
        if self.store.postgres:
            with psycopg.connect(self.store.postgres_dsn, autocommit=True) as db:
                db.execute('LISTEN sop_v08_result')
                while True:
                    if not self.once():
                        for _ in db.notifies(timeout=1, stop_after=1):
                            break
        else:
            while True:
                if not self.once():
                    sleep(0.25)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--replay', metavar='EVENT_ID')
    args = parser.parse_args()
    settings = Settings()
    token = settings.sop_result_token.get_secret_value()
    if token and token == settings.service_token.get_secret_value():
        parser.error('Use independent inbound and receiver credentials')
    context = ssl.create_default_context(cafile=settings.sop_result_ca_file or None)
    with httpx.Client(verify=context, trust_env=False) as client:
        sender = Sender(Store(settings.database_url), client, settings.sop_result_url, token)
        if args.replay:
            if not sender.replay(args.replay):
                parser.exit(1, 'No quarantined event matches this ID\n')
        else:
            sender.run()


if __name__ == '__main__':
    main()
