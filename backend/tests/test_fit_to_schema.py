"""Model answers fitted to their schema: the slips seen live on 13 Nov 2026 no longer fail a
whole answer, and real schema breaks still do."""

import pytest
from pydantic import ValidationError

from contextforge.core.entities.task import MAX_FACTS_PER_RESULT, Task
from contextforge.core.llm.base import ModelResponse
from contextforge.core.llm.fit import fit_to_schema
from contextforge.worker.stages.execute import _parse_result
from contextforge.worker.stages.review import SupportReview

REF = {"artifactId": "A1", "locator": {"kind": "url", "value": "https://x.eu"}, "excerpt": "q"}


def _fact(i: int) -> dict:
    return {"text": f"fact {i}", "evidenceRefs": [REF]}


def test_ungrounded_facts_are_dropped_before_the_cap_so_grounded_ones_keep_their_places():
    """Code review, 13 Nov 2026: capping first let ungrounded facts take the places of grounded
    ones. 15 facts, #2, #5 and #7 citing nothing the task read: the 12 grounded ones are kept,
    and a conclusion resting on facts past the old cut point survives, remapped."""
    task = Task(
        task_id="t1",
        request_message_id="r1",
        kind="web_search",
        goal="g",
        input_artifact_ids=["A1"],
        status="RUNNING",
        attempt=1,
        created_at="2026-11-13T00:00:00Z",
        updated_at="2026-11-13T00:00:00Z",
    )
    facts = [_fact(i) for i in range(MAX_FACTS_PER_RESULT + 3)]
    for i in (2, 5, 7):
        facts[i]["evidenceRefs"] = [{**REF, "artifactId": "never-read"}]
    answer = {
        "summary": "s",
        "facts": facts,
        "conclusions": [{"text": "c", "supportingFacts": [13, 14], "staged": True}],
        "sessionId": "abc",
    }

    result = _parse_result(ModelResponse(structured=answer), task, [])

    kept = [i for i in range(MAX_FACTS_PER_RESULT + 3) if i not in (2, 5, 7)]
    assert [f.text for f in result.facts] == [f"fact {i}" for i in kept]
    assert result.conclusions[0].supporting_facts == [10, 11]


def test_support_review_reason_that_thinks_out_loud_is_cut_not_rejected():
    answer = {
        "reviews": [
            {"id": "0", "verdict": "unsupported", "reason": "wait, let's check " * 60},
            {"id": "1", "verdict": "supported", "reason": "quoted"},
        ]
    }

    fitted, fixes = fit_to_schema(SupportReview, answer)
    review = SupportReview.model_validate(fitted)

    assert [r.verdict for r in review.reviews] == ["unsupported", "supported"]
    assert len(review.reviews[0].reason) == 500
    assert fixes == ["cut reviews.0.reason to 500 characters"]


def test_real_schema_breaks_are_left_for_validation():
    fitted, fixes = fit_to_schema(SupportReview, {"reviews": [{"id": "0", "verdict": "maybe"}]})

    assert fixes == []
    with pytest.raises(ValidationError):
        SupportReview.model_validate(fitted)


def test_report_text_a_user_reads_is_never_cut_so_the_draft_falls_back():
    from contextforge.worker.stages.research_report import ResearchDraft

    paragraph = {"text": "Meta refused to sign because " + "x" * 1700, "claimIds": ["c1"]}
    answer = {"sections": [{"heading": "Signatories", "paragraphs": [paragraph]}], "note": 1}

    fitted, fixes = fit_to_schema(ResearchDraft, answer)

    assert fixes == ["dropped unknown field note"]
    assert fitted["sections"][0]["paragraphs"][0]["text"] == paragraph["text"]
    with pytest.raises(ValidationError):
        ResearchDraft.model_validate(fitted)


def test_plan_and_lead_answers_with_invented_fields_are_read_too():
    """The planner and the lead read their answers through the same door as the other
    stages: an extra field Gemini adds no longer fails a plan or a review."""
    from contextforge.core.llm.fit import read_answer
    from contextforge.worker.planner import LeadDecision, PlannerOutput

    decision = read_answer(
        LeadDecision,
        {"action": "complete_task", "reason": "enough", "sessionId": "abc"},
        "lead decision",
    )
    question = read_answer(
        PlannerOutput,
        {
            "kind": "clarification",
            "goal": "g",
            "question": "Which year?",
            "nextAction": "Ask.",
            "staged": True,
        },
        "plan",
    )

    assert decision.action == "complete_task" and decision.reason == "enough"
    assert question.question == "Which year?"
