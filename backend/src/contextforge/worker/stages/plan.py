"""Plan stage and plan gate (spec 9.1): a request becomes a validated plan, or one question.

Both are plain functions the workflow wraps as tasks. They never call ``interrupt()``: the plan
stage returns the clarification as a ``pending`` payload and the workflow interrupts on it.
"""

import logging
import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime
from typing import Any, NotRequired, TypedDict
from zoneinfo import ZoneInfo

from langchain_core.messages import HumanMessage
from pydantic import ValidationError

from contextforge.core.context.builder import ContextInputs, build_context
from contextforge.core.context.prompts import load_prompt, prompt_version
from contextforge.core.context.resolver import ResolvedContext, resolve_context
from contextforge.core.entities.artifact import Artifact, ArtifactKind, ArtifactStatus
from contextforge.core.entities.integration import ConnectionStatus
from contextforge.core.entities.message import (
    ClarificationMessage,
    Message,
    MessageKind,
    ReportMessage,
    RequestMessage,
    RequestStatus,
    Sender,
)
from contextforge.core.entities.model_call import Stage
from contextforge.core.entities.task import Task, TaskStatus
from contextforge.core.ids import derived_id, new_ulid, now_iso
from contextforge.core.llm.base import ModelRequest, ModelResponse
from contextforge.core.llm.errors import ModelError
from contextforge.core.llm.fit import read_answer
from contextforge.core.logging import request_context
from contextforge.core.services.credentials import contains_credential
from contextforge.core.services.memory import user_timezone
from contextforge.core.state import PendingInterrupt, PlanEntry, RequestState
from contextforge.worker.dependencies import WorkerDependencies
from contextforge.worker.planner import (
    PlannedTask,
    PlannerOutput,
    check_task_graph,
    read_plan_leniently,
    with_inferred_dependencies,
)
from contextforge.worker.request_state import load_request
from contextforge.worker.stages.errors import one_line
from contextforge.worker.stages.guards import check_not_cancelled, leave_running
from contextforge.worker.stages.sources import available_artifacts, source_line

logger = logging.getLogger(__name__)

# One question per request at most, and only about the chat's own sources: a public web
# question is planned on its most likely reading (live: the planner asked for "the period" of
# "this week", then asked it again after the answer).
MAX_CLARIFICATIONS = 1
NO_MORE_QUESTIONS = "Do not ask another question; plan with stated assumptions"
FORCED_PLAN = "You may not ask '{question}' or any other question. Plan on its most likely reading."
NOT_ASKED = "Not asked: '{question}'. Planned on its most likely reading."
NO_PERIOD = "none stated; use the most recent information available"
# A constraint naming these is the planner restating its own output rules (live finding L-2),
# not something the user stated; the report drops it so no later request inherits it.
_PLAN_MECHANICS = re.compile(
    r"\b(?:plan|task|tasks|kind|schema|inputArtifactIds|JSON|format)\b", re.IGNORECASE
)
# A constraint quoting the engine's own instructions (the constants above, the retry's
# rejection and the plan prompt): gpt-oss and MiniMax copied NO_MORE_QUESTIONS (bake-off, F9).
_ENGINE_PHRASES = (
    "ask another question",
    "stated assumptions",
    "may not ask",
    "most likely reading",
    "never ask",
    "at most one question",
    "previous plan was rejected",
    "most recent information available",
    "return_result",
)


class PlanFailed(Exception):
    """The request cannot be planned; ``reason`` becomes the request's failure reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PlanResult(TypedDict):
    """What ``create_research_plan`` returns: plain JSON values, so the workflow can checkpoint it.

    ``tasks`` holds ``PlannedTask`` dumps with snake_case keys; ``pending`` is set only when the
    planner asked a question.
    """

    kind: str
    goal: str
    # The research brief, also saved on the request record; empty for a clarification.
    research_brief: str
    constraints: list[str]
    open_questions: list[str]
    next_action: str
    tasks: list[dict[str, Any]]
    pending: PendingInterrupt | None
    period: dict[str, str] | None
    # Set when the planner wanted a question it may not ask; the report lists it.
    assumption: str | None
    # What the user's message is (research, question, statement) and, for kind "reply", what
    # the reply must say and read. Plans checkpointed before 5 Dec 2026 have neither.
    intent: NotRequired[str]
    reply_brief: NotRequired[str]


def clarification_id(request_message_id: str, attempt: int) -> str:
    """The clarification Message id of one plan attempt, so a re-run overwrites, never adds."""
    return derived_id(f"{request_message_id}:clarification:{attempt}")


def create_research_plan(
    request_state: RequestState,
    attempt: int,
    worker_dependencies: WorkerDependencies,
    *,
    today: date | None = None,
) -> PlanResult:
    """Ask the planner for a plan or one clarification; ``attempt`` counts questions answered.

    A clarification is saved as a Message and moves the request RUNNING -> WAITING_USER. A
    question the planner may not ask (``_may_ask``) is never put to the user: the planner is
    called once more, told to plan on the most likely reading, and the result's ``assumption``
    names the question. Raises ``PlanFailed`` when it asks even then, on a second invalid plan,
    an exhausted call budget or a failed model call; ``Cancelled`` propagates. ``today``
    defaults to the user's local date.
    """
    with request_context(request_state["request_message_id"]):
        request = load_request(
            worker_dependencies.repositories.messages,
            request_state["chat_id"],
            request_state["request_message_id"],
        )
        artifacts = available_artifacts(
            worker_dependencies.repositories.artifacts, request_state["chat_id"]
        )
        timezone = user_timezone(request_state["memory"])
        resolved = resolve_context(
            request.content, artifacts, today=today or local_today(timezone), timezone=timezone
        )
        may_ask = _may_ask(attempt, artifacts)
        inputs = _planner_inputs(
            request_state, may_ask, worker_dependencies, request, artifacts, resolved
        )
        output = _plan_or_fail(request_state, inputs, worker_dependencies)
        logger.info("planner returned a %s (intent: %s)", output.kind, output.intent)
        assumption = None
        if output.kind == "clarification" and not may_ask:
            logger.warning("planner asked a question it may not ask; planning instead")
            assumption = NOT_ASKED.format(question=output.question)
            told = FORCED_PLAN.format(question=output.question)
            output = _plan_or_fail(
                request_state,
                replace(inputs, constraints=[*inputs.constraints, told]),
                worker_dependencies,
            )
            if output.kind == "clarification":
                raise PlanFailed("planner asked a question after being told to plan")
        if output.kind == "reply":
            pending = None
            worker_dependencies.activity.emit(
                request_state["request_message_id"], "", "No research needed; replying"
            )
        elif output.kind == "plan":
            pending = None
            if output.research_brief:  # kept on the request record, where the UI reads it
                save_research_brief(request_state, output.research_brief, worker_dependencies)
                worker_dependencies.activity.emit(
                    request_state["request_message_id"], "", "Brief written"
                )
        else:
            pending = _ask_user(request_state, attempt, output, worker_dependencies)
        return PlanResult(
            kind=output.kind,
            goal=output.goal,
            research_brief=output.research_brief if output.kind == "plan" else "",
            constraints=output.constraints,
            open_questions=output.open_questions,
            next_action=output.next_action,
            tasks=[task.model_dump(mode="json") for task in output.tasks or []],
            pending=pending,
            period={"start": resolved.period_start, "end": resolved.period_end}
            if resolved.period_start and resolved.period_end
            else None,
            assumption=assumption,
            intent=output.intent,
            reply_brief=output.reply_brief if output.kind == "reply" else "",
        )


def save_research_brief(
    request_state: RequestState, research_brief: str, worker_dependencies: WorkerDependencies
) -> None:
    """Write the research brief onto the request record (the lead's revisions as well as the
    first)."""
    worker_dependencies.repositories.messages.set_request_research_brief(
        request_state["chat_id"], request_state["request_message_id"], research_brief
    )
    logger.info("research brief saved (%d chars)", len(research_brief))


def _may_ask(attempt: int, artifacts: list[Artifact]) -> bool:
    """Whether the planner may put a question to the user: only the first time, and only in a
    chat with sources of its own to ask about; a public web question is never asked about."""
    return attempt < MAX_CLARIFICATIONS and bool(artifacts)


def validate_and_save_tasks(
    request_state: RequestState,
    planned: Mapping[str, Any],
    worker_dependencies: WorkerDependencies,
    *,
    research_round: int = 1,
) -> list[PlanEntry]:
    """Check ``planned["tasks"]`` against the chat, then create one PLANNED Task per planned
    task, marked with ``research_round``: the plan's are round 1, the lead's follow-ups later.

    Every task is checked before any is saved, so a rejected plan creates nothing. Idempotent:
    when the request already has Tasks of this round (a re-run after a crash before the
    checkpoint), returns their entries and creates none. Entries come back in plan order.
    """
    request_message_id = request_state["request_message_id"]
    with request_context(request_message_id):
        existing = [
            task
            for task in worker_dependencies.repositories.tasks.list_by_request(request_message_id)
            if task.round == research_round
        ]
        if existing:
            logger.info("plan gate found %d tasks already created", len(existing))
            return [_plan_entry(task) for task in existing]
        planned_tasks = _refs_as_dependencies(
            [PlannedTask.model_validate(task) for task in planned["tasks"]]
        )
        _check_plan(
            planned_tasks,
            worker_dependencies.repositories.artifacts.list_by_chat(request_state["chat_id"]),
        )
        tasks = _new_tasks(planned_tasks, request_message_id, research_round)
        worker_dependencies.repositories.tasks.save_all(tasks)
        logger.info("plan gate created %d round-%d tasks", len(tasks), research_round)
        if research_round > 1:  # announced only once the round is accepted and saved
            researchers = "researcher" if len(tasks) == 1 else "researchers"
            worker_dependencies.activity.emit(
                request_message_id,
                "",
                f"Round {research_round}: {len(tasks)} more {researchers}",
            )
        return [_plan_entry(task) for task in tasks]


def local_today(timezone: str) -> date:
    """Today in ``timezone``, the user's."""
    return datetime.now(ZoneInfo(timezone)).date()


def answer_constraint(question: str, answer: str) -> str | None:
    """The constraint a clarification answer adds to the request state; None when the answer holds a
    credential, which never enters the request state or a report (system design section 5)."""
    if contains_credential(answer):
        return None
    return f"User answered '{question}': {answer}"


def is_plan_mechanics(constraint: str) -> bool:
    """True when ``constraint`` is about the plan's format, or quotes the engine's instructions,
    rather than stating something about the user's request."""
    lowered = constraint.lower()
    return _PLAN_MECHANICS.search(constraint) is not None or any(
        phrase in lowered for phrase in _ENGINE_PHRASES
    )


def _planner_inputs(
    request_state: RequestState,
    may_ask: bool,
    worker_dependencies: WorkerDependencies,
    request: RequestMessage,
    artifacts: list[Artifact],
    resolved: ResolvedContext,
) -> ContextInputs:
    """Section 8.2 for the planner: request, sources and prior messages; no tools or facts.
    The memory snapshot supplies the system prefix (with the user's instructions) and the
    preferences."""
    return ContextInputs(
        memory=request_state["memory"]["text"],
        stage_prompt=load_prompt(
            prompt_version(Stage.PLAN),
            tasks_per_round=worker_dependencies.budgets.tasks_per_round,
        ),
        chat_id=request_state["chat_id"],
        request=request,
        preferences=request_state["memory"]["preferences"],
        constraints=_planner_constraints(request_state, may_ask, resolved),
        facts=[],
        open_questions=[],
        next_action="",
        dependency_summaries=[],
        evidence_slices=[],
        tools=[],
        sources=[source_line(artifact, worker_dependencies.blobs) for artifact in artifacts],
        prior_messages=prior_messages(worker_dependencies, request),
        loop_messages=[],
        context_block=_context_block(
            resolved, connected_apps(worker_dependencies, request_state["user_id"])
        ),
    )


def _planner_constraints(
    request_state: RequestState, may_ask: bool, resolved: ResolvedContext
) -> list[str]:
    constraints = list(request_state["constraints"])
    if resolved.period is not None:
        constraints.append(f"Period: {resolved.period}")
    if not may_ask:
        constraints.append(NO_MORE_QUESTIONS)
    return constraints


def _context_block(resolved: ResolvedContext, apps: list[str]) -> str:
    """Today, the period, each source's index status and the user's connected apps; dates live
    here, never in system."""
    return "\n".join(
        [
            f"today: {resolved.today} ({resolved.timezone})",
            f"period: {resolved.period or NO_PERIOD}",
            *(f"{s.artifact_id} index={s.index_status}" for s in resolved.sources),
            *(f"connected app: {app}" for app in apps),
        ]
    )


def connected_apps(worker_dependencies: WorkerDependencies, user_id: str) -> list[str]:
    """``"<id> (<name>)"`` for each app this user has switched on with a working connection:
    the apps whose read tools a web_search task is given (``execute._allowed_tools``)."""
    service = worker_dependencies.integrations
    if service is None:
        return []
    return [
        f"{view.integration_id} ({view.name})"
        for view in service.list_for(user_id)
        if view.status == ConnectionStatus.ACTIVE
    ]


def prior_messages(
    worker_dependencies: WorkerDependencies, request: RequestMessage
) -> list[Message]:
    """The chat's two newest reports from before ``request``, oldest first, each after the
    request it answered: a short follow-up ("Try again.") needs the question, not only the
    claims."""
    in_chat = worker_dependencies.repositories.messages.list_by_chat(request.chat_id)
    reports = [
        m for m in in_chat if isinstance(m, ReportMessage) and m.created_at < request.created_at
    ]
    # Not message_id order alone: a clarification's derived id does not sort by time.
    newest = sorted(reports, key=lambda m: (m.created_at, m.message_id))[-2:]
    asked = {m.message_id: m for m in in_chat if isinstance(m, RequestMessage)}
    prior: list[Message] = []
    for report in newest:
        if report.request_message_id in asked:
            prior.append(asked[report.request_message_id])
        prior.append(report)
    return prior


def _plan_or_fail(
    request_state: RequestState, inputs: ContextInputs, worker_dependencies: WorkerDependencies
) -> PlannerOutput:
    """The planner's output; a call that cannot be made or answered becomes ``PlanFailed``."""
    try:
        return _plan_with_one_retry(request_state, inputs, worker_dependencies)
    except ModelError as exc:  # an exhausted budget or a passed deadline among them
        raise PlanFailed(f"planner model call failed: {exc}") from exc


def _plan_with_one_retry(
    request_state: RequestState, inputs: ContextInputs, worker_dependencies: WorkerDependencies
) -> PlannerOutput:
    """Call the planner; on a schema failure call once more, told what was wrong."""
    try:
        return _call_planner(request_state, inputs, worker_dependencies)
    except ValidationError as rejected:
        errors = one_line(rejected)
        logger.warning("planner output rejected, retrying once: %s", errors)
        # The retry is on record as activity (finding L-3).
        worker_dependencies.activity.emit(
            request_state["request_message_id"], "", "Plan was invalid; retry 1 of 1"
        )
        rejection = f"Previous plan was rejected: {errors}"
        retry_inputs = replace(inputs, constraints=[*inputs.constraints, rejection])
    try:
        return _call_planner(request_state, retry_inputs, worker_dependencies)
    except ValidationError as rejected_again:
        reason = f"planner returned an invalid plan twice: {one_line(rejected_again)}"
        raise PlanFailed(reason) from rejected_again


def _call_planner(
    request_state: RequestState, inputs: ContextInputs, worker_dependencies: WorkerDependencies
) -> PlannerOutput:
    """One guarded, recorded planner call, its answer read leniently and its dependencies
    checked (``worker.planner``); ``ValidationError`` when the answer still breaks the schema."""
    check_not_cancelled(
        worker_dependencies, request_state["chat_id"], request_state["request_message_id"]
    )
    model_context = build_context(inputs, worker_dependencies.budgets)
    request = ModelRequest(
        stage=Stage.PLAN,
        model=worker_dependencies.model_id(Stage.PLAN),
        system=model_context.system,
        messages=[HumanMessage(model_context.user_text), *model_context.messages],
        output_schema=PlannerOutput,
    )
    response = worker_dependencies.model_for(
        request_state["request_message_id"], memory_version=request_state["memory"]["version"]
    ).invoke(request)
    datasets = {s.artifact_id for s in inputs.sources if s.kind == ArtifactKind.DATASET}
    answer, fixes = read_plan_leniently(response.structured, datasets)
    _note_fixes(worker_dependencies, request_state["request_message_id"], response, fixes)
    output, inferred = with_inferred_dependencies(read_answer(PlannerOutput, answer, "plan"))
    _note_fixes(worker_dependencies, request_state["request_message_id"], response, inferred)
    return output


def _note_fixes(
    worker_dependencies: WorkerDependencies,
    request_message_id: str,
    response: ModelResponse,
    fixes: list[str],
) -> None:
    """Log what the lenient read fixed in the planner's answer and add it to the answer's
    ModelCall as ``lenient_fixes``, so the Deep Dive shows the plan was not taken as sent."""
    if not fixes:
        return
    logger.warning("planner answer read leniently: %s", "; ".join(fixes))
    calls = worker_dependencies.repositories.model_calls
    call = calls.get(request_message_id, response.model_call_id) if response.model_call_id else None
    if call is None:  # a replayed answer has no ModelCall of its own
        return
    noted = call.metadata.get("lenient_fixes")
    metadata = {
        **call.metadata,
        "lenient_fixes": [*(noted if isinstance(noted, list) else []), *fixes],
    }
    calls.save(call.model_copy(update={"metadata": metadata}))


def _ask_user(
    request_state: RequestState,
    attempt: int,
    output: PlannerOutput,
    worker_dependencies: WorkerDependencies,
) -> PendingInterrupt:
    """Mark the request waiting, then save the question as a Message; return the payload.

    The status moves first so a request cancelled during the planner call never gets a question.
    A crash between the two heals on re-run: WAITING_USER is accepted and the id is derived.
    """
    if not output.question:
        raise PlanFailed("planner asked without a question")
    leave_running(
        worker_dependencies,
        request_state["chat_id"],
        request_state["request_message_id"],
        RequestStatus.WAITING_USER,
    )
    message_id = clarification_id(request_state["request_message_id"], attempt)
    worker_dependencies.repositories.messages.save(
        _clarification(request_state, message_id, output.question)
    )
    return PendingInterrupt(
        kind=MessageKind.CLARIFICATION.value,
        message_id=message_id,
        question=output.question,
        next_action=output.next_action,
    )


def _clarification(
    request_state: RequestState, message_id: str, question: str
) -> ClarificationMessage:
    now = now_iso()
    return ClarificationMessage(
        message_id=message_id,
        chat_id=request_state["chat_id"],
        user_id=request_state["user_id"],
        sender=Sender.ASSISTANT,
        kind=MessageKind.CLARIFICATION,
        request_message_id=request_state["request_message_id"],
        content=question,
        created_at=now,
        updated_at=now,
    )


def _refs_as_dependencies(planned_tasks: list[PlannedTask]) -> list[PlannedTask]:
    """Move every ``input_artifact_ids`` entry that is a ref of a task in the same plan into
    that task's ``depends_on``: models (live: Gemini) sometimes list another task's ref as an
    input to say they need its output. The graph is checked again, as a moved ref may close a
    cycle; raises ``PlanFailed`` if it does."""
    refs = {task.ref for task in planned_tasks}
    if not any(
        artifact_id in refs for task in planned_tasks for artifact_id in task.input_artifact_ids
    ):
        return planned_tasks
    moved = []
    for task in planned_tasks:
        named_refs = [item for item in task.input_artifact_ids if item in refs]
        if named_refs:
            logger.warning("planned task %s lists task refs %s as inputs", task.ref, named_refs)
            task = task.model_copy(
                update={
                    "input_artifact_ids": [
                        item for item in task.input_artifact_ids if item not in refs
                    ],
                    "depends_on": list(dict.fromkeys([*task.depends_on, *named_refs])),
                }
            )
        moved.append(task)
    try:
        check_task_graph(moved)
    except ValueError as error:
        raise PlanFailed(str(error)) from error
    return moved


def _check_plan(planned_tasks: list[PlannedTask], chat_artifacts: list[Artifact]) -> None:
    """Raise ``PlanFailed`` at the first input the chat cannot supply or unknown dependency."""
    artifacts = {artifact.artifact_id: artifact for artifact in chat_artifacts}
    refs = {task.ref for task in planned_tasks}
    for task in planned_tasks:
        for artifact_id in task.input_artifact_ids:
            _check_input(task.ref, artifact_id, artifacts.get(artifact_id))
        for dependency in task.depends_on:
            if dependency not in refs:
                raise PlanFailed(f"Planned task {task.ref} depends on unknown task {dependency}")


def _check_input(ref: str, artifact_id: str, artifact: Artifact | None) -> None:
    if artifact is None:
        raise PlanFailed(
            f"Planned task {ref} names artifact {artifact_id} that is not in this chat"
        )
    if artifact.status != ArtifactStatus.AVAILABLE:
        raise PlanFailed(
            f"Planned task {ref} names artifact {artifact_id} that is {artifact.status.value}, "
            "not AVAILABLE"
        )


def _new_tasks(
    planned_tasks: list[PlannedTask], request_message_id: str, research_round: int
) -> list[Task]:
    """One PLANNED Task per planned task; ids are made in plan order, so they sort in it."""
    task_ids = {task.ref: new_ulid() for task in planned_tasks}
    now = now_iso()
    return [
        Task(
            task_id=task_ids[task.ref],
            request_message_id=request_message_id,
            kind=task.kind,
            goal=task.goal,
            input_artifact_ids=task.input_artifact_ids,
            depends_on_task_ids=[task_ids[ref] for ref in task.depends_on],
            objective=task.objective,
            output_format=task.output_format,
            tools_and_sources=task.tools_and_sources,
            boundaries=task.boundaries,
            round=research_round,
            status=TaskStatus.PLANNED,
            attempt=1,
            created_at=now,
            updated_at=now,
        )
        for task in planned_tasks
    ]


def _plan_entry(task: Task) -> PlanEntry:
    return PlanEntry(
        task_id=task.task_id,
        kind=task.kind.value,
        status=task.status.value,
        depends_on=task.depends_on_task_ids,
    )
