"""Print the LangGraph checkpoints of one request as readable JSON.

Usage (from backend/):
    uv run python scripts/show_checkpoints.py                 # list requests (thread ids)
    uv run python scripts/show_checkpoints.py <request_id>    # that request's checkpoints
    uv run python scripts/show_checkpoints.py <request_id> 2000   # longer values
    uv run python scripts/show_checkpoints.py --export        # decoded copy for a SQLite viewer

Reads the SQLite file the API checkpoints to (CONTEXTFORGE_CHECKPOINT_PATH). The
``checkpoint`` and ``value`` columns are serialized by LangGraph, which is why a SQLite viewer
shows them as blobs; this decodes them. ``checkpoints`` holds one row per saved step;
``writes`` holds each finished @task's return value, saved the moment the task finished, which
is what a resumed run replays instead of running the task again.
"""

import json
import sqlite3
import sys
from pathlib import Path

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from contextforge.core.settings import Settings

serde = JsonPlusSerializer()


def short(value: object, limit: int) -> str:
    text = json.dumps(value, default=str, ensure_ascii=False)
    return text if len(text) <= limit else f"{text[:limit]}... (+{len(text) - limit} chars)"


def list_threads(connection: sqlite3.Connection) -> None:
    rows = connection.execute(
        "select thread_id, count(*), max(checkpoint_id) from checkpoints "
        "group by thread_id order by max(checkpoint_id) desc"
    ).fetchall()
    print(f"{len(rows)} requests with checkpoints, newest first:")
    for thread_id, count, _ in rows:
        print(f"  {thread_id}  ({count} checkpoints)")


def show_thread(connection: sqlite3.Connection, thread_id: str, limit: int) -> None:
    print(f"=== checkpoints of {thread_id} (one per saved step) ===")
    for checkpoint_id, parent, kind, blob, metadata in connection.execute(
        "select checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata "
        "from checkpoints where thread_id = ? order by checkpoint_id",
        (thread_id,),
    ):
        checkpoint = serde.loads_typed((kind, blob))
        print(f"\ncheckpoint {checkpoint_id}  parent={parent}")
        print("  metadata:", short(json.loads(metadata), limit))
        print("  channel_values:", short(checkpoint.get("channel_values"), limit))

    print(f"\n=== writes of {thread_id} (each finished task's saved result) ===")
    for checkpoint_id, task_id, task_path, channel, kind, blob in connection.execute(
        "select checkpoint_id, task_id, task_path, channel, type, value from writes "
        "where thread_id = ? order by checkpoint_id, task_id, idx",
        (thread_id,),
    ):
        value = serde.loads_typed((kind, blob))
        print(f"\n[checkpoint ...{checkpoint_id[-8:]}] task {task_path or task_id} -> {channel}")
        print("  value:", short(value, limit))


def export_readable(connection: sqlite3.Connection, target: Path) -> None:
    """Write a copy with every value decoded to JSON text, for a SQLite viewer; rebuilt on each
    run, so it is a snapshot, never the live store."""
    target.unlink(missing_ok=True)
    out = sqlite3.connect(target)
    out.executescript(
        "create table checkpoints (thread_id text, checkpoint_id text, parent_checkpoint_id"
        " text, step integer, source text, channel_values text);"
        "create table writes (thread_id text, checkpoint_id text, task_path text,"
        " channel text, task text, status text, value text);"
    )
    for thread_id, checkpoint_id, parent, kind, blob, metadata in connection.execute(
        "select thread_id, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata "
        "from checkpoints order by thread_id, checkpoint_id"
    ):
        meta = json.loads(metadata)
        values = serde.loads_typed((kind, blob)).get("channel_values")
        out.execute(
            "insert into checkpoints values (?, ?, ?, ?, ?, ?)",
            (
                thread_id,
                checkpoint_id,
                parent,
                meta.get("step"),
                meta.get("source"),
                json.dumps(values, default=str, ensure_ascii=False, indent=2),
            ),
        )
    for thread_id, checkpoint_id, task_path, channel, kind, blob in connection.execute(
        "select thread_id, checkpoint_id, task_path, channel, type, value from writes "
        "order by thread_id, checkpoint_id, task_id, idx"
    ):
        value = serde.loads_typed((kind, blob))
        named = isinstance(value, dict)
        out.execute(
            "insert into writes values (?, ?, ?, ?, ?, ?, ?)",
            (
                thread_id,
                checkpoint_id,
                task_path,
                channel,
                value.get("task_id") if named else None,
                value.get("status") if named else None,
                json.dumps(value, default=str, ensure_ascii=False, indent=2),
            ),
        )
    out.commit()
    out.close()
    print(f"Wrote {target}; open it in DB Browser for SQLite.")


def main() -> None:
    path = Settings().checkpoint_path
    if not path.exists():
        sys.exit(f"No checkpoint file at {path}; run a request first.")
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    if sys.argv[1:2] == ["--export"]:
        export_readable(connection, path.with_name("checkpoints_readable.sqlite"))
    elif len(sys.argv) < 2:
        list_threads(connection)
    else:
        show_thread(connection, sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 400)


if __name__ == "__main__":
    main()
