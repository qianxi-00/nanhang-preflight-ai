"""Zero-dependency loopback UDP wakeup bus and adaptive exponential-backoff polling helper.

In single-container (allinone) deployments, each receiver process binds its own dedicated
loopback UDP port injected by the supervisor so writers wake workers/SSE hubs in <1ms
without polling MySQL. In multi-container deployments (where ports are unset or unreachable),
WakeupBus degrades cleanly to no-op and callers fall back to AdaptivePoll.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
import os
import socket
from threading import Event, Lock, Thread
from typing import Any


__all__ = [
    'TOPIC_SOP_TASK',
    'TOPIC_SOP_OUTBOX',
    'TOPIC_QA_WORK',
    'TOPIC_QA_TURN_EVENT',
    'TOPIC_ENV_VARS',
    'FALLBACK_ENV_VAR',
    'allocate_wakeup_env',
    'WakeupListener',
    'WakeupBus',
    'AdaptivePoll',
    'notify_wakeup',
]

log = logging.getLogger('preflight.wakeup')

TOPIC_SOP_TASK = 'sop_task'
TOPIC_SOP_OUTBOX = 'sop_outbox'
TOPIC_QA_WORK = 'qa_work'
TOPIC_QA_TURN_EVENT = 'qa_turn_event'

TOPIC_ENV_VARS: dict[str, str] = {
    TOPIC_SOP_TASK: 'PREFLIGHT_WAKEUP_SOP_PORT',
    TOPIC_SOP_OUTBOX: 'PREFLIGHT_WAKEUP_SENDER_PORT',
    TOPIC_QA_WORK: 'PREFLIGHT_WAKEUP_QA_WORKER_PORT',
    TOPIC_QA_TURN_EVENT: 'PREFLIGHT_WAKEUP_QA_API_PORT',
}
FALLBACK_ENV_VAR = 'PREFLIGHT_WAKEUP_PORT'
_LOOPBACK = '127.0.0.1'
_MAX_PACKET_BYTES = 32


def _parse_port(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        port = int(str(raw).strip())
    except ValueError:
        return None
    return port if 1 <= port <= 65535 else None


def allocate_wakeup_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Allocate distinct ephemeral loopback UDP ports for all wakeup channels."""
    source = os.environ if env is None else env
    allocated: dict[str, str] = {}
    used_ports: set[int] = set()
    pending_env_names: list[str] = []
    for env_name in TOPIC_ENV_VARS.values():
        existing = _parse_port(source.get(env_name))
        if existing is not None:
            allocated[env_name] = str(existing)
            used_ports.add(existing)
        else:
            pending_env_names.append(env_name)
    sockets: list[socket.socket] = []
    try:
        for env_name in pending_env_names:
            for _ in range(32):
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.bind((_LOOPBACK, 0))
                sockets.append(sock)
                port = sock.getsockname()[1]
                if port not in used_ports:
                    used_ports.add(port)
                    allocated[env_name] = str(port)
                    break
            else:
                raise OSError(f'failed to allocate distinct UDP wakeup port for {env_name}')
    finally:
        for sock in sockets:
            try:
                sock.close()
            except OSError:
                pass
    return allocated


class WakeupListener:
    """Single-topic loopback UDP receiver that triggers an Event and optional callback."""

    def __init__(
        self,
        topic: str,
        port: int | None,
        *,
        on_wakeup: Callable[[str], Any] | None = None,
    ) -> None:
        self.topic = topic
        self.port = _parse_port(port)
        self._on_wakeup = on_wakeup
        self.event = Event()
        self._stop = Event()
        self._lock = Lock()
        self._sock: socket.socket | None = None
        self._thread: Thread | None = None
        self.active = False

        if self.port is not None:
            self._start()

    def _start(self) -> None:
        sock: socket.socket | None = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind((_LOOPBACK, self.port))
            sock.settimeout(0.5)
        except OSError as exc:
            log.warning(
                'wakeup_listener_bind_failed topic=%s port=%s error=%s',
                self.topic, self.port, type(exc).__name__,
            )
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            return
        self._sock = sock
        self.active = True
        self._thread = Thread(target=self._loop, name=f'wakeup-{self.topic}', daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        sock = self._sock
        if sock is None:
            return
        while not self._stop.is_set():
            try:
                data, _addr = sock.recvfrom(64)
            except TimeoutError:
                continue
            except OSError:
                break
            if self._stop.is_set() or not data:
                continue
            payload = data.decode('utf-8', errors='ignore').strip()
            if not payload:
                continue
            self.event.set()
            if self._on_wakeup is not None:
                try:
                    self._on_wakeup(payload)
                except Exception as exc:
                    log.warning('wakeup_callback_error topic=%s error=%s', self.topic, type(exc).__name__)

    def wait(self, timeout: float) -> bool:
        """Wait up to ``timeout`` seconds for a wakeup signal and clear it when observed."""
        woken = self.event.wait(max(0.0, float(timeout)))
        if woken:
            self.event.clear()
        return woken

    def close(self) -> None:
        with self._lock:
            if self._stop.is_set():
                return
            self._stop.set()
            sock = self._sock
            self._sock = None
            thread = self._thread
            self._thread = None
            self.active = False
        if sock is not None:
            # Poke our own loopback socket so blocking recvfrom exits immediately on Windows/Linux.
            if self.port is not None:
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as poke:
                        poke.setblocking(False)
                        poke.sendto(b'', (_LOOPBACK, self.port))
                except OSError:
                    pass
            try:
                sock.close()
            except OSError:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)

    def __enter__(self) -> WakeupListener:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()


class WakeupBus:
    """Loopback UDP publisher/subscriber keyed by topic with zero-exception fire-and-forget notify."""

    def __init__(
        self,
        *,
        ports: Mapping[str, int] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        source = os.environ if env is None else env
        fallback_port = _parse_port(source.get(FALLBACK_ENV_VAR))
        resolved: dict[str, int] = {}
        for topic, env_name in TOPIC_ENV_VARS.items():
            port = _parse_port(source.get(env_name))
            if port is None:
                port = fallback_port
            if port is not None:
                resolved[topic] = port
        if ports:
            for topic, raw_port in ports.items():
                port = _parse_port(raw_port)
                if port is not None:
                    resolved[topic] = port
                else:
                    resolved.pop(topic, None)
        self._ports = resolved
        self._fallback_port = fallback_port
        self._lock = Lock()
        self._tx_sock: socket.socket | None = None
        self._closed = False

    def port_for(self, topic: str) -> int | None:
        port = self._ports.get(topic)
        if port is not None:
            return port
        return self._fallback_port

    def enabled(self, topic: str | None = None) -> bool:
        if topic is None:
            return bool(self._ports) or self._fallback_port is not None
        return self.port_for(topic) is not None

    def _get_tx_socket(self) -> socket.socket | None:
        if self._closed:
            return None
        sock = self._tx_sock
        if sock is not None:
            return sock
        with self._lock:
            if self._closed:
                return None
            if self._tx_sock is None:
                tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                tx.setblocking(False)
                self._tx_sock = tx
            return self._tx_sock

    def notify(self, topic: str, payload: str = '') -> bool:
        """Send a non-blocking <=32B UDP wakeup packet to 127.0.0.1:<port>. Never raises."""
        port = self.port_for(topic)
        if port is None:
            return False
        raw = f'{topic}:{payload}' if payload else topic
        packet = raw.encode('utf-8', errors='ignore')[:_MAX_PACKET_BYTES]
        if not packet:
            packet = b'1'
        try:
            sock = self._get_tx_socket()
            if sock is None:
                return False
            sock.sendto(packet, (_LOOPBACK, port))
            return True
        except OSError:
            return False

    def listen(
        self,
        topic: str,
        on_wakeup: Callable[[str], Any] | None = None,
    ) -> WakeupListener:
        """Bind a dedicated loopback UDP listener for ``topic``."""
        return WakeupListener(topic, self.port_for(topic), on_wakeup=on_wakeup)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            sock = self._tx_sock
            self._tx_sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def __enter__(self) -> WakeupBus:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()


class AdaptivePoll:
    """Adaptive exponential-backoff waiter that resets to active_interval and wakes immediately."""

    def __init__(
        self,
        *,
        initial: float = 0.25,
        max_interval: float = 1.5,
        factor: float = 1.5,
        active_interval: float = 0.05,
        stop_event: Event | None = None,
    ) -> None:
        if initial <= 0 or max_interval <= 0 or factor < 1.0 or active_interval <= 0:
            raise ValueError('AdaptivePoll intervals must be positive and factor >= 1.0')
        self.initial = float(initial)
        self.max_interval = max(self.initial, float(max_interval))
        self.factor = float(factor)
        self.active_interval = min(self.initial, float(active_interval))
        self._stop_event = stop_event
        self._event = Event()
        self._lock = Lock()
        self._interval = self.initial

    @property
    def interval(self) -> float:
        with self._lock:
            return self._interval

    def wake(self) -> None:
        """Reset delay to active_interval and unblock any current wait immediately."""
        with self._lock:
            self._interval = self.active_interval
        self._event.set()

    def mark_busy(self) -> None:
        """Reset delay to active_interval after processing work."""
        with self._lock:
            self._interval = self.active_interval

    def reset(self) -> None:
        """Reset delay back to initial interval."""
        with self._lock:
            self._interval = self.initial

    def wait(
        self,
        max_wait: float | None = None,
        *,
        stop_event: Event | None = None,
        exact: bool = False,
    ) -> bool:
        """Wait for up to the current backoff interval (or exact max_wait); return True if woken."""
        stopper = stop_event if stop_event is not None else self._stop_event
        if stopper is not None and stopper.is_set():
            return False
        if exact and max_wait is not None:
            delay = max(0.0, float(max_wait))
        else:
            with self._lock:
                delay = self._interval
            if max_wait is not None:
                delay = min(delay, max(0.0, float(max_wait)))

        if delay <= 0.0:
            if self._event.is_set():
                self._event.clear()
                with self._lock:
                    self._interval = self.active_interval
                return True
            return False

        woken = False
        if stopper is None:
            woken = self._event.wait(delay)
        else:
            remaining = delay
            while remaining > 0.0:
                if stopper.is_set():
                    return False
                step = min(remaining, 0.2)
                if self._event.wait(step):
                    woken = True
                    break
                remaining -= step

        if woken:
            self._event.clear()
            with self._lock:
                self._interval = self.active_interval
            return True

        if not exact:
            with self._lock:
                self._interval = min(self.max_interval, max(self.initial, self._interval * self.factor))
        return False


def notify_wakeup(topic: str, payload: str = '', *, env: Mapping[str, str] | None = None) -> bool:
    """Convenience one-shot UDP notification reading current environment ports. Never raises."""
    source = os.environ if env is None else env
    env_name = TOPIC_ENV_VARS.get(topic)
    port = _parse_port(source.get(env_name)) if env_name else None
    if port is None:
        port = _parse_port(source.get(FALLBACK_ENV_VAR))
    if port is None:
        return False
    raw = f'{topic}:{payload}' if payload else topic
    packet = raw.encode('utf-8', errors='ignore')[:_MAX_PACKET_BYTES] or b'1'
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            sock.sendto(packet, (_LOOPBACK, port))
        return True
    except OSError:
        return False
