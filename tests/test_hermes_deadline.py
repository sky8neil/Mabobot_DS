import time

import pytest

from app.services.engine_adapters import HermesAdapter
from app.services.execution_contracts import (
    ExecutionError,
    ExecutionRequest,
    InputEnvelope,
    RouteCandidate,
    RouteSnapshot,
    TaskContext,
    canonical,
)
from app.services.execution_runtime import RunHandle
from app.services.hermes_client import HermesClient


class FakeClock:
    def __init__(self, now=100.0):
        self.now = now
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    value = FakeClock()
    monkeypatch.setattr(time, "time", value.time)
    monkeypatch.setattr(time, "sleep", value.sleep)
    return value


class FakeApi(HermesClient):
    def __init__(self, clock, *, statuses=None, ensure_plan=None, start_delay=0.0,
                 get_delay=0.0, run_id="run-1"):
        super().__init__(base_url="http://fake", api_key="")
        self.clock = clock
        self.timeout = 30.0
        self.statuses = list(statuses or [{"status": "completed", "output": "ok"}])
        self.ensure_plan = list(ensure_plan or [])
        self.start_delay = start_delay
        self.get_delay = get_delay
        self.run_id = run_id
        self.calls = []
        self.ensure_calls = 0
        self.start_calls = 0
        self.get_calls = 0
        self.stop_calls = 0
        self.ensure_timeouts = []
        self.start_timeouts = []
        self.get_timeouts = []

    def ensure_session(self, session_id, *, model=None, system_prompt=None, timeout=None):
        self.ensure_calls += 1
        self.ensure_timeouts.append(timeout)
        self.calls.append(("ensure", session_id, timeout))
        if self.ensure_plan:
            item = self.ensure_plan.pop(0)
            if isinstance(item, tuple):
                delay, error = item
                if delay:
                    self.clock.advance(delay)
                if error is not None:
                    raise error
            elif isinstance(item, Exception):
                raise item
        return session_id

    def start_run(self, session_id, message, *, instructions=None, model=None, timeout=None):
        self.start_calls += 1
        self.start_timeouts.append(timeout)
        self.calls.append(("start", session_id, timeout))
        if self.start_delay:
            self.clock.advance(self.start_delay)
        return self.run_id

    def get_run(self, run_id, timeout=None):
        self.get_calls += 1
        self.get_timeouts.append(timeout)
        self.calls.append(("get", run_id, timeout))
        if self.get_delay:
            self.clock.advance(self.get_delay)
        item = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if isinstance(item, Exception):
            raise item
        return item

    def stop_run(self, run_id, timeout=None):
        self.stop_calls += 1
        self.calls.append(("stop", run_id, timeout))
        return {}


class FakeStore:
    def __init__(self):
        self.saved = []
        self.activated = []

    def load_session(self, chat_id, engine, profile_id, purpose="foreground"):
        return None

    def activate_session_head(self, context):
        self.activated.append(context.run_id)
        return True

    def save_session(self, context, candidate, state):
        self.saved.append((context, candidate, state))
        return True


def make_request(deadline):
    context = TaskContext(
        task_id="task-1",
        run_id="host-run-1",
        request_id="request-1",
        source_kind="system",
        source_chat_id="",
        actor_id="tester",
        component="test",
        task_type="chat",
        delivery_chat_id="",
        delivery_owner="",
        authorization_ref="test",
        permission_revision="1",
        accepted_at=0.0,
        deadline=deadline,
    )
    candidate = RouteCandidate(
        card_id="card-1",
        engine="hermes",
        profile_id="profile-1",
        generation="generation-1",
        model="hermes-model",
        account_key="hermes:profile-1",
        auth_ref="hermes:gateway",
        parameters_json="{}",
    )
    route = RouteSnapshot(revision="revision-1", mode="legacy", candidates=(candidate,),
                          max_attempts=1, tools=())
    envelope = InputEnvelope(instructions="instructions", input_json=canonical("hello"))
    return ExecutionRequest(context, route, envelope, "attempt-1")


def make_handle(adapter, request):
    return RunHandle(
        request.context,
        request.attempt_id,
        request.candidate.generation,
        persist_cancel=lambda run_id: None,
        cancel=adapter.cancel,
    )


def test_expired_before_start_makes_no_requests(clock):
    clock.now = 100.0
    request = make_request(deadline=100.0)
    api = FakeApi(clock)
    store = FakeStore()
    adapter = HermesAdapter(request.candidate, request.route, client=api, store=store)
    handle = make_handle(adapter, request)

    with pytest.raises(ExecutionError) as caught:
        adapter.execute(request, handle)

    assert caught.value.code == "deadline_exceeded"
    assert api.calls == []
    assert store.saved == []
    assert store.activated == []


def test_remaining_200ms_bounds_all_request_timeouts(clock):
    clock.now = 100.0
    request = make_request(deadline=100.2)
    api = FakeApi(clock, statuses=[{"status": "completed", "output": "done"}])
    store = FakeStore()
    adapter = HermesAdapter(request.candidate, request.route, client=api, store=store)
    handle = make_handle(adapter, request)

    result = adapter.execute(request, handle)

    assert result.status == "completed"
    assert result.text == "done"
    assert api.ensure_timeouts[0] == pytest.approx(0.2, abs=1e-9)
    assert api.start_timeouts[0] == pytest.approx(0.2, abs=1e-9)
    assert api.get_timeouts[0] == pytest.approx(0.2, abs=1e-9)
    assert len(store.saved) == 1


def test_slow_get_late_success_raises_and_does_not_save(clock):
    clock.now = 100.0
    request = make_request(deadline=100.5)
    api = FakeApi(clock, statuses=[{"status": "completed", "output": "late"}], get_delay=1.0)
    store = FakeStore()
    adapter = HermesAdapter(request.candidate, request.route, client=api, store=store)
    handle = make_handle(adapter, request)

    with pytest.raises(ExecutionError) as caught:
        adapter.execute(request, handle)

    assert caught.value.code == "deadline_exceeded"
    assert "run-1" in str(caught.value)
    assert getattr(caught.value, "run_id", "") == "run-1"
    assert api.get_calls == 1
    assert api.get_timeouts[0] <= 0.5
    assert api.stop_calls == 1
    assert store.saved == []
    assert adapter._runs == {}


def test_slow_start_binds_run_id_and_skips_get(clock):
    clock.now = 100.0
    request = make_request(deadline=100.5)
    api = FakeApi(clock, statuses=[{"status": "completed", "output": "late"}],
                  start_delay=1.0, run_id="run-slow")
    store = FakeStore()
    adapter = HermesAdapter(request.candidate, request.route, client=api, store=store)
    handle = make_handle(adapter, request)

    with pytest.raises(ExecutionError) as caught:
        adapter.execute(request, handle)

    assert caught.value.code == "deadline_exceeded"
    assert "run-slow" in str(caught.value)
    assert getattr(caught.value, "run_id", "") == "run-slow"
    assert api.start_calls == 1
    assert api.get_calls == 0
    assert api.stop_calls == 1
    assert handle.turn_id == "run-slow"
    assert store.saved == []
    assert adapter._runs == {}


def test_wait_run_caps_get_and_sleep_and_stops_once(clock):
    clock.now = 100.0
    api = FakeApi(clock, statuses=[{"status": "running"}])

    with pytest.raises(ExecutionError) as caught:
        api.wait_run("run-1", deadline=100.2, poll_interval=0.5,
                     stop=lambda: api.stop_run("run-1"))

    assert caught.value.code == "deadline_exceeded"
    assert "run-1" in str(caught.value)
    assert api.get_calls == 1
    assert api.get_timeouts[0] == pytest.approx(0.2, abs=1e-9)
    assert len(clock.sleeps) == 1
    assert clock.sleeps[0] == pytest.approx(0.2, abs=1e-9)
    assert api.stop_calls == 1


def test_timeout_and_cancel_share_single_stop(clock):
    clock.now = 100.0
    api = FakeApi(clock, statuses=[{"status": "running"}], get_delay=1.0)
    stops = []

    with pytest.raises(ExecutionError) as caught:
        api.wait_run("run-1", deadline=100.5, cancelled=lambda: True,
                     stop=lambda: stops.append(1))

    assert caught.value.code == "deadline_exceeded"
    assert len(stops) == 1


def test_get_timeout_after_deadline_stops_once_with_run_id(clock):
    clock.now = 100.0
    api = FakeApi(clock, statuses=[ExecutionError("provider_timeout",
                                                  "Hermes gateway timed out",
                                                  retryable=True)],
                  get_delay=0.22)

    with pytest.raises(ExecutionError) as caught:
        api.wait_run("run-1", deadline=100.2,
                     stop=lambda: api.stop_run("run-1"))

    assert caught.value.code == "deadline_exceeded"
    assert "run-1" in str(caught.value)
    assert getattr(caught.value, "run_id", "") == "run-1"
    assert api.get_calls == 1
    assert api.get_timeouts[0] == pytest.approx(0.2, abs=1e-9)
    assert api.stop_calls == 1


def test_active_cancel_stops_once_and_reads_terminal(clock):
    clock.now = 100.0
    api = FakeApi(clock, statuses=[{"status": "running"},
                                   {"status": "completed", "output": "done"}])
    stops = []

    status = api.wait_run("run-1", deadline=None, cancelled=lambda: True,
                          stop=lambda: stops.append(1), poll_interval=0.1)

    assert status["status"] == "completed"
    assert len(stops) == 1
    assert api.get_calls == 2
    assert clock.sleeps == [0.1]


def test_cancel_run_missing_is_interrupted_unknown(clock):
    clock.now = 100.0
    api = FakeApi(clock, statuses=[ExecutionError("run_missing", "missing")])
    stops = []

    with pytest.raises(ExecutionError) as caught:
        api.wait_run("run-1", deadline=None, cancelled=lambda: True,
                     stop=lambda: stops.append(1))

    assert caught.value.code == "interrupted_unknown"
    assert len(stops) == 1


def test_open_session_retry_recalculates_remaining(clock):
    clock.now = 100.0
    api = FakeApi(clock, ensure_plan=[
        (0.3, ExecutionError("session_deleted", "deleted")),
    ])

    fresh = HermesAdapter._open_session(api, "session-old", "hermes-model", 100.5)

    assert fresh != "session-old"
    assert api.ensure_calls == 2
    assert api.ensure_timeouts[0] == pytest.approx(0.5, abs=1e-9)
    assert api.ensure_timeouts[1] == pytest.approx(0.2, abs=1e-9)


def test_open_session_expired_before_retry_does_not_retry(clock):
    clock.now = 100.0
    api = FakeApi(clock, ensure_plan=[
        (1.0, ExecutionError("session_deleted", "deleted")),
    ])

    with pytest.raises(ExecutionError) as caught:
        HermesAdapter._open_session(api, "session-old", "hermes-model", 100.5)

    assert caught.value.code == "deadline_exceeded"
    assert api.ensure_calls == 1


def test_normal_success_saves_session(clock):
    clock.now = 100.0
    request = make_request(deadline=110.0)
    api = FakeApi(clock, statuses=[{"status": "completed", "output": "hello"}])
    store = FakeStore()
    adapter = HermesAdapter(request.candidate, request.route, client=api, store=store)
    handle = make_handle(adapter, request)

    result = adapter.execute(request, handle)

    assert result.status == "completed"
    assert result.text == "hello"
    assert handle.turn_id == "run-1"
    assert api.stop_calls == 0
    assert adapter._runs == {}
    assert len(store.saved) == 1
    assert store.saved[0][2]["native_session_id"] == handle.session_id
    assert store.saved[0][2]["last_completed_run"] == request.context.run_id
