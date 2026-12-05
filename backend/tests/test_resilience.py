"""Retries with exponential backoff and jitter, the circuit breaker, and the task deadline."""

import random
from types import SimpleNamespace

import httpx
import pytest

from contextforge.core.integration_ports import IntegrationProviderError, IntegrationUnavailable
from contextforge.core.llm.base import ModelResponse, ToolCall
from contextforge.core.llm.scripted import ScriptedModel
from contextforge.core.resilience import CircuitOpen, CircuitState, ResilientCalls, RetryPolicy
from contextforge.core.settings import Settings
from contextforge.infra.mcp_client import McpClient
from contextforge.worker.workflow import build_research_workflow
from tests.helpers import make_deps, seed_chat_with_dataset, six_task_plan, t1_result


class Clock:
    """A clock that only moves when the code under test sleeps (or a test advances it)."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Flaky:
    """Fails with ``errors`` in order, then returns "ok"."""

    def __init__(self, *errors: Exception) -> None:
        self.errors, self.calls = list(errors), 0

    def __call__(self) -> str:
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return "ok"


def _transient(exc: Exception) -> bool:
    return isinstance(exc, IntegrationUnavailable)


def _calls(clock: Clock, **kwargs) -> ResilientCalls:
    return ResilientCalls(clock=clock, sleep=clock.sleep, rng=random.Random(7), **kwargs)


def _down() -> IntegrationUnavailable:
    return IntegrationUnavailable("down")


def test_transient_failures_back_off_5_15_30_seconds_plus_jitter_then_succeed() -> None:
    clock = Clock()
    flaky = Flaky(_down(), _down(), _down())
    assert _calls(clock).call("gdrive", flaky, is_transient=_transient) == "ok"
    assert flaky.calls == 4
    for wait, base in zip(clock.sleeps, (5, 15, 30), strict=True):
        assert base <= wait <= base * 1.4  # jitter adds up to 40%, never subtracts


def test_jitter_spreads_callers_that_failed_together() -> None:
    policy = RetryPolicy()
    rng = random.Random(1)
    waits = {round(policy.wait_seconds(0, rng), 3) for _ in range(5)}
    assert len(waits) == 5 and all(5 <= w <= 7 for w in waits)


def test_server_retry_after_wins_when_longer_than_the_backoff() -> None:
    clock = Clock()
    flaky = Flaky(IntegrationUnavailable("busy", retry_after=40))
    _calls(clock).call("gdrive", flaky, is_transient=_transient, retry_after=lambda e: 40)
    assert clock.sleeps == [40]


def test_a_non_transient_failure_is_raised_at_once_and_keeps_the_circuit_closed() -> None:
    clock = Clock()
    calls = _calls(clock)
    flaky = Flaky(IntegrationProviderError("bad arguments"))
    with pytest.raises(IntegrationProviderError, match="bad arguments"):
        calls.call("gdrive", flaky, is_transient=_transient)
    assert flaky.calls == 1 and clock.sleeps == []
    assert calls.breaker("gdrive").state == CircuitState.CLOSED


def test_retries_stop_before_a_wait_that_would_pass_the_deadline() -> None:
    clock = Clock()
    flaky = Flaky(_down(), _down())
    with pytest.raises(IntegrationUnavailable):
        _calls(clock).call("gdrive", flaky, is_transient=_transient, deadline=20)
    assert flaky.calls == 2  # waited ~5s once; the ~15s wait would end past 20s
    assert len(clock.sleeps) == 1


def test_circuit_opens_after_retries_fail_then_fails_fast_then_half_opens() -> None:
    clock = Clock()
    calls = _calls(clock, open_seconds=60)
    with pytest.raises(IntegrationUnavailable):
        calls.call("gdrive", Flaky(*[_down() for _ in range(4)]), is_transient=_transient)
    breaker = calls.breaker("gdrive")
    assert breaker.state == CircuitState.OPEN

    skipped = Flaky()
    with pytest.raises(CircuitOpen) as refused:
        calls.call("gdrive", skipped, is_transient=_transient)
    assert skipped.calls == 0 and 0 < refused.value.retry_in_seconds <= 60
    # Other apps have their own breaker.
    assert calls.call("jira", Flaky(), is_transient=_transient) == "ok"

    clock.now += 61  # open long enough: one trial call goes through
    assert calls.call("gdrive", Flaky(), is_transient=_transient) == "ok"
    assert breaker.state == CircuitState.CLOSED


def test_a_failed_half_open_trial_reopens_the_circuit_without_waiting_to_retry() -> None:
    clock = Clock()
    calls = _calls(clock, failure_threshold=4)
    with pytest.raises(IntegrationUnavailable):
        calls.call("gdrive", Flaky(*[_down() for _ in range(4)]), is_transient=_transient)
    clock.now += 61
    clock.sleeps.clear()
    trial = Flaky(_down(), _down())
    with pytest.raises(IntegrationUnavailable):
        calls.call("gdrive", trial, is_transient=_transient)
    assert trial.calls == 1 and clock.sleeps == []  # found live in the demo: it slept first
    assert calls.breaker("gdrive").state == CircuitState.OPEN
    with pytest.raises(CircuitOpen):
        calls.call("gdrive", Flaky(), is_transient=_transient)


def test_only_one_trial_call_while_half_open() -> None:
    clock = Clock()
    calls = _calls(clock, failure_threshold=1, policy=RetryPolicy(delays=()))
    with pytest.raises(IntegrationUnavailable):
        calls.call("gdrive", Flaky(_down()), is_transient=_transient)
    clock.now += 61
    breaker = calls.breaker("gdrive")
    breaker.before_call()  # the trial is in flight
    with pytest.raises(CircuitOpen):
        breaker.before_call()


@pytest.mark.parametrize(
    ("respond", "retry_after"),
    [
        (lambda: httpx.Response(429, headers={"Retry-After": "12"}), 12.0),
        (lambda: httpx.Response(503), None),
    ],
)
def test_mcp_client_reports_429_and_5xx_as_transient(respond, retry_after) -> None:
    with httpx.Client(transport=httpx.MockTransport(lambda _: respond())) as http:
        with pytest.raises(IntegrationUnavailable) as raised:
            McpClient(http).call_tool("https://mcp.test/mcp", "token", "search", {})
    assert raised.value.retry_after == retry_after


def test_mcp_client_reports_a_timeout_as_transient() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        with pytest.raises(IntegrationUnavailable, match="timed out"):
            McpClient(http).call_tool("https://mcp.test/mcp", "token", "search", {})


def test_mcp_client_reports_a_bad_request_as_not_transient() -> None:
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(400))) as http:
        with pytest.raises(IntegrationProviderError) as raised:
            McpClient(http).call_tool("https://mcp.test/mcp", "token", "search", {})
    assert not isinstance(raised.value, IntegrationUnavailable)


class _KeepsQuerying(ScriptedModel):
    """Runs a new query whenever tools are offered; returns its script's result otherwise."""

    def invoke(self, request):
        if request.stage != "execute" or not request.tools:
            return super().invoke(request)
        turn = len(request.messages)
        call = ToolCall(
            id=f"q{turn}",
            name="sql_query",
            arguments={"dataset_id": "a2", "sql": f"SELECT {turn}"},
        )
        return ModelResponse(tool_calls=[call], stop_reason="tool_use")


def _run_with_task_clock(monkeypatch, tmp_path, execute_script):
    """One plan's research run whose task clock moves 25s each time execute reads it, against
    a 60s task deadline."""
    ticks = iter(range(0, 10_000, 25))
    monkeypatch.setattr(
        "contextforge.worker.stages.execute.time", SimpleNamespace(monotonic=lambda: next(ticks))
    )
    settings = Settings(
        _env_file=None,
        model_backend="scripted",
        run_worker=False,
        checkpoint_path=tmp_path / "checkpoint.sqlite",
        dev_token=None,
        task_deadline_seconds=60,
    )
    model = _KeepsQuerying(
        {"plan": [ModelResponse(structured=six_task_plan())], "execute": execute_script}
    )
    deps = make_deps(model, tasks_in_flight=1, settings=settings)
    req = seed_chat_with_dataset(deps, chat_id="c1", user_id="u1", dataset_id="a2")
    deps.repositories.messages.update_request_status("c1", req.message_id, "ACCEPTED", "RUNNING")
    build_research_workflow(deps, checkpointer=None).invoke(
        {"chat_id": "c1", "message_id": req.message_id},
        {"configurable": {"thread_id": req.message_id}},
    )
    return [
        t
        for t in deps.repositories.tasks.list_by_request(req.message_id)
        if t.kind == "sql_analysis"
    ]


def test_a_task_past_its_deadline_returns_partial_findings(monkeypatch, tmp_path) -> None:
    tasks = _run_with_task_clock(monkeypatch, tmp_path, [ModelResponse(structured=t1_result())] * 3)
    for task in tasks:
        assert (task.status, task.attempt) == ("COMPLETED", 1)
        note = task.result.uncertainties[-1]
        assert note.startswith("stopped at the task deadline; findings may be partial")
        assert "6 pages" not in note  # it stopped before the tool-call cap


def test_a_task_that_fails_past_its_deadline_is_not_retried(monkeypatch, tmp_path) -> None:
    prose = ModelResponse(text="I could not finish.")
    tasks = _run_with_task_clock(monkeypatch, tmp_path, [prose] * 6)
    ran = [t for t in tasks if t.failure_reason != "dependency failed"]
    assert ran and all(t.status == "FAILED" for t in tasks)
    for task in ran:  # one attempt each: no retry once the deadline has passed
        assert (task.attempt, task.failure_reason) == (1, "task deadline reached")
