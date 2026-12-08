from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import inspect
import logging
import random
from threading import BoundedSemaphore, Lock
from time import monotonic, sleep
from typing import Annotated, Any, NotRequired, Required, get_args, get_origin, get_type_hints

from preflight_ai.platform.parallel import ordered_parallel
from preflight_ai.platform.retry import RetryPolicy, compute_backoff, is_retryable_model_error, sleep_with_cancel
from preflight_ai.platform.sop_v07_model import CallCancelled, ExecutionError, fit_input, model_task
from preflight_ai.platform.sop_v07_store import LeaseLost


log = logging.getLogger('sop.v07.runtime')

START = '__start__'
END = '__end__'


@dataclass(frozen=True)
class Send:
    """Transitional fan-out descriptor replacing langgraph.types.Send."""

    node: str
    arg: Any


class _CompiledGraph:
    def __init__(self, state_schema, nodes, edges, conditional_edges):
        self._nodes = nodes
        self._edges = edges
        self._conditional = conditional_edges
        self._reducers = self._extract_reducers(state_schema)

    @staticmethod
    def _extract_reducers(state_schema) -> dict[str, Any]:
        reducers: dict[str, Any] = {}
        try:
            hints = get_type_hints(state_schema, include_extras=True)
        except Exception:
            hints = getattr(state_schema, '__annotations__', {}) or {}
        for field_name, ann in hints.items():
            while get_origin(ann) in (Required, NotRequired):
                args = get_args(ann)
                if not args:
                    break
                ann = args[0]
            if get_origin(ann) is Annotated:
                meta = get_args(ann)[1:]
                if meta and callable(meta[0]):
                    reducers[field_name] = meta[0]
        return reducers

    def _merge(self, state: dict, update: dict | None) -> None:
        if not update:
            return
        for key, val in update.items():
            reducer = self._reducers.get(key)
            if reducer is not None:
                prev = state.get(key)
                if prev is None:
                    prev = {} if isinstance(val, dict) else [] if isinstance(val, list) else val
                    state[key] = reducer(prev, val) if prev is not val else val
                else:
                    state[key] = reducer(prev, val)
            else:
                state[key] = val

    def invoke(self, initial: dict, config: dict | None = None) -> dict:
        state = dict(initial or {})
        max_conc = max(1, int((config or {}).get('max_concurrency') or 1))
        current: str | list[Send] = START
        while current != END:
            if current in self._conditional:
                routed = self._conditional[current](state)
                if isinstance(routed, list):
                    if not routed:
                        break
                    sends = [item for item in routed if isinstance(item, Send)]
                    results = ordered_parallel(
                        sends,
                        lambda item: self._nodes[item.node](item.arg),
                        limit=max_conc,
                    )
                    for update in results:
                        self._merge(state, update)
                    next_nodes = {self._edges.get(item.node, END) for item in sends}
                    if len(next_nodes) != 1:
                        raise RuntimeError(f'fan-out targets diverge: {next_nodes}')
                    current = next(iter(next_nodes))
                else:
                    current = routed
                continue
            if current == START:
                current = self._edges.get(START, END)
                continue
            update = self._nodes[current](state)
            self._merge(state, update)
            current = self._edges.get(current, END)
        return state


class StateGraph:
    """Minimal pure-Python transitional graph runner replacing langgraph.graph.StateGraph."""

    def __init__(self, state_schema: Any) -> None:
        self.state_schema = state_schema
        self._nodes: dict[str, Any] = {}
        self._edges: dict[str, str] = {}
        self._conditional: dict[str, Any] = {}

    def add_node(self, node_or_name: Any, action: Any = None) -> None:
        if action is None:
            self._nodes[node_or_name.__name__] = node_or_name
        else:
            self._nodes[str(node_or_name)] = action

    def add_edge(self, source: str, target: str) -> None:
        self._edges[source] = target

    def add_conditional_edges(self, source: str, path: Any, _path_map: Any = None) -> None:
        self._conditional[source] = path

    def compile(self, *, checkpointer: Any = None, name: str | None = None) -> _CompiledGraph:
        return _CompiledGraph(self.state_schema, dict(self._nodes), dict(self._edges), dict(self._conditional))


class ModelSlots:
    """In-process bounded concurrency slots (global + per-meeting) with zero DB connections."""

    def __init__(self, store, settings):
        self.store = store
        self.per_meeting = max(1, int(settings.v07_model_per_meeting))
        self.total = max(1, int(settings.v07_model_global))
        self.local = BoundedSemaphore(self.total)
        self._lock = Lock()
        self._meetings: dict[str, list] = {}

    def _acquire_meeting_sem(self, meeting_id: str) -> BoundedSemaphore:
        with self._lock:
            entry = self._meetings.get(meeting_id)
            if entry is None:
                entry = [BoundedSemaphore(self.per_meeting), 0]
                self._meetings[meeting_id] = entry
            entry[1] += 1
            return entry[0]

    def _release_meeting_ref(self, meeting_id: str) -> None:
        with self._lock:
            entry = self._meetings.get(meeting_id)
            if entry is not None:
                entry[1] -= 1
                if entry[1] <= 0:
                    self._meetings.pop(meeting_id, None)

    @contextmanager
    def take(self, meeting_id, remaining):
        meeting_sem = self._acquire_meeting_sem(meeting_id)
        acquired_meeting = False
        acquired_global = False
        try:
            while not acquired_meeting:
                timeout = min(0.1, remaining())
                acquired_meeting = meeting_sem.acquire(timeout=timeout)
            while not acquired_global:
                timeout = min(0.1, remaining())
                acquired_global = self.local.acquire(timeout=timeout)
            yield
        finally:
            if acquired_global:
                self.local.release()
            if acquired_meeting:
                meeting_sem.release()
            self._release_meeting_ref(meeting_id)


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
        try:
            self.remaining()
        except ExecutionError:
            # If the lease was already taken by another worker, LeaseLost takes precedence over local deadline.
            self.store.assert_lease(self.claim)
            raise
        value = compute()
        if cache_if is not None and not cache_if(value):
            return value
        return self.store.save_artifact(self.claim, key, value)

    def call(self, key, prompt, payload, schema, *, capability=None, retry_invalid_output: bool = False):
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
        max_retries = max(0, int(self.limits['retries']))
        policy = RetryPolicy(max_retries=max_retries, base_delay=0.8, max_delay=30.0, jitter_ratio=0.25)
        for attempt in range(max_retries + 1):
            try:
                with self.slots.take(self.claim['meeting_id'], self.remaining):
                    timeout = min(self.limits['timeout'], self.remaining())
                    code = self.store.reserve_call(self.claim, cost, self.limits['calls'], self.limits['tokens'])
                    if code:
                        raise ExecutionError(code, retryable=(code == 'TASK_DEADLINE'))
                    token = model_task.set(self.claim.get('id'))
                    try:
                        return self.model(key, prompt, payload, schema, timeout=timeout,
                                          output_tokens=self.limits['output'], **extra)
                    except CallCancelled:
                        raise LeaseLost from None
                    finally:
                        model_task.reset(token)
            except ExecutionError as exc:
                if self.cancel_event is not None and self.cancel_event.is_set():
                    raise LeaseLost from None
                retryable = (
                    is_retryable_model_error(exc, include_invalid_output=retry_invalid_output)
                    and exc.code != 'MODEL_CONFIGURATION_CHANGED'
                )
                if not retryable or attempt >= max_retries:
                    raise
                # Wait outside the model slot. A gateway hint wins over jittered exponential backoff.
                delay = compute_backoff(
                    attempt,
                    policy=policy,
                    retry_after=getattr(exc, 'retry_after', None),
                    remaining=self.remaining(),
                    rng=random,
                )
                log.warning('model_retry task_id=%s code=%s status=%s attempt=%d delay=%.1f',
                            self.claim.get('id'), exc.code, getattr(exc, 'status', None), attempt + 1, delay)
                if self.cancel_event is not None:
                    if sleep_with_cancel(delay, self.cancel_event):
                        raise LeaseLost from None
                else:
                    sleep(delay)

    def run_graph(self, name, builder, initial):
        self.remaining()
        config = {
            'max_concurrency': self.slots.per_meeting,
            'configurable': {'thread_id': f"{self.claim['id']}:1:{name}"},
        }
        graph = builder.compile(name=name)
        return graph.invoke(initial, config)
