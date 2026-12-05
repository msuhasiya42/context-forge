from contextforge.core.entities.message import Claim, ReportBody, ReportConclusion
from contextforge.core.llm.base import ModelResponse
from contextforge.core.llm.scripted import ScriptedModel
from contextforge.core.settings import Settings
from contextforge.core.values import EvidenceRef
from contextforge.worker.stages.review import (
    review_summary_and_conclusions,
    validate_research_findings,
)
from contextforge.worker.stages.summary import unsupported_terms
from tests.helpers import create_initial_request_state, make_deps, seed_chat_with_dataset
from tests.test_web_research import _ctx, _fetcher, _page, _web


def _research(answer: dict):
    worker_dependencies = make_deps(
        ScriptedModel({"cite": [ModelResponse(structured=answer)]}),
        settings=Settings(_env_file=None, model_backend="scripted", model_retries=0),
    )
    request = seed_chat_with_dataset(
        worker_dependencies, chat_id="c1", user_id="u1", dataset_id="a2"
    )
    request_state = create_initial_request_state(request)
    text = "On the top-20 benchmark, retrieval failures fell by 67%, not hallucinations."
    tool = _fetcher(
        _web(lambda _: _page(f"<p>{text}</p>")), worker_dependencies, "https://example.org/report"
    )
    result = tool.run({"url": "https://example.org/report"}, _ctx())
    ref = {
        "artifact_id": result.artifact_ids[0],
        "locator": {"kind": "url", "value": "https://example.org/report"},
        "excerpt": text,
    }
    request_state["facts"] = [
        {"text": "Retrieval failures fell by 67% on a top-20 benchmark.", "evidence_refs": [ref]},
        {"text": "Hallucinations fell by 67%.", "evidence_refs": [ref]},
    ]
    return worker_dependencies, request_state


def test_a_real_quote_cannot_launder_an_unsupported_inference() -> None:
    worker_dependencies, request_state = _research(
        {
            "reviews": [
                {"id": "0", "verdict": "supported", "reason": "Correct metric and scope."},
                {
                    "id": "1",
                    "verdict": "unsupported",
                    "reason": "Retrieval failures are not hallucinations.",
                },
            ]
        }
    )
    checked = validate_research_findings(request_state, worker_dependencies)
    assert checked["facts"] == request_state["facts"][:1]
    assert any("hallucinations" in line.lower() for line in checked["uncertainties"])
    [call] = worker_dependencies.repositories.model_calls.list_by_request(
        request_state["request_message_id"]
    )
    assert call.stage == "cite"
    assert checked["review"]["supported"] == 1


def test_missing_and_duplicate_verdicts_fail_closed_and_numeric_scope_is_checked() -> None:
    worker_dependencies, request_state = _research(
        {
            "reviews": [
                {"id": "0", "verdict": "supported", "reason": "yes"},
                {"id": "0", "verdict": "supported", "reason": "duplicate"},
            ]
        }
    )
    checked = validate_research_findings(request_state, worker_dependencies)
    assert checked["facts"] == []
    assert checked["review"]["withheld"] == 2
    request_state["facts"] = [
        {**request_state["facts"][0], "text": "Retrieval failures fell by 95%."}
    ]
    checked = validate_research_findings(request_state, worker_dependencies)
    assert checked["facts"] == []
    assert any("95" in line for line in checked["uncertainties"])


def test_summary_and_assessment_cannot_change_the_meaning_of_valid_findings() -> None:
    worker_dependencies, request_state = _research(
        {
            "reviews": [
                {"id": "summary", "verdict": "unsupported", "reason": "Wrong metric."},
                {"id": "conclusion-0", "verdict": "unsupported", "reason": "Not established."},
            ]
        }
    )
    fact = request_state["facts"][0]
    body = ReportBody(
        claims=[
            Claim(
                claim_id="f1",
                text=fact["text"],
                evidence_refs=[EvidenceRef.model_validate(r) for r in fact["evidence_refs"]],
            )
        ],
        conclusions=[
            ReportConclusion(
                text="All hallucinations are eliminated.", based_on=["f1"], confidence="high"
            )
        ],
        inputs_consulted=[],
        uncertainties=[],
        coverage={},
    )
    summary = "The 67% improvement proves hallucinations fell."
    assert unsupported_terms(summary, [fact["text"]]) == []  # The old lexical guard passes.
    reviewed, summary_held = review_summary_and_conclusions(
        request_state, body, summary, worker_dependencies
    )
    assert not summary_held and reviewed.conclusions == []
    assert reviewed.uncertainties and body.conclusions  # Input is not rewritten in place.


def test_the_summary_is_reviewed_with_the_parts_it_says_were_not_answered() -> None:
    """Live, 13 Nov 2026: the summary prompt says to name unanswered parts, but the review saw
    only the claims, so an honest "X was not answered" made the whole summary unsupported."""
    import json as _json

    from contextforge.core.entities.message import ReportBody
    from contextforge.core.llm.base import ModelRequest, ModelResponse
    from contextforge.worker.stages.review import review_summary_and_conclusions

    sent: list[ModelRequest] = []

    class Reviewer:
        def invoke(self, request: ModelRequest) -> ModelResponse:
            sent.append(request)
            reviews = [{"id": "summary", "verdict": "supported", "reason": "listed"}]
            return ModelResponse(structured={"reviews": reviews})

    deps = make_deps(Reviewer())
    state = {"request_message_id": "r1", "memory": {"version": "1"}, "chat_id": "c1", "goal": "x"}
    body = ReportBody(claims=[], inputs_consulted=[], uncertainties=[], coverage={})
    _, held = review_summary_and_conclusions(
        state, body, "The signatories were not answered.", deps, ["Not answered: Signatories"]
    )

    statements = _json.loads(sent[0].messages[0].content)["statements"]
    assert held and {"text": "Not answered: Signatories"} in statements[0]["evidence"]


def test_the_active_prompts_render_their_limits_with_no_placeholder_left() -> None:
    from contextforge.core.context.prompts import load_prompt, prompt_version
    from contextforge.core.entities.model_call import Stage
    from contextforge.core.entities.task import MAX_CONCLUSIONS_PER_RESULT, MAX_FACTS_PER_RESULT
    from contextforge.worker.stages import research_report as draft

    report = load_prompt(
        prompt_version(Stage.REPORT),
        max_sections=draft.MAX_SECTIONS,
        max_paragraphs=draft.MAX_PARAGRAPHS,
        max_section_paragraphs=draft.MAX_SECTION_PARAGRAPHS,
        max_heading_chars=draft.MAX_HEADING_CHARS,
        max_paragraph_chars=draft.MAX_PARAGRAPH_CHARS,
        max_paragraph_claims=draft.MAX_PARAGRAPH_CLAIMS,
    )
    execute = load_prompt(
        prompt_version(Stage.EXECUTE),
        max_facts=MAX_FACTS_PER_RESULT,
        max_conclusions=MAX_CONCLUSIONS_PER_RESULT,
    )
    assert "{max_" not in report and "{max_" not in execute
    assert f"under {draft.MAX_PARAGRAPH_CHARS} characters" in " ".join(report.split())
    assert f"at most {MAX_FACTS_PER_RESULT} facts" in " ".join(execute.split())
    for stage in (Stage.EXECUTE, Stage.CITE, Stage.REPORT):  # the old test topic is gone
        assert "hallucination" not in load_prompt(prompt_version(stage))


def test_numbers_from_the_request_do_not_withhold_a_statement_but_unsourced_ones_do() -> None:
    """Live, 5 Dec 2026: "In 2026, ..." claims were withheld because the year the user asked
    about was not in the page quoted. Numbers from the request now go to the support review;
    a number in neither the evidence nor the request is still unsupported without a call."""
    import json as _json

    from contextforge.core.llm.base import ModelRequest, ModelResponse
    from contextforge.worker.stages.review import review_statement_support

    sent: list[ModelRequest] = []

    class Reviewer:
        def invoke(self, request: ModelRequest) -> ModelResponse:
            sent.append(request)
            reviews = [{"id": "year", "verdict": "supported", "reason": "quoted"}]
            return ModelResponse(structured={"reviews": reviews})

    state = {
        "request_message_id": "r1",
        "memory": {"version": "1"},
        "chat_id": "c1",
        "goal": "Which AI engineering skills are employers asking for in 2026?",
        "period": {"start": "2026-01-01", "end": "2026-12-31"},
    }
    evidence = [{"quote": "Employers list LangGraph and evals among required skills."}]
    packets = [
        {"id": "year", "text": "In 2026, employers ask for LangGraph.", "evidence": evidence},
        {"id": "made-up", "text": "73% of employers ask for LangGraph.", "evidence": evidence},
    ]
    verdicts = review_statement_support(state, packets, make_deps(Reviewer()))

    assert verdicts["year"].verdict == "supported"
    assert verdicts["made-up"].verdict == "unsupported"
    assert verdicts["made-up"].reason == "Numbers absent from the cited evidence: 73"
    [request] = sent
    reviewed = _json.loads(request.messages[0].content)["statements"]
    assert [s["id"] for s in reviewed] == ["year"]
