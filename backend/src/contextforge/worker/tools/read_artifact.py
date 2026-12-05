"""``read_artifact``: read back a file this chat already saved, from the blob store (S3).

Every tool result, connected-app file and long report is saved as an Artifact of its chat. A
follow-up that needs one again (the full earlier report, the resume read from Drive, a page
already fetched) reads the saved copy here instead of calling the app or the web again: no
web budget, no provider call. The copy is as of when it was saved; the result says when.
"""

import json
from typing import Any

from contextforge.core.entities.artifact import ArtifactKind, ArtifactStatus
from contextforge.core.llm.base import ToolSpec
from contextforge.core.repositories.base import ArtifactRepository
from contextforge.core.storage import BlobStore
from contextforge.core.tools.base import ToolContext, ToolPermission, ToolResult

# Saved text the tool returns; anything else (a dataset, a PDF, an image) is refused.
_TEXT_TYPES = ("text/", "application/json", "application/x-ndjson")


class ReadArtifactTool:
    spec = ToolSpec(
        name="read_artifact",
        description=(
            "Read a file this chat already saved: an earlier report's full text, a connected "
            "app's file (such as a resume read from Google Drive), or a web page already read. "
            "Pass an artifactId shown in the prior context. Returns a JSON header (name, "
            "savedAt, chars, offset, truncated) and the text; when truncated, call again with "
            "the next offset. Datasets are read with sql_query instead."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "artifactId": {"type": "string", "description": "The saved file's id."},
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Character to start from; 0 for the start.",
                },
            },
            "required": ["artifactId"],
            "additionalProperties": False,
        },
    )
    permission: ToolPermission = "READ"

    def __init__(self, artifacts: ArtifactRepository, blobs: BlobStore, max_chars: int) -> None:
        self._artifacts = artifacts
        self._blobs = blobs
        self._max_chars = max_chars

    def run(self, arguments: dict[str, Any], tool_context: ToolContext) -> ToolResult:
        artifact_id = str(arguments.get("artifactId", ""))
        offset = arguments.get("offset") or 0
        if not isinstance(offset, int) or offset < 0:
            return _refused("offset must be a whole number of characters, 0 or more")
        # Scoped by chat and owner: an id from another chat or user reads as not found.
        artifact = self._artifacts.get(tool_context.chat_id, artifact_id)
        if artifact is None or artifact.user_id != tool_context.user_id:
            return _refused(f"no saved file {artifact_id!r} in this chat")
        if artifact.status != ArtifactStatus.AVAILABLE:
            return _refused(f"{artifact_id} is {artifact.status.value.lower()}, not readable")
        if artifact.kind == ArtifactKind.DATASET:
            return _refused(f"{artifact_id} is a dataset; query it with sql_query")
        if not artifact.media_type.startswith(_TEXT_TYPES):
            return _refused(f"{artifact_id} is {artifact.media_type}, not text")
        text = self._blobs.get(artifact.storage_ref).decode("utf-8", errors="replace")
        part = text[offset : offset + self._max_chars]
        header = {
            "artifactId": artifact_id,
            "name": artifact.name,
            "savedAt": artifact.created_at,
            "chars": len(text),
            "offset": offset,
            "truncated": offset + len(part) < len(text),
        }
        return ToolResult(text=f"{json.dumps(header)}\n{part}", artifact_ids=[artifact_id])


def _refused(reason: str) -> ToolResult:
    """A refusal the model can act on: its arguments were wrong, not the system."""
    return ToolResult(status="error", error=reason, error_class="code")
