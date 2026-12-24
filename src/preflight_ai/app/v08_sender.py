"""Deliver immutable task events in meeting order to the configured receiver."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
import random
import signal
import ssl
from threading import Event
from time import monotonic, sleep
import traceback
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from sqlalchemy import exists, func, select, update

from preflight_ai.platform.config import Settings
from preflight_ai.platform.db_compat import db_error_types, supports_skip_locked
from preflight_ai.platform.logging_setup import configure_logging, sanitize_log_value
from preflight_ai.platform.sop_v07_store import Store, outbox, tasks
from preflight_ai.platform.wakeup import AdaptivePoll, TOPIC_SOP_OUTBOX, WakeupBus


_DB_ERRORS = db_error_types()


log = logging.getLogger('sop.v08.sender')
DEFAULT_SUCCESS_CODES = frozenset(range(200, 300))
DEFAULT_PG_LISTEN_FALLBACK_SECONDS = 30.0
NON_PG_IDLE_POLL_SECONDS = 1.5
UDP_IDLE_POLL_SECONDS = 5.0
DEFAULT_SENDER_CONCURRENCY = 16
_REAL_SLEEP = sleep


def _parse_allow_http_urls(raw: str | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    return frozenset(item.strip() for item in raw.split(',') if item.strip())


def _parse_success_codes(raw: str | None) -> frozenset[int]:
    if not raw:
        return DEFAULT_SUCCESS_CODES
    codes = set()
    for part in raw.split(','):
        part = part.strip()
        if part.isdigit():
            codes.add(int(part))
    return frozenset(codes) or DEFAULT_SUCCESS_CODES


def _safe_stack(exc: BaseException) -> str:
    frames = traceback.extract_tb(exc.__traceback__)
    return type(exc).__name__ + ''.join(f'\n  {frame.filename}:{frame.lineno} in {frame.name}' for frame in frames)


def _sanitize_boot_url(raw_url: str) -> str:
    cleaned = (raw_url or '').strip()
    if not cleaned:
        return '-'
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
    except ValueError:
        return '<invalid>'
    if not parsed.scheme or not parsed.hostname:
        return '<invalid>'
    host = f'[{parsed.hostname}]' if ':' in parsed.hostname else parsed.hostname
    netloc = f'{host}:{port}' if port is not None else host
    return sanitize_log_value(f'{parsed.scheme}://{netloc}{parsed.path}')


def backlog(store):
    with store.engine.connect() as conn:
        counts = dict(conn.execute(select(outbox.c.status, func.count()).group_by(outbox.c.status)).all())
        oldest = conn.scalar(select(func.min(tasks.c.ended_at)).join(outbox, outbox.c.task_id == tasks.c.task_code)
                             .where(outbox.c.status != 'confirmed'))
        age = max(0, store.now(conn) - float(oldest)) if oldest is not None else 0
    return {**dict.fromkeys(('pending', 'sending', 'quarantined', 'confirmed'), 0), **counts,
            'oldest_unconfirmed_seconds': round(age, 3)}


class Sender:
    def __init__(self, store, client, url, token, *, allow_http_urls=None, success_codes=None,
                 max_concurrency: int = DEFAULT_SENDER_CONCURRENCY, stop_event: Event | None = None,
                 wakeup_bus: WakeupBus | None = None):
        parsed = urlsplit(url)
        allowed_http = (
            frozenset(allow_http_urls) if allow_http_urls is not None
            else _parse_allow_http_urls(os.environ.get('SOP_RESULT_ALLOW_HTTP_URLS'))
        )
        allowed_transport = parsed.scheme == 'https' or (parsed.scheme == 'http' and url in allowed_http)
        if not allowed_transport or not parsed.hostname or parsed.username or parsed.password or parsed.fragment or not token:
            raise ValueError('A fixed approved receiver and a dedicated credential are required')
        self.store, self.client, self.url, self.token = store, client, url, token
        self.success_codes = (
            frozenset(success_codes) if success_codes is not None
            else _parse_success_codes(os.environ.get('SOP_RESULT_SUCCESS_CODES'))
        )
        self.max_concurrency = max(1, int(max_concurrency))
        self.stop_event = stop_event or Event()
        self.next_backlog_report = 0
        self._wakeup_bus = wakeup_bus or WakeupBus()
        self._owns_wakeup_bus = wakeup_bus is None
        self._poll = AdaptivePoll(
            initial=0.25,
            max_interval=NON_PG_IDLE_POLL_SECONDS,
            factor=1.5,
            active_interval=0.05,
            stop_event=self.stop_event,
        )

    def request_stop(self) -> None:
        self.stop_event.set()
        self._poll.wake()

    def close(self) -> None:
        self.request_stop()
        if self._owns_wakeup_bus:
            self._wakeup_bus.close()

    def claim(self):
        earlier = outbox.alias('earlier')
        inline_mysql_now = self.store.mysql and self.store.clock is None
        with self.store.transaction() as conn:
            if inline_mysql_now:
                now_expr = func.unix_timestamp(func.now(6))
                stmt = select(outbox, now_expr.label('_db_now')).where(
                    outbox.c.status.in_(('pending', 'sending')), outbox.c.ready_at <= now_expr,
                    ~exists(select(earlier.c.event_code).where(earlier.c.meeting_id == outbox.c.meeting_id,
                                                               earlier.c.event_seq < outbox.c.event_seq,
                                                               earlier.c.status.in_(('pending', 'sending')))),
                ).order_by(outbox.c.ready_at, outbox.c.event_code).limit(1)
                if self.store.server_db:
                    stmt = stmt.with_for_update(skip_locked=supports_skip_locked(conn))
                row = conn.execute(stmt).mappings().first()
                if row is None:
                    return None
                now = float(row['_db_now'])
            else:
                now = self.store.now(conn)
                stmt = select(outbox).where(
                    outbox.c.status.in_(('pending', 'sending')), outbox.c.ready_at <= now,
                    ~exists(select(earlier.c.event_code).where(earlier.c.meeting_id == outbox.c.meeting_id,
                                                               earlier.c.event_seq < outbox.c.event_seq,
                                                               earlier.c.status.in_(('pending', 'sending')))),
                ).order_by(outbox.c.ready_at, outbox.c.event_code).limit(1)
                if self.store.server_db:
                    stmt = stmt.with_for_update(skip_locked=supports_skip_locked(conn))
                row = conn.execute(stmt).mappings().first()
                if row is None:
                    return None
            skipped_quarantined = conn.scalar(select(earlier.c.event_code).where(
                earlier.c.meeting_id == row['meeting_id'],
                earlier.c.event_seq < row['event_seq'],
                earlier.c.status == 'quarantined',
            ).limit(1))
            if skipped_quarantined is not None:
                log.warning(
                    'sender_skipping_quarantined_predecessor event=%s meeting_id=%r event_seq=%s quarantined_event=%s',
                    row['event_code'], row['meeting_id'], row['event_seq'], skipped_quarantined,
                )
            lease = uuid4().hex
            attempt = row['attempt_count'] + 1
            conn.execute(update(outbox).where(outbox.c.event_code == row['event_code']).values(
                status='sending', ready_at=now + 60, lease=lease, attempt_count=attempt))
            return row['body'], lease, attempt

    def _deliver(self, event, lease, attempt):
        try:
            with self.client.stream('POST', self.url, headers={'Authorization': 'Bearer ' + self.token},
                                    json=event, follow_redirects=False, timeout=10) as reply:
                code = reply.status_code
                # Drain small success response bodies (excluding 204 & error responses) so httpx reuses keep-alive.
                if (
                    code in self.success_codes
                    and code != 204
                    and not getattr(reply, 'is_stream_consumed', True)
                ):
                    raw_len = reply.headers.get('content-length') if hasattr(reply, 'headers') else None
                    too_large = bool(raw_len and raw_len.strip().isdigit() and int(raw_len.strip()) > 4096)
                    if not too_large and hasattr(reply, 'iter_raw'):
                        drained = 0
                        for chunk in reply.iter_raw(chunk_size=1024):
                            drained += len(chunk)
                            if drained >= 4096:
                                break
        except httpx.TransportError:
            code = 0
        except Exception as exc:
            log.warning('delivery_client_error event=%s error=%s', event.get('event_id'), _safe_stack(exc))
            code = 0
        if code in self.success_codes:
            status = 'confirmed'
        elif code in (0, 408, 425, 429) or 500 <= code < 600:
            status = 'pending'
        else:
            status = 'quarantined'
        delay = random.uniform(0.5, 1) * min(300, 2 ** min(attempt, 9)) if status == 'pending' else 0
        with self.store.transaction() as conn:
            conn.execute(update(outbox).where(outbox.c.event_code == event['event_id'], outbox.c.lease == lease).values(
                status=status, ready_at=self.store.now(conn) + delay, lease=None,
                last_error=None if status == 'confirmed' else (f'HTTP_{code}' if code else 'NETWORK_ERROR')))
        if status == 'confirmed':
            if code == 409:
                log.info('sender_delivered_duplicate event=%s meeting_id=%r code=%s attempt=%d',
                         event['event_id'], event['task']['meeting_id'], code, attempt)
            else:
                log.info('sender_delivered event=%s meeting_id=%r code=%s attempt=%d',
                         event['event_id'], event['task']['meeting_id'], code, attempt)
        else:
            level = logging.ERROR if status == 'quarantined' else logging.WARNING
            log.log(level, 'delivery_%s event=%s meeting_id=%r code=%s',
                    status, event['event_id'], event['task']['meeting_id'], code)

    def once(self):
        work = self.claim()
        if work is None:
            return False
        self._deliver(*work)
        return True

    def _next_ready_delay(self, max_wait: float = DEFAULT_PG_LISTEN_FALLBACK_SECONDS) -> float:
        earlier = outbox.alias('earlier')
        ready_filter = (
            outbox.c.status.in_(('pending', 'sending')),
            ~exists(select(earlier.c.event_code).where(
                earlier.c.meeting_id == outbox.c.meeting_id,
                earlier.c.event_seq < outbox.c.event_seq,
                earlier.c.status.in_(('pending', 'sending')),
            )),
        )
        with self.store.engine.connect() as conn:
            if self.store.mysql and self.store.clock is None:
                soonest, now_val = conn.execute(select(
                    func.min(outbox.c.ready_at),
                    func.unix_timestamp(func.now(6)),
                ).where(*ready_filter)).one()
                now = float(now_val)
            else:
                now = self.store.now(conn)
                soonest = conn.scalar(select(func.min(outbox.c.ready_at)).where(*ready_filter))
        if soonest is None:
            return max_wait
        return max(0.5, min(max_wait, float(soonest) - now))

    def _sleep(self, seconds: float, *, exact: bool = False, backoff: bool = False) -> None:
        if self.stop_event.is_set():
            return
        if sleep is not _REAL_SLEEP:
            sleep(seconds)
            return
        if backoff:
            self.stop_event.wait(max(0.0, float(seconds)))
            return
        self._poll.wait(seconds, stop_event=self.stop_event, exact=exact)

    def _invoke_sleep(self, seconds: float, *, exact: bool = False, backoff: bool = False) -> None:
        if '_sleep' in self.__dict__:
            self._sleep(seconds)
            return
        self._sleep(seconds, exact=exact, backoff=backoff)

    def _pump(self, executor: ThreadPoolExecutor | None, active: set) -> bool:
        if executor is None or 'once' in self.__dict__:
            return self.once()
        finished = {fut for fut in active if fut.done()}
        active -= finished
        db_error = None
        for fut in finished:
            try:
                fut.result()
            except _DB_ERRORS as exc:
                if db_error is None:
                    db_error = exc
            except Exception as exc:
                log.error('sender_delivery_future_error error=%s', _safe_stack(exc))
        if db_error is not None:
            raise db_error
        dispatched = False
        while len(active) < self.max_concurrency and not self.stop_event.is_set():
            work = self.claim()
            if work is None:
                break
            fut = executor.submit(self._deliver, *work)
            fut.add_done_callback(lambda _f: self._poll.wake())
            active.add(fut)
            dispatched = True
        return dispatched or bool(finished)

    def replay(self, event_id):
        with self.store.transaction() as conn:
            ok = conn.execute(update(outbox).where(outbox.c.event_code == event_id, outbox.c.status == 'quarantined').values(
                status='pending', ready_at=self.store.now(conn), lease=None)).rowcount == 1
        if ok:
            self.store.notify('sop_v08_result')
        return ok

    def replay_meeting(self, meeting_id):
        with self.store.transaction() as conn:
            count = conn.execute(update(outbox).where(
                outbox.c.meeting_id == meeting_id, outbox.c.status == 'quarantined',
            ).values(status='pending', ready_at=self.store.now(conn), lease=None)).rowcount
        if count:
            self.store.notify('sop_v08_result')
        return count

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
        use_pool = self.max_concurrency > 1 and 'once' not in self.__dict__
        executor = ThreadPoolExecutor(max_workers=self.max_concurrency, thread_name_prefix='sender') if use_pool else None
        active: set = set()
        try:
            if not self.store.postgres:
                with self._wakeup_bus.listen(TOPIC_SOP_OUTBOX, on_wakeup=lambda _p: self._poll.wake()) as listener:
                    idle_cap = UDP_IDLE_POLL_SECONDS if listener.active else NON_PG_IDLE_POLL_SECONDS
                    self._poll.max_interval = idle_cap
                    while not self.stop_event.is_set():
                        try:
                            self.report_backlog()
                            if self._pump(executor, active):
                                self._poll.mark_busy()
                            else:
                                if any(f.done() for f in active):
                                    continue
                                if active and len(active) >= self.max_concurrency:
                                    # All slots busy: wake via future done_callback instead of polling DB at 5 QPS.
                                    self._invoke_sleep(idle_cap, exact=True)
                                elif listener.active:
                                    wait_for = self._next_ready_delay(idle_cap)
                                    self._invoke_sleep(wait_for, exact=True)
                                else:
                                    # Without UDP wakeup, AdaptivePoll already caps idle sleep at 1.5s; skip extra DB query.
                                    self._invoke_sleep(self._poll.interval, exact=False)
                            failures = 0
                        except _DB_ERRORS as exc:
                            failures = min(failures + 1, 6)
                            delay = min(30, 2 ** (failures - 1))
                            log.error('sender_storage_error error=%s delay=%s', type(exc).__name__, delay)
                            self._invoke_sleep(delay, backoff=True)
                        except Exception as exc:
                            failures = min(failures + 1, 6)
                            delay = min(30, 2 ** (failures - 1))
                            log.error('sender_unexpected_error delay=%s error=%s', delay, _safe_stack(exc))
                            self._invoke_sleep(delay, backoff=True)
                return

            import psycopg
            while not self.stop_event.is_set():
                try:
                    with psycopg.connect(self.store.postgres_dsn, autocommit=True, connect_timeout=5) as db:
                        db.execute('LISTEN sop_v08_result')
                        while not self.stop_event.is_set():
                            self.report_backlog()
                            if not self._pump(executor, active):
                                if any(f.done() for f in active):
                                    continue
                                wait_for = (
                                    DEFAULT_PG_LISTEN_FALLBACK_SECONDS
                                    if active and len(active) >= self.max_concurrency
                                    else self._next_ready_delay(DEFAULT_PG_LISTEN_FALLBACK_SECONDS)
                                )
                                # Wait in short slices when active/idle so done futures & SIGTERM exit promptly.
                                deadline = monotonic() + wait_for
                                slice_cap = 0.2 if active else 1.0
                                while not self.stop_event.is_set():
                                    remaining = deadline - monotonic()
                                    if remaining <= 0:
                                        break
                                    notified = False
                                    for _ in db.notifies(timeout=min(slice_cap, remaining), stop_after=1):
                                        notified = True
                                        break
                                    if notified or any(f.done() for f in active):
                                        break
                            failures = 0
                except _DB_ERRORS as exc:
                    failures = min(failures + 1, 6)
                    delay = min(30, 2 ** (failures - 1))
                    log.error('sender_storage_error error=%s delay=%s', type(exc).__name__, delay)
                    self._invoke_sleep(delay, backoff=True)
                except Exception as exc:
                    failures = min(failures + 1, 6)
                    delay = min(30, 2 ** (failures - 1))
                    log.error('sender_unexpected_error delay=%s error=%s', delay, _safe_stack(exc))
                    self._invoke_sleep(delay, backoff=True)
        finally:
            if executor is not None:
                executor.shutdown(wait=True, cancel_futures=False)


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument('--replay', metavar='EVENT_ID')
    commands.add_argument('--replay-meeting', metavar='MEETING_ID')
    commands.add_argument('--status', action='store_true')
    args = parser.parse_args()
    settings = Settings()
    if args.status:
        store = Store(settings.database_url, role='sender')
        try:
            print(json.dumps(backlog(store), ensure_ascii=False))
        finally:
            store.close()
        return
    configure_logging('sender')
    log.info('sender_boot url=%s', _sanitize_boot_url(settings.sop_result_url))
    token = settings.sop_result_token.get_secret_value()
    if token and token == settings.service_token.get_secret_value():
        parser.error('Use independent inbound and receiver credentials')
    context = ssl.create_default_context(cafile=settings.sop_result_ca_file or None)
    limits = httpx.Limits(max_connections=64, max_keepalive_connections=32)
    store = Store(settings.database_url, role='sender')
    sender = None
    try:
        with httpx.Client(verify=context, trust_env=False, limits=limits) as client:
            sender = Sender(store, client, settings.sop_result_url, token)

            def _handle_signal(signum, _frame):
                log.info('sender_shutdown_signal signal=%s', signum)
                sender.request_stop()

            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    signal.signal(sig, _handle_signal)
                except (ValueError, OSError):
                    pass

            if args.replay:
                if not sender.replay(args.replay):
                    parser.exit(1, 'No quarantined event matches this ID\n')
            elif args.replay_meeting:
                count = sender.replay_meeting(args.replay_meeting)
                print(json.dumps({'replayed': count}))
            else:
                sender.run()
    finally:
        if sender is not None:
            sender.close()
        store.close()


if __name__ == '__main__':
    main()
