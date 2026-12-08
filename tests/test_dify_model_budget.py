import socket
from threading import Lock

import httpx
import pytest

from preflight_ai.platform import dify_model
from preflight_ai.platform.config import Settings
from preflight_ai.platform.dify_model import PROBE_METHOD, DifyStructuredModel, DifyWorkflowClient
from preflight_ai.platform.sop_v07_model import ExecutionError, ProbeResult, TransportError
from test_dify_model import FORM, INFO, PROBE_TEXT, configured, envelope, gateway


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)

    def refuse_network(*args, **kwargs):
        pytest.fail('Dify budget tests must use MockTransport instead of a real service.')

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', refuse_network)
    monkeypatch.setattr(socket, 'create_connection', refuse_network)
    monkeypatch.setattr(socket, 'getaddrinfo', refuse_network)


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(dify_model, 'monotonic', clock, raising=False)
    return clock


def timed_gateway(clock, costs):
    sent = []

    def respond(request):
        sent.append(request)
        clock.advance(costs[len(sent) - 1])
        if request.url.path.endswith('/info'):
            result = INFO
        elif request.url.path.endswith('/parameters'):
            result = {'user_input_form': FORM}
        else:
            result = envelope()
        return httpx.Response(200, json=result)

    return sent, httpx.Client(transport=httpx.MockTransport(respond))


def request_budgets(sent):
    budgets = []
    for request in sent:
        phases = request.extensions['timeout']
        assert set(phases) == {'connect', 'read', 'write', 'pool'}
        assert len(set(phases.values())) == 1
        budgets.append(phases['read'])
    return budgets


def test_call_shares_one_budget_across_checks_probe_and_business_request(clock):
    sent, http = timed_gateway(clock, [1, 2, 3, 0])
    model = DifyStructuredModel(configured(), http_client=http)
    try:
        result = model('test', '合成', {}, ProbeResult, timeout=10, output_tokens=512)
    finally:
        model.close()
    assert result == ProbeResult.model_validate_json(PROBE_TEXT)
    assert [request.method for request in sent] == ['GET', 'GET', 'POST', 'POST']
    assert request_budgets(sent) == [10, 9, 7, 4]


@pytest.mark.parametrize(('costs', 'methods', 'cached'), [
    ([10], ['GET'], False),
    ([1, 9], ['GET', 'GET'], False),
    ([1, 2, 7], ['GET', 'GET', 'POST'], False),
    ([1, 2, 3, 4], ['GET', 'GET', 'POST', 'POST'], True),
])
def test_call_stops_at_exhaustion_and_recovers_without_caching_failed_probe(clock, costs, methods, cached, caplog):
    caplog.set_level('INFO', logger='preflight.dify')
    sent, http = timed_gateway(clock, costs)
    model = DifyStructuredModel(configured(), http_client=http)
    try:
        with pytest.raises(TransportError) as caught:
            model('test', '合成', {}, ProbeResult, timeout=10, output_tokens=512)
        assert (caught.value.code, caught.value.retryable) == ('MODEL_TIMEOUT', True)
        assert [request.method for request in sent] == methods
        assert model.method == (PROBE_METHOD if cached else None)
        # Let all later requests succeed; the same instance must recover after the failed call.
        costs.extend([0] * 4)
        before = len(sent)
        assert model('test', '合成', {}, ProbeResult, timeout=10, output_tokens=512).items[0].status == 'ok'
        assert len(sent) - before == (1 if cached else 4)
        assert model.method == PROBE_METHOD
    finally:
        model.close()
    assert http.is_closed
    if len(methods) == 4:
        assert 'code=MODEL_TIMEOUT http=200' in caplog.text
        assert 'tokens=10/5/15' in caplog.text


def test_standalone_probe_owns_a_budget_and_uses_cached_success_without_requests(clock):
    sent, http = timed_gateway(clock, [1, 2, 0])
    model = DifyStructuredModel(configured(), http_client=http)
    try:
        assert model.probe(10) == PROBE_METHOD
        assert model.probe(1) == PROBE_METHOD
    finally:
        model.close()
    assert request_budgets(sent) == [10, 9, 7]


def test_probed_calls_each_own_a_fresh_budget(clock):
    sent, http = timed_gateway(clock, [1, 2, 3, 2, 0])
    model = DifyStructuredModel(configured(), http_client=http)
    try:
        model.probe(10)
        for timeout in (5, 8):
            assert model('test', '合成', {}, ProbeResult, timeout=timeout, output_tokens=512).items[0].status == 'ok'
    finally:
        model.close()
    assert request_budgets(sent) == [10, 9, 7, 5, 8]


@pytest.mark.parametrize(('costs', 'expected', 'timeout'), [([2, 0], [10, 8], False), ([10], [10], True),
                                                           ([2, 8], [10, 8], True)])
def test_standalone_check_app_does_not_reset_or_accept_exhausted_budget(clock, costs, expected, timeout):
    sent, http = timed_gateway(clock, costs)
    client = DifyWorkflowClient(configured(), http_client=http)
    try:
        if timeout:
            with pytest.raises(TransportError, match='^MODEL_TIMEOUT$'):
                client.check_app(10)
        else:
            assert client.check_app(10) is None
    finally:
        client.close()
    assert request_budgets(sent) == expected


@pytest.mark.parametrize('entry', ['call', 'probe', 'check_app', 'run'])
@pytest.mark.parametrize('timeout', [0, -1])
def test_empty_budget_never_sends_a_request(clock, entry, timeout):
    sent, http = timed_gateway(clock, [])
    model = DifyStructuredModel(configured(), http_client=http)
    try:
        with pytest.raises(TransportError, match='^MODEL_TIMEOUT$'):
            invoke(model, entry, timeout)
    finally:
        model.close()
    assert sent == []


def invoke(model, entry, timeout):
    if entry == 'call':
        return model('test', '合成', {}, ProbeResult, timeout=timeout, output_tokens=512)
    if entry == 'probe':
        return model.probe(timeout)
    if entry == 'check_app':
        return model.client.check_app(timeout)
    return model.client.run('合成', '{}', timeout=timeout, output_tokens=512)


class ContendedLock:
    """A held lock whose owner can finish at a controlled time without sleeping."""
    def __init__(self, clock, delay, on_release=lambda: None):
        self.clock, self.delay, self.on_release = clock, delay, on_release
        self.lock = Lock()
        self.lock.acquire()

    def acquire(self, blocking=True, timeout=-1):
        if self.delay is None:
            return self.lock.acquire(blocking, timeout)
        delay, self.delay = self.delay, None
        if timeout >= 0 and delay > timeout:
            self.clock.advance(timeout)
            return False
        self.clock.advance(delay)
        self.on_release()
        self.lock.release()
        return self.lock.acquire(blocking, timeout)

    def release(self):
        self.lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *args):
        self.release()


@pytest.mark.parametrize('entry', ['call', 'probe'])
def test_probe_lock_timeout_has_no_requests_then_recovers(clock, entry):
    sent, http = timed_gateway(clock, [0] * 4)
    model = DifyStructuredModel(configured(), http_client=http)
    model.lock = ContendedLock(clock, 11)
    try:
        with pytest.raises(TransportError, match='^MODEL_TIMEOUT$'):
            invoke(model, entry, 10)
        assert sent == []
        assert model.method is None
        # The other owner releases its lock after the waiting caller has timed out.
        model.lock.release()
        invoke(model, entry, 10)
        assert model.method == PROBE_METHOD
    finally:
        model.close()
    assert http.is_closed


@pytest.mark.parametrize(('delay', 'expired'), [(2, False), (10, True)])
def test_probe_lock_wait_consumes_call_budget_even_if_another_owner_probed(clock, delay, expired):
    sent, http = timed_gateway(clock, [0] * 4)
    model = DifyStructuredModel(configured(), http_client=http)
    model.lock = ContendedLock(clock, delay, lambda: setattr(model, 'method', PROBE_METHOD))
    try:
        if expired:
            with pytest.raises(TransportError, match='^MODEL_TIMEOUT$'):
                invoke(model, 'call', 10)
            assert sent == []
        else:
            assert invoke(model, 'call', 10).items[0].status == 'ok'
            assert [request.method for request in sent] == ['POST']
            assert request_budgets(sent) == [8]
        # Exact-deadline acquisition must release the acquired lock on error, too.
        assert model.lock.acquire(False)
        model.lock.release()
    finally:
        model.close()


def test_standalone_probe_deducts_its_own_lock_wait(clock):
    sent, http = timed_gateway(clock, [1, 2, 0])
    model = DifyStructuredModel(configured(), http_client=http)
    model.lock = ContendedLock(clock, 2)
    try:
        assert model.probe(10) == PROBE_METHOD
    finally:
        model.close()
    assert request_budgets(sent) == [8, 7, 5]


@pytest.mark.parametrize('entry', ['call', 'probe', 'check_app', 'run'])
def test_initialization_lock_timeout_sends_nothing_and_recovers(clock, entry):
    sent, http = timed_gateway(clock, [0] * 4)
    model = DifyStructuredModel(configured())
    model.client.lock = ContendedLock(clock, 11, lambda: setattr(model.client, 'http', http))
    try:
        with pytest.raises(TransportError, match='^MODEL_TIMEOUT$'):
            invoke(model, entry, 10)
        assert sent == []
        assert model.method is None
        model.client.lock.release()
        model.client.http = http
        invoke(model, entry, 10)
    finally:
        model.close()
    assert http.is_closed


@pytest.mark.parametrize(('entry', 'methods', 'budgets'), [
    ('call', ['GET', 'GET', 'POST', 'POST'], [8, 7, 6, 5]),
    ('probe', ['GET', 'GET', 'POST'], [8, 7, 6]),
    ('check_app', ['GET', 'GET'], [8, 7]),
    ('run', ['POST'], [8]),
])
def test_initialization_lock_wait_is_deducted_for_each_public_entry(clock, entry, methods, budgets):
    sent, http = timed_gateway(clock, [1] * 4)
    model = DifyStructuredModel(configured())
    model.client.lock = ContendedLock(clock, 2, lambda: setattr(model.client, 'http', http))
    try:
        invoke(model, entry, 10)
    finally:
        model.close()
    assert [request.method for request in sent] == methods
    assert request_budgets(sent) == budgets
    assert http.is_closed


def test_initialization_lock_exact_deadline_releases_without_request(clock):
    sent, http = timed_gateway(clock, [])
    model = DifyStructuredModel(configured())
    model.client.lock = ContendedLock(clock, 10, lambda: setattr(model.client, 'http', http))
    try:
        with pytest.raises(TransportError, match='^MODEL_TIMEOUT$'):
            invoke(model, 'run', 10)
        assert sent == []
        assert model.client.lock.acquire(False)
        model.client.lock.release()
    finally:
        model.close()
    assert http.is_closed


def test_client_creation_time_is_charged_before_first_request(clock, monkeypatch):
    sent, http = timed_gateway(clock, [0])

    def create_client(**kwargs):
        clock.advance(2)
        assert kwargs == {'verify': True, 'trust_env': False, 'follow_redirects': False}
        return http

    monkeypatch.setattr(dify_model.httpx, 'Client', create_client)
    client = DifyWorkflowClient(configured())
    try:
        assert client.run('合成', '{}', timeout=10, output_tokens=512).text == PROBE_TEXT
    finally:
        client.close()
    assert request_budgets(sent) == [8]
    assert http.is_closed


def test_injected_client_skips_initialization_lock_and_still_closes(clock):
    sent, http = timed_gateway(clock, [0])
    client = DifyWorkflowClient(configured(), http_client=http)
    client.lock = ContendedLock(clock, 11)
    try:
        assert client.run('合成', '{}', timeout=10, output_tokens=512).text == PROBE_TEXT
    finally:
        client.lock.release()
        client.close()
    assert request_budgets(sent) == [10]
    assert http.is_closed


def test_failed_probe_releases_lock_and_does_not_cache_invalid_output(clock):
    sent, http = gateway(envelope(text='invalid'), envelope())
    model = DifyStructuredModel(configured(v07_model_retries=0), http_client=http)
    try:
        with pytest.raises(ExecutionError, match='^MODEL_INVALID_OUTPUT$'):
            model.probe(10)
        assert model.method is None
        assert model.probe(10) == PROBE_METHOD
    finally:
        model.close()
    assert [request.method for request in sent] == ['GET', 'GET', 'POST', 'GET', 'GET', 'POST']


@pytest.mark.parametrize('entry', ['probe', 'run'])
def test_standalone_entry_rejects_a_success_that_arrives_after_deadline(clock, entry):
    costs = [1, 2, 7] if entry == 'probe' else [10]
    sent, http = timed_gateway(clock, costs)
    model = DifyStructuredModel(configured(), http_client=http)
    try:
        with pytest.raises(TransportError, match='^MODEL_TIMEOUT$'):
            invoke(model, entry, 10)
        assert model.method is None
    finally:
        model.close()
    assert len(sent) == len(costs)
