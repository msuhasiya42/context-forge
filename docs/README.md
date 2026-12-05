# ContextForge docs

Start with **[status/progress.md](status/progress.md)** for where things stand, then the latest
handoff in [status/handoffs/](status/handoffs/).

| Folder | What lives there | Start with |
|---|---|---|
| [design/](design/) | What the system is and why: architecture, data model, decisions log, milestone plan | [system-design.md](design/system-design.md) |
| [design/specs/](design/specs/) | One short design per feature, written before it is built (`YYYY-MM-DD-<topic>-design.md`) | newest file |
| [status/](status/) | Living status and session log; one handoff per working session (`handoffs/YYYY-MM-DD-<topic>.md`) | [progress.md](status/progress.md) |
| [guides/](guides/) | How to read, run and test the code | [learning-the-code.md](guides/learning-the-code.md) |
| [evals/](evals/) | How to run the benchmarks, their queries and reference reports | [web-research-running.md](evals/web-research-running.md) |
| [talks/](talks/) | Presentation material built from this project, not project docs | [agentic-ai-deep-down/](talks/agentic-ai-deep-down/README.md) |

## Where a new document goes

- A feature design → `design/specs/`.
- End of a working session → append to `status/progress.md`; a handoff only when someone else
  (or another tool) picks the work up → `status/handoffs/`.
- A decision → the decisions log in `design/system-design.md`.
- Superseded documents are deleted, not archived; git history keeps them.
