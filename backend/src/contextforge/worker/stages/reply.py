"""Reply stage: answer a message that needs no research, from what the chat already holds.

The planner routes here when the message is a statement ("I now know LangGraph, add it to my
resume") or a question the chat's earlier reports and saved files answer. One model call
writes the reply; before it, the model may read saved copies with ``read_artifact`` (the full
earlier report, a file read from a connected app, a page already fetched), at most
``MAX_READ_TURNS`` turns. No web search, no connected-app call, no citation pipeline: the
reply says which saved files it used and when they were saved.
"""

import logging

from langchain_core.messages import AnyMessage, HumanMessage, ToolMessage

from contextforge.core.context.builder import ContextInputs, build_context
from contextforge.core.context.prompts import load_prompt, prompt_version
from contextforge.core.entities.message import MessageKind, RequestStatus, Sender, TextMessage
from contextforge.core.entities.model_call import Stage
from contextforge.core.ids import derived_id, now_iso
from contextforge.core.llm.base import ModelRequest, ToolCall
from contextforge.core.llm.errors import ModelError
from contextforge.core.logging import request_context
from contextforge.core.state import RequestState
from contextforge.core.tools.base import Tool, ToolContext, ToolResult
from contextforge.worker.dependencies import WorkerDependencies
from contextforge.worker.request_state import load_request
from contextforge.worker.stages.execute import ai_message
from contextforge.worker.stages.guards import check_not_cancelled, leave_running
from contextforge.worker.stages.plan import PlanResult, prior_messages

logger = logging.getLogger(__name__)

# Turns of saved-file reads before the reply must be written: the report, the file a claim
# cites, and a next part of either.
MAX_READ_TURNS = 3
READ_TOOL = "read_artifact"
# The tool context's task id for the reply's reads: not a research task.
REPLY_TASK_ID = "reply"
NO_REPLY = "The reply could not be written."
READS_USED = "[runtime] No more reads. Write the reply now from what you have read."


def write_reply(
    request_state: RequestState, planned: PlanResult, worker_dependencies: WorkerDependencies
) -> str:
    """Write the reply as a text Message and complete the request; FAILED when the model
    cannot be called or answers nothing. The Message id derives from the request, so a re-run
    overwrites it. Raises ``Cancelled`` when the user cancelled meanwhile."""
    chat_id, request_message_id = request_state["chat_id"], request_state["request_message_id"]
    with request_context(request_message_id):
        check_not_cancelled(worker_dependencies, chat_id, request_message_id)
        try:
            text = _reply_text(request_state, planned, worker_dependencies)
        except ModelError as exc:  # an exhausted budget or a passed deadline among them
            logger.warning("reply model call failed: %s", exc)
            text = None
        if not text:
            leave_running(
                worker_dependencies, chat_id, request_message_id, RequestStatus.FAILED, NO_REPLY
            )
            return RequestStatus.FAILED.value
        worker_dependencies.repositories.messages.save(_reply_message(request_state, text))
        leave_running(worker_dependencies, chat_id, request_message_id, RequestStatus.COMPLETED)
        logger.info("reply saved (%d chars)", len(text))
        return RequestStatus.COMPLETED.value


def _reply_text(
    request_state: RequestState, planned: PlanResult, worker_dependencies: WorkerDependencies
) -> str | None:
    """The model's reply after at most ``MAX_READ_TURNS`` turns of reads; the last call is
    offered no tool, so it must answer."""
    read = worker_dependencies.tools.get(READ_TOOL)
    tools = [read.spec] if read is not None else []
    request = load_request(
        worker_dependencies.repositories.messages,
        request_state["chat_id"],
        request_state["request_message_id"],
    )
    context = build_context(
        ContextInputs(
            memory=request_state["memory"]["text"],
            stage_prompt=load_prompt(prompt_version(Stage.REPLY)),
            chat_id=request_state["chat_id"],
            request=request,
            preferences=request_state["memory"]["preferences"],
            constraints=list(request_state["constraints"]),
            facts=[],
            open_questions=[],
            # The planner's note on what to say and which saved files to read.
            next_action=planned.get("reply_brief") or planned["next_action"],
            dependency_summaries=[],
            evidence_slices=[],
            tools=tools,
            sources=[],
            prior_messages=prior_messages(worker_dependencies, request),
            loop_messages=[],
        ),
        worker_dependencies.budgets,
    )
    model = worker_dependencies.model_for(
        request_state["request_message_id"], memory_version=request_state["memory"]["version"]
    )
    messages: list[AnyMessage] = [HumanMessage(context.user_text)]
    for turn in range(MAX_READ_TURNS + 1):
        offered = tools if turn < MAX_READ_TURNS else []
        if turn == MAX_READ_TURNS:
            messages.append(HumanMessage(READS_USED))
        response = model.invoke(
            ModelRequest(
                stage=Stage.REPLY,
                model=worker_dependencies.model_id(Stage.REPLY),
                system=context.system,
                messages=messages,
                tools=offered,
                request_message_id=request_state["request_message_id"],
            )
        )
        if not (response.tool_calls and offered and read is not None):
            return (response.text or "").strip() or None
        messages.append(ai_message(response))
        messages.extend(_read(call, read, request_state) for call in response.tool_calls)
    return None


def _read(call: ToolCall, read: Tool, request_state: RequestState) -> ToolMessage:
    """Answer one tool call: a read of a saved file, or an error naming the only tool."""
    if call.name != READ_TOOL:
        result = ToolResult(
            status="error", error=f"unknown tool {call.name}; only {READ_TOOL}", error_class="code"
        )
    else:
        result = read.run(
            call.arguments,
            ToolContext(
                chat_id=request_state["chat_id"],
                user_id=request_state["user_id"],
                request_message_id=request_state["request_message_id"],
                task_id=REPLY_TASK_ID,
                tool_call_id=call.id,
            ),
        )
    logger.info("reply read %s: %s", call.arguments.get("artifactId"), result.status)
    content = result.text if result.status == "ok" else f"error: {result.error}"
    return ToolMessage(content=content or "", tool_call_id=call.id)


def _reply_message(request_state: RequestState, text: str) -> TextMessage:
    now = now_iso()
    return TextMessage(
        message_id=derived_id(f"{request_state['request_message_id']}:reply"),
        chat_id=request_state["chat_id"],
        user_id=request_state["user_id"],
        sender=Sender.ASSISTANT,
        kind=MessageKind.TEXT,
        request_message_id=request_state["request_message_id"],
        content=text,
        created_at=now,
        updated_at=now,
    )
