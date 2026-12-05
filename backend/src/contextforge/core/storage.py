"""Blob storage boundary: the only place, with ``core/repositories``, that builds storage refs."""

from typing import Protocol

MEMORY_SCHEME = "mem://"


def dataset_key(chat_id: str, artifact_id: str) -> str:
    """Blob key of a dataset Artifact: the CSV its rows are queried from."""
    return f"chats/{chat_id}/datasets/{artifact_id}.csv"


def deliverable_key(chat_id: str, artifact_id: str) -> str:
    """Blob key of a deliverable Artifact (a long report as markdown). Outside the raw_result
    and connector_result prefixes, so their lifecycle rules never expire it."""
    return f"chats/{chat_id}/deliverables/{artifact_id}.md"


def raw_result_key(chat_id: str, artifact_id: str) -> str:
    """Blob key of a raw_result Artifact from a public or uploaded source: the full tool result
    rows as JSON lines. The bucket expires the prefix after 7 days (config/aws)."""
    return f"raw_result/{chat_id}/{artifact_id}.jsonl"


def connector_result_key(chat_id: str, artifact_id: str) -> str:
    """Blob key of a raw_result Artifact read from a user's connected app (their own files),
    under its own prefix so the bucket expires it after 1 day (config/aws). The Artifact record
    stays; a citation check after expiry finds the bytes gone, as for any expired result."""
    return f"connector_result/{chat_id}/{artifact_id}.txt"


def transcript_key(request_message_id: str, model_call_id: str) -> str:
    """Blob key of one ModelCall's transcript (the prompt it sent and the answer it got), under
    its request as the ModelCall itself is (``REQ#<id>`` / ``CALL#<id>``)."""
    return f"transcripts/{request_message_id}/{model_call_id}.json"


class BlobStore(Protocol):
    def put(self, key: str, data: bytes) -> str:
        """Store ``data`` under ``key`` (overwriting) and return its ``storage_ref``."""
        ...

    def get(self, ref: str) -> bytes:
        """Return the bytes behind a ``storage_ref`` returned by ``put``."""
        ...


class MemoryBlobStore:
    """Process-local BlobStore; refs look like ``mem://<key>``."""

    def __init__(self) -> None:
        self._blobs: dict[str, bytes] = {}

    def put(self, key: str, data: bytes) -> str:
        self._blobs[key] = data
        return f"{MEMORY_SCHEME}{key}"

    def get(self, ref: str) -> bytes:
        if not ref.startswith(MEMORY_SCHEME):
            raise ValueError(f"not a memory blob ref: {ref!r}")
        key = ref.removeprefix(MEMORY_SCHEME)
        try:
            return self._blobs[key]
        except KeyError:
            raise LookupError(f"no blob stored at {ref!r}") from None
