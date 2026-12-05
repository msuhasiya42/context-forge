"""Stage prompts loaded from ``prompts/`` and the versions recorded on each ModelCall.

Each stage keeps its prompts, every version, in a folder of its own: ``prompts/plan/plan.9.md``,
``prompts/lead/lead_review.2.md``, ``prompts/judge/judge_claims.1.md``. The folder is the name
up to its first ``.`` or ``_``. The rules every role shares are ``prompts/shared/``.
"""

import re
from pathlib import Path

from contextforge.core.entities.model_call import Stage

# Resolved from this file (src/contextforge/core/context/), not the CWD, so prompts load
# wherever the process is started.
PROMPTS_DIR = Path(__file__).resolve().parents[4] / "prompts"

# Version of prompts/shared/agent-memory.md; bump it with any edit to that file.
MEMORY_VERSION = "4"

# The stage prompt file each stage uses; its name is the version written to context_version.
_STAGE_PROMPTS: dict[Stage, str] = {
    Stage.PLAN: "plan.10",
    Stage.EXECUTE: "execute.14",
    Stage.COMPRESS: "compress.2",
    Stage.SUMMARY: "summary.2",
    Stage.CITE: "cite.2",
    Stage.REPORT: "report.2",
    Stage.LEAD: "lead_review.2",
    Stage.REPLY: "reply.1",
}


# A leading HTML comment is a note for maintainers (an attribution), never sent to a model.
_LEADING_COMMENT = re.compile(r"\A\s*<!--.*?-->\s*", re.DOTALL)


def prompt_path(name: str) -> Path:
    """The file of prompt ``name`` (a version id such as ``plan.9``, or ``agent-memory``)."""
    if name == "agent-memory":
        return PROMPTS_DIR / "shared" / "agent-memory.md"
    folder = re.split(r"[._]", name, maxsplit=1)[0]
    return PROMPTS_DIR / folder / f"{name}.md"


def load_prompt(name: str, **values: int | str) -> str:
    """Return prompt ``name`` (``prompt_path``) without its leading comment or trailing
    whitespace, each ``{key}`` of ``values`` replaced, so a limit the prompt states is the
    configured one."""
    text = prompt_path(name).read_text(encoding="utf-8").rstrip()
    text = _LEADING_COMMENT.sub("", text)
    for key, value in values.items():
        text = text.replace(f"{{{key}}}", str(value))
    return text


def prompt_version(stage: Stage) -> str:
    """The prompt version for ``stage``, or ``"none"`` for stages without a prompt file."""
    return _STAGE_PROMPTS.get(stage, "none")
