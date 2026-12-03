from contextlib import contextmanager
from hashlib import sha256
import inspect
import logging
import random
from threading import BoundedSemaphore
from time import monotonic, sleep

from langgraph.checkpoint.postgres import PostgresSaver
from langsmith import tracing_context
from preflight_ai.platform.sop_v07_model import CallCancelled, ExecutionError, TransportError, fit_input, model_task
from preflight_ai.platform.sop_v07_store import LeaseLost
import psycopg


log = logging.getLogger('sop.v07.runtime')


class FencedSaver(PostgresSaver):
    def __init__(self, conn, *, store=None, claim=None):
        super().__init__(conn)
        self.store = store
        self.claim = claim

    def put(self, config, checkpoint, metadata, new_versions):
        with self.store.fenced(self.claim):
            return super().put(config, checkpoint, metadata, new_versions)

    def put_writes(self, config, writes, task_id, task_path=''):
        with self.store.fenced(self.claim):
            return super().put_writes(config, writes, task_id, task_path)


class ModelSlots:
    def __init__(self, store, settings):
        self.store = store
        self.per_meeting = settings.v07_model_per_meeting
        self.total = settings.v07_model_global
        self.local = BoundedSemaphore(self.total)

    @staticmethod
    def _pg_slot(conn, namespace, start, count):
        for offset in range(count):
            key = (start + offset, namespace)
            if conn.execute('SELECT pg_try_advisory_lock(%s::int, %s::int)', key).fetchone()[0]:
                return key
        return None

    @contextmanager
    def take(self, meeting_id, remaining):
        if not self.store.postgres:
            while not self.local.acquire(timeout=min(0.1, remaining())):
                pass
            try:
                yield
            finally:
                self.local.release()
            return
        # Both advisory lock namespaces are dedicated to this service and share the same DB.
        first = int.from_bytes(sha256(meeting_id.encode()).digest()[:4], 'big') % (2**31 - 64)
        with psycopg.connect(self.store.postgres_dsn, autocommit=True, connect_timeout=5) as conn:
            delay = 0.05
            while True:
                remaining()
                per_meeting = self._pg_slot(conn, 7810701, first, self.per_meeting)
                if per_meeting:
                    if self._pg_slot(conn, 7810702, 0, self.total):
                        break
                    conn.execute('SELECT pg_advisory_unlock(%s::int, %s::int)', per_meeting)
                sleep(min(remaining(), random.uniform(0.05, delay)))
                delay = min(0.5, delay * 2)
            yield  # Closing the dedicated connection releases its locks, including after a worker exit.


def _accepted_kwargs(model):
    if model is None:
        return set()
    try:
        params = inspect.signature(model).parameters
    except (TypeError, ValueError):
        return set()
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()):
        return {'capability', 'cancel_event'}
    return {name for name in ('capability', 'cancel_event') if name in params}


class TaskRuntime:
    def __init__(self, store, claim, slots, model, *, cancel_event=None):
        self.store = store
        self.claim = claim
        self.slots = slots
        self.model = model
        self.cancel_event = cancel_event
        self._model_kwargs = _accepted_kwargs(model)
        self.limits = claim['plan']['limits']
        self.deadline = (claim['clock_monotonic'] + claim['started_at'] + claim['plan']['deadline_seconds']
                         - claim['claimed_at'])

    def remaining(self):
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise LeaseLost
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise ExecutionError('TASK_DEADLINE', retryable=True)
        return remaining

    def fits(self, prompt, payload, schema):
        return fit_input(prompt, payload, schema) <= self.limits['context']

    def memo(self, key, compute, *, cache_if=None):
        key = sha256(key.encode()).hexdigest()
        value = self.store.artifact(self.claim, key)
        if value is not None:
            return value
        self.remaining()
        value = compute()
        if cache_if is not None and not cache_if(value):
            return value
        return self.store.save_artifact(self.claim, key, value)

    def call(self, key, prompt, payload, schema, *, capability=None):
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise LeaseLost
        input_cost = fit_input(prompt, payload, schema)
        if input_cost > self.limits['context']:
            raise ExecutionError('INPUT_BUDGET_EXCEEDED')
        cost = input_cost + self.limits['output']
        extra = {}
        if 'capability' in self._model_kwargs:
            extra['capability'] = capability
        if 'cancel_event' in self._model_kwargs:
            extra['cancel_event'] = self.cancel_event
        for attempt in range(self.limits['retries'] + 1):
            try:
                with self.slots.take(self.claim['meeting_id'], self.remaining):
                    timeout = min(self.limits['timeout'], self.remaining())
                    code = self.store.reserve_call(self.claim, cost, self.limits['calls'], self.limits['tokens'])
                    if code:
                        raise ExecutionError(code, retryable=(code == 'TASK_DEADLINE'))
                    token = model_task.set(self.claim.get('id'))
                    try:
                        with tracing_context(enabled=False):
                            return self.model(key, prompt, payload, schema, timeout=timeout,
                                              output_tokens=self.limits['output'], **extra)
                    except CallCancelled:
                        raise LeaseLost from None
                    finally:
                        model_task.reset(token)
            except TransportError as exc:
                if self.cancel_event is not None and self.cancel_event.is_set():
                    raise LeaseLost from None
                if attempt == self.limits['retries']:
                    raise
                # Wait outside the model slot. A gateway hint wins over jittered exponential backoff.
                delay = exc.retry_after if exc.retry_after is not None else random.uniform(0.5, 1) * 2**attempt
                delay = min(delay, self.remaining())
                log.warning('model_retry task_id=%s code=%s status=%s attempt=%d delay=%.1f',
                            self.claim.get('id'), exc.code, exc.status, attempt + 1, delay)
                sleep(delay)

    def _run(self, name, builder, initial, saver=None):
        config = {'max_concurrency': self.slots.per_meeting,
                  'configurable': {'thread_id': f"{self.claim['id']}:1:{name}"}}
        graph = builder.compile(checkpointer=saver, name=name)
        with tracing_context(enabled=False):
            if saver is not None and saver.get_tuple(config) is not None:
                current = graph.get_state(config)
                # The very first checkpoint can exist before the input has been applied.
                if current.next:
                    return graph.invoke(None, config)
                if current.values:
                    return current.values
            return graph.invoke(initial, config)

    def run_graph(self, name, builder, initial):
        self.remaining()
        if self.store.postgres:
            with FencedSaver.from_conn_string(self.store.postgres_dsn) as saver:
                saver.store, saver.claim = self.store, self.claim
                return self._run(name, builder, initial, saver)
        return self._run(name, builder, initial)
