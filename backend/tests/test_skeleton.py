import dataclasses
from pathlib import Path

import pytest
import yaml

from contextforge.core.context.budgets import load_budgets
from contextforge.core.llm.recording import price_row


def test_package_imports() -> None:
    import contextforge  # noqa: F401


def test_every_prompt_is_in_its_stage_folder_and_loads_by_its_id() -> None:
    from contextforge.core.context.prompts import (
        _STAGE_PROMPTS,
        PROMPTS_DIR,
        load_prompt,
        prompt_path,
    )

    files = sorted(PROMPTS_DIR.rglob("*.md"))
    assert not [f for f in files if f.parent == PROMPTS_DIR]  # nothing loose at the top
    for file in files:
        assert prompt_path(file.stem) == file  # e.g. lead_review.2 -> prompts/lead/
    for name in ["agent-memory", *_STAGE_PROMPTS.values()]:
        assert load_prompt(name)


def test_budgets_yaml_has_spec_values() -> None:
    b = yaml.safe_load(Path("config/budgets.yaml").read_text())
    assert b == {
        "capInputTokens": 40000,
        "responseAllowanceTokens": 4000,
        "marginFraction": 0.10,
        "keepLastMessages": 6,
        "toolResultRowCap": 50,
        "factsCap": 30,
        "callBudget": 50,
        "refusedCallBudget": 30,
        "webToolCallBudget": 50,
        "tasksInFlight": 5,
        "toolCallsPerTask": 6,
        "taskRetries": 1,
        "noProgressTurns": 3,
        "columnCap": 20,
        "cellCharCap": 200,
        "researchRounds": 3,
        "tasksPerRound": 5,
        "tasksPerRequest": 12,
    }


def test_models_yaml_covers_every_stage() -> None:
    m = yaml.safe_load(Path("config/models.yaml").read_text())
    assert set(m["stages"]) >= {"plan", "execute", "cite", "compress"}
    # every stage model is priced, so each call's cost is computed from its usage
    assert all(price_row(m["prices"], v["model"]) for v in m["stages"].values())


def test_models_yaml_has_price_version() -> None:
    m = yaml.safe_load(Path("config/models.yaml").read_text())
    assert m["priceVersion"] == "2026-12-05"


@pytest.mark.parametrize("key", ["research_rounds", "tasks_per_round", "tasks_per_request"])
def test_round_limits_must_be_at_least_one(key) -> None:
    with pytest.raises(ValueError, match="must be at least 1"):
        dataclasses.replace(load_budgets(), **{key: 0})


def test_refused_call_budget_may_be_zero_but_not_negative() -> None:
    assert dataclasses.replace(load_budgets(), refused_call_budget=0).refused_call_budget == 0
    with pytest.raises(ValueError, match="refusedCallBudget must be at least 0"):
        dataclasses.replace(load_budgets(), refused_call_budget=-1)
