"""The tool calls of one model turn run at the same time and are answered in the model's order."""

import threading
import time
from types import SimpleNamespace
from typing import Any

from langchain_core.messages import AIMessage

from contextforge.core.llm.base import ToolSpec
from contextforge.core.llm.scripted import ScriptedModel
from contextforge.core.settings import Settings
from contextforge.core.tools.base import ToolContext, ToolResult
from contextforge.worker.stages.execute import TaskContext, run_tools
from tests.helpers import make_deps, seed_chat_with_dataset

PAUSE = 0.3


class SlowSearch:
    """A search that takes PAUSE seconds and records how many runs overlapped."""

    spec = ToolSpec(name="web_search", description="Test search", input_schema={})
    permission = "READ"

    def __init__(self, fail: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        self.queries: list[str] = []
        self.running = 0
        self.peak = 0
        self.lock = threading.Lock()
        self.fail = fail

    def run(self, arguments: dict[str, Any], tool_context: ToolContext) -> ToolResult:
        with self.lock:
            self.queries.append(arguments["q"])
            self.running += 1
            self.peak = max(self.peak, self.running)
        time.sleep(PAUSE)
        with self.lock:
            self.running -= 1
        if arguments["q"] in self.fail:
            return ToolResult(status="error", error="provider unavailable", retryable=True)
        return ToolResult(status="ok", text=f"hits for {arguments['q']}")


def _turn(queries: list[str], *, in_parallel: int = 4, per_task: int = 12, fail=frozenset()):
    """Run one ``run_tools`` turn whose AIMessage asks for a search per query."""
    deps = make_deps(ScriptedModel({}))
    request = seed_chat_with_dataset(deps, chat_id="c1", user_id="u1", dataset_id="a2")
    deps.settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        tool_calls_in_parallel=in_parallel,
        web_tool_calls_per_task=per_task,
    )
    search = SlowSearch(set(fail))
    deps.tools = {"web_search": search}
    calls = [
        {"id": f"call-{n}", "name": "web_search", "args": {"q": q}} for n, q in enumerate(queries)
    ]
    state = {
        "task_id": "t1",
        "request_message_id": request.message_id,
        "chat_id": "c1",
        "user_id": "u1",
        "messages": [AIMessage(content="", tool_calls=calls)],
        "tool_calls_made": 0,
        "seen_calls": {},
        "no_progress_turns": 0,
    }
    task = SimpleNamespace(kind="web_search")
    runtime = SimpleNamespace(context=TaskContext(task=task, request_state={}, sources=[]))  # type: ignore[arg-type]
    started = time.monotonic()
    update = run_tools(state, runtime, worker_dependencies=deps)  # type: ignore[arg-type]
    return update, search, time.monotonic() - started


def test_one_turns_searches_run_together_and_answer_in_the_models_order() -> None:
    update, search, seconds = _turn(["a", "b", "c", "d"])

    assert search.peak == 4
    assert seconds < 2 * PAUSE  # the slowest call, not the sum of four
    answers = update["messages"]
    assert [m.tool_call_id for m in answers] == ["call-0", "call-1", "call-2", "call-3"]
    assert [m.content for m in answers] == [f"hits for {q}" for q in "abcd"]
    assert update["tool_calls_made"] == 4


def test_the_pool_never_runs_more_calls_at_once_than_configured() -> None:
    _, search, _ = _turn(["a", "b", "c", "d", "e"], in_parallel=2)

    assert search.peak == 2
    assert sorted(search.queries) == ["a", "b", "c", "d", "e"]


def test_the_same_call_twice_in_a_turn_runs_once_and_answers_both() -> None:
    update, search, _ = _turn(["a", "a", "b"])

    assert sorted(search.queries) == ["a", "b"]
    first, repeat, _ = update["messages"]
    assert repeat.tool_call_id == "call-1"
    assert first.content in repeat.content
    assert update["tool_calls_made"] == 2


def test_a_failed_call_answers_its_repeat_with_the_failure_and_stays_retryable() -> None:
    update, search, _ = _turn(["down", "down"], fail={"down"})

    assert search.queries == ["down"]
    assert [m.additional_kwargs["status"] for m in update["messages"]] == ["error", "error"]
    assert update["seen_calls"] == {}  # a later turn may run it again


def test_calls_past_the_task_allowance_are_not_run() -> None:
    update, search, _ = _turn(["a", "b", "c", "d"], per_task=3)

    assert sorted(search.queries) == ["a", "b", "c"]
    assert update["messages"][3].additional_kwargs["status"] == "not_executed"
    assert update["tool_calls_made"] == 3
