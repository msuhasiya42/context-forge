"""A message that needs no research is answered in one reply stage from the chat's saved work."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from contextforge.core.entities.artifact import Artifact, ArtifactKind, ArtifactStatus, IndexStatus
from contextforge.core.entities.message import (
    Claim,
    MessageKind,
    ReportBody,
    ReportMessage,
    RequestMessage,
    RequestStatus,
    Sender,
)
from contextforge.core.llm.base import ModelRequest, ModelResponse, ToolCall
from contextforge.core.llm.scripted import ScriptedModel
from contextforge.core.services.trace import TraceRecords, build_trace
from contextforge.core.tools.base import ToolContext
from contextforge.core.values import ArtifactRef, EvidenceRef, Locator
from contextforge.worker.planner import PlannerOutput
from contextforge.worker.workflow import build_research_workflow
from tests.helpers import make_deps, seed_chat_with_dataset

RESUME = "Skills: Python, FastAPI, RAG, MCP. Experience: built agent tooling at Cimba.ai."


def _save_text(deps, artifact_id: str, text: str, *, chat_id="c1", user_id="u1") -> None:
    deps.repositories.artifacts.save(
        Artifact(
            artifact_id=artifact_id,
            user_id=user_id,
            chat_id=chat_id,
            kind=ArtifactKind.RAW_RESULT,
            name="gdrive_read_file_content result call-1",
            media_type="text/plain; charset=utf-8",
            size_bytes=len(text),
            storage_ref=deps.blobs.put(f"{chat_id}/{artifact_id}", text.encode()),
            status=ArtifactStatus.AVAILABLE,
            index_status=IndexStatus.NOT_INDEXED,
            created_at="2026-12-05T10:00:00Z",
        )
    )


def _start(deps, request: RequestMessage) -> None:
    deps.repositories.messages.update_request_status(
        "c1", request.message_id, "ACCEPTED", "RUNNING"
    )


def _context(chat_id="c1", user_id="u1") -> ToolContext:
    return ToolContext(
        chat_id=chat_id, user_id=user_id, request_message_id="r1", task_id="t1", tool_call_id="x"
    )


def test_read_artifact_reads_this_chats_saved_copy_in_parts() -> None:
    deps = make_deps(ScriptedModel({}))
    _save_text(deps, "resume", "a" * 20000)
    tool = deps.tools["read_artifact"]

    first = tool.run({"artifactId": "resume"}, _context())
    header = json.loads(first.text.splitlines()[0])
    assert header["chars"] == 20000 and header["truncated"] and first.artifact_ids == ["resume"]
    rest = tool.run({"artifactId": "resume", "offset": 12000}, _context())
    assert not json.loads(rest.text.splitlines()[0])["truncated"]
    assert len(rest.text.split("\n", 1)[1]) == 8000


def test_read_artifact_refuses_other_chats_other_users_and_datasets() -> None:
    deps = make_deps(ScriptedModel({}))
    seed_chat_with_dataset(deps, chat_id="c1", user_id="u1", dataset_id="a2")
    _save_text(deps, "theirs", RESUME, chat_id="c2", user_id="u2")
    _save_text(deps, "mine", RESUME)
    tool = deps.tools["read_artifact"]

    other_chat = tool.run({"artifactId": "theirs"}, _context())
    other_user = tool.run({"artifactId": "mine"}, _context(user_id="u2"))
    dataset = tool.run({"artifactId": "a2"}, _context())
    assert {other_chat.status, other_user.status, dataset.status} == {"error"}
    assert "sql_query" in dataset.error and other_chat.error_class == "code"


def test_a_reply_carries_no_tasks() -> None:
    with pytest.raises(ValidationError):
        PlannerOutput.model_validate(
            {
                "intent": "statement",
                "kind": "reply",
                "goal": "g",
                "nextAction": "reply",
                "tasks": [{"ref": "t1", "kind": "web_search", "goal": "x", "inputArtifactIds": []}],
            }
        )


def _earlier_report(deps, request: RequestMessage) -> None:
    """An earlier request in the chat and its report, whose resume claim cites the saved copy
    and whose full text is saved as a deliverable."""
    earlier = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    _save_text(deps, "resume-copy", RESUME)
    _save_text(deps, "full-report", "# Report\nMissing: LangGraph, vector databases.")
    fields = {"chat_id": "c1", "user_id": "u1", "created_at": earlier, "updated_at": earlier}
    deps.repositories.messages.save(
        RequestMessage(
            message_id="r0",
            sender=Sender.USER,
            kind=MessageKind.REQUEST,
            content="Which skills on my resume match AI engineer jobs?",
            status=RequestStatus.COMPLETED,
            **fields,
        )
    )
    ref = EvidenceRef(
        artifact_id="resume-copy",
        locator=Locator(kind="section", value="result"),
        excerpt="Skills: Python, FastAPI, RAG, MCP.",
    )
    deps.repositories.messages.save(
        ReportMessage(
            message_id="p0",
            sender=Sender.ASSISTANT,
            kind=MessageKind.REPORT,
            content="Your resume matches RAG and MCP; LangGraph is missing.",
            request_message_id="r0",
            report=ReportBody(
                claims=[Claim(claim_id="k1", text="The resume lists RAG.", evidence_refs=[ref])],
                inputs_consulted=[],
                deliverables=[ArtifactRef(artifact_id="full-report", role="output")],
                uncertainties=[],
                coverage={},
            ),
            **fields,
        )
    )


def test_a_statement_is_answered_from_saved_files_without_research() -> None:
    reply_plan = {
        "intent": "statement",
        "kind": "reply",
        "goal": "Add LangGraph to the resume.",
        "constraints": [],
        "openQuestions": [],
        "replyBrief": "Draft the resume lines; read artifact resume-copy first.",
        "nextAction": "Reply with the draft.",
    }
    read = ToolCall(id="c1", name="read_artifact", arguments={"artifactId": "resume-copy"})
    script = {
        "plan": [ModelResponse(structured=reply_plan)],
        "reply": [
            ModelResponse(tool_calls=[read], stop_reason="tool_use"),
            ModelResponse(text="Noted. Add under Skills: LangGraph."),
        ],
    }
    deps = make_deps(ScriptedModel(script))
    seen: list[ModelRequest] = []
    deps.model.on_request = seen.append  # type: ignore[attr-defined]
    request = seed_chat_with_dataset(deps, chat_id="c1", user_id="u1", dataset_id="a2")
    _earlier_report(deps, request)
    _start(deps, request)

    out = build_research_workflow(deps, checkpointer=None).invoke(
        {"chat_id": "c1", "message_id": request.message_id},
        {"configurable": {"thread_id": request.message_id}},
    )

    assert out["status"] == "COMPLETED"
    assert [r.stage for r in seen] == ["plan", "reply", "reply"]
    assert not deps.repositories.tasks.list_by_request(request.message_id)
    # Both the planner and the reply see where the earlier work is saved.
    first_reply = seen[1].messages[0].content
    assert "full text: artifact full-report" in first_reply
    assert "The resume lists RAG. [artifacts: resume-copy]" in first_reply
    assert "read artifact resume-copy first" in first_reply
    # The read's result went back to the model, and the reply is the chat's answer.
    assert RESUME in seen[2].messages[-1].content
    replies = [
        m
        for m in deps.repositories.messages.list_by_chat("c1")
        if m.kind == MessageKind.TEXT and m.request_message_id == request.message_id
    ]
    assert [m.content for m in replies] == ["Noted. Add under Skills: LangGraph."]
    saved = deps.repositories.messages.get("c1", request.message_id)
    assert saved.status == RequestStatus.COMPLETED
    # The Deep Dive shows the reply's calls and the reply, not only the planner's call.
    trace = build_trace(
        TraceRecords(
            request=saved,
            usage={},
            tasks=[],
            calls=deps.repositories.model_calls.list_by_request(request.message_id),
            entries=[r for r in replies],
            transcripts={},
        )
    )
    assert [c["stage"] for c in trace["reply"]["calls"]] == ["reply", "reply"]
    assert trace["reply"]["messageId"] == replies[0].message_id
    assert [e["kind"] for e in trace["events"]] == [
        "planner_call",
        "reply_call",
        "reply_call",
        "reply",
    ]


def test_the_last_reply_call_is_offered_no_tool_so_it_must_answer() -> None:
    reply_plan = {
        "intent": "question",
        "kind": "reply",
        "goal": "g",
        "replyBrief": "b",
        "nextAction": "n",
    }
    read = ToolCall(id="c", name="read_artifact", arguments={"artifactId": "resume-copy"})
    reads = [ModelResponse(tool_calls=[read], stop_reason="tool_use") for _ in range(3)]
    script = {
        "plan": [ModelResponse(structured=reply_plan)],
        "reply": [*reads, ModelResponse(text="Answer.")],
    }
    deps = make_deps(ScriptedModel(script))
    seen: list[ModelRequest] = []
    deps.model.on_request = seen.append  # type: ignore[attr-defined]
    request = seed_chat_with_dataset(deps, chat_id="c1", user_id="u1", dataset_id="a2")
    _save_text(deps, "resume-copy", RESUME)
    _start(deps, request)

    out = build_research_workflow(deps, checkpointer=None).invoke(
        {"chat_id": "c1", "message_id": request.message_id},
        {"configurable": {"thread_id": request.message_id}},
    )

    assert out["status"] == "COMPLETED"
    assert [len(r.tools) for r in seen if r.stage == "reply"] == [1, 1, 1, 0]
