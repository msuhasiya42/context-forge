"""ModelClient decorator that records one ModelCall per provider call."""

import hashlib
import json
from collections.abc import Callable, Mapping

from contextforge.core.context.prompts import prompt_version
from contextforge.core.entities.model_call import CallMetadata, ModelCall, Outcome
from contextforge.core.ids import new_ulid, now_iso_ms
from contextforge.core.llm.base import ModelClient, ModelRequest, ModelResponse, ToolSpec
from contextforge.core.llm.errors import (
    ModelAccessDenied,
    ModelError,
    ModelOverloaded,
    ModelRequestInvalid,
    ModelThrottled,
    ModelTimeout,
    ModelUnreachable,
)
from contextforge.core.llm.transcript import TranscriptWriter, transcript
from contextforge.core.repositories.base import ModelCallRepository
from contextforge.core.values import Usage

# config/models.yaml prices: model id -> price kind (inputPerMTok, ...) -> USD per million tokens.
PriceTable = Mapping[str, Mapping[str, float]]
# The usage of a call that never reached the provider: known, and zero.
_NOT_SENT = Usage(input_tokens=0, output_tokens=0)
# Failures the provider raises before it generates anything: no connection was made, the call
# was throttled (429) or refused as overloaded (503), the account may not invoke the model, or
# the request itself was refused as invalid (HTTP 400: live 13 Nov 2026, charged the reserve
# while Google billed nothing).
# Such an attempt used no tokens, so a fallback that follows it does not leave a reserve charged
# behind, and it does not count toward the request's call budget (``refused_before_generation``).
_NEVER_GENERATED = (
    ModelUnreachable,
    ModelOverloaded,
    ModelThrottled,
    ModelAccessDenied,
    ModelRequestInvalid,
)


def price_row(prices: PriceTable, model: str) -> Mapping[str, float] | None:
    """The prices of ``model``. A geo inference-profile id ``<geo>.<model id>`` (for example
    ``apac.amazon.nova-pro-v1:0``) is billed at its model's row."""
    return prices.get(model) or prices.get(model.partition(".")[2])


def cost_usd(prices: PriceTable, model: str, usage: Usage | None) -> float | None:
    """What ``usage`` costs at ``model``'s prices; None when the usage is unknown or the model has
    no price. Cache writes without a price of their own are charged as input; thinking tokens,
    which providers bill as output, at the output price."""
    row = price_row(prices, model)
    if usage is None or row is None:
        return None
    per_million = (
        usage.input_tokens * row["inputPerMTok"]
        + (usage.output_tokens + (usage.thinking_tokens or 0)) * row["outputPerMTok"]
        + (usage.cache_read_tokens or 0) * row["cacheReadPerMTok"]
        + (usage.cache_write_tokens or 0) * row.get("cacheWritePerMTok", row["inputPerMTok"])
    )
    return per_million / 1_000_000


def refused_before_generation(call: ModelCall) -> bool:
    """Whether ``call`` is an attempt the provider refused before generating: recorded as an
    error with zero usage, which only a ``_NEVER_GENERATED`` failure is."""
    return call.outcome == Outcome.ERROR and call.usage == _NOT_SENT


def is_free(prices: PriceTable, model: str) -> bool:
    """Whether ``model`` has a price row and every price in it is zero (a free tier)."""
    row = price_row(prices, model)
    return row is not None and not any(row.values())


def worst_case_usd(prices: PriceTable, request: ModelRequest, input_tokens: int) -> float | None:
    """The most ``request`` can cost: ``input_tokens`` (the context cap) in and its
    ``max_tokens`` out at its model's prices; None when the model has no price."""
    usage = Usage(input_tokens=input_tokens, output_tokens=request.max_tokens)
    return cost_usd(prices, request.model, usage)


def tool_set_hash(tools: list[ToolSpec]) -> str | None:
    """sha256 of the canonical JSON of the specs sorted by name; None when no tools were sent.

    Sorting makes the hash name the tool set, not the order the caller listed it in.
    """
    if not tools:
        return None
    tool_definitions = [
        spec.model_dump(by_alias=True) for spec in sorted(tools, key=lambda s: s.name)
    ]
    canonical = json.dumps(
        tool_definitions, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class RecordingModelClient:
    """Wraps a ``ModelClient`` for one request and saves a ModelCall for every call it makes.

    A failed call is saved with outcome ERROR (TIMEOUT for a timeout) and the exception
    re-raised. A replayed response is not a provider call, so it is returned without a record.

    ``estimated_cost_usd`` is priced from the reported usage and ``prices``, so it can be
    recomputed later; a call whose usage is unknown (a timeout, an error) or whose model has no
    price is charged ``unknown_cost_usd``, since unknown is never zero for a paid model. A
    zero-priced model costs nothing whatever its usage. A call the provider refused before
    generating (unreachable, overloaded, throttled, access denied) used no tokens, so it is charged
    nothing.
    ``model`` is recorded as ``<provider>/<model id>`` (spec 3.5); ``provider`` is a name or,
    for a client over several providers, a function of the model id. With ``transcripts``, each
    record also gets its call's transcript (the exact request and the response or error).
    """

    def __init__(
        self,
        inner: ModelClient,
        model_calls: ModelCallRepository,
        *,
        request_message_id: str,
        memory_version: str,
        price_version: str,
        prices: PriceTable | None = None,
        unknown_cost_usd: float | None = None,
        provider: str | Callable[[str], str] = "bedrock",
        transcripts: TranscriptWriter | None = None,
    ) -> None:
        self._inner = inner
        self._model_calls = model_calls
        self._request_message_id = request_message_id
        self._memory_version = memory_version
        self._price_version = price_version
        self._prices: PriceTable = prices or {}
        self._unknown_cost_usd = unknown_cost_usd
        self._provider = provider
        self._transcripts = transcripts

    def invoke(self, request: ModelRequest) -> ModelResponse:
        # Id and start time are taken before the call so records sort by when calls began.
        request = request.model_copy(update={"request_message_id": self._request_message_id})
        model_call_id = new_ulid()
        started_at = now_iso_ms()
        try:
            response = self._inner.invoke(request)
        except Exception as exc:
            self._model_calls.save(
                self._record(
                    request,
                    model_call_id,
                    started_at,
                    outcome=Outcome.TIMEOUT if isinstance(exc, ModelTimeout) else Outcome.ERROR,
                    usage=_NOT_SENT if isinstance(exc, _NEVER_GENERATED) else None,
                    failure_reason=str(exc),
                    langsmith_run_id=exc.langsmith_run_id if isinstance(exc, ModelError) else None,
                )
            )
            raise
        if response.replayed:
            return response
        self._model_calls.save(
            self._record(
                request,
                model_call_id,
                started_at,
                outcome=Outcome.COMPLETED,
                usage=response.usage,
                response=response,
                langsmith_run_id=response.langsmith_run_id,
            )
        )
        return response.model_copy(update={"model_call_id": model_call_id})

    def _record(
        self,
        request: ModelRequest,
        model_call_id: str,
        started_at: str,
        *,
        outcome: Outcome,
        usage: Usage | None,
        response: ModelResponse | None = None,
        failure_reason: str | None = None,
        langsmith_run_id: str | None = None,
    ) -> ModelCall:
        # Taken first, so the latency never includes the transcript write.
        ended_at = None if outcome == Outcome.TIMEOUT else now_iso_ms()
        context_version = f"mem:{self._memory_version}|prompt:{prompt_version(request.stage)}"
        # A call never sent costs nothing, whether or not its model has a price; nor does any
        # call to a free model, so unknown usage there is not charged the reserve.
        if usage is _NOT_SENT or is_free(self._prices, request.model):
            cost: float | None = 0.0
        else:
            cost = cost_usd(self._prices, request.model, usage)
        provider = self._provider
        if not isinstance(provider, str):
            provider = provider(request.model)
        model = f"{provider}/{request.model}"
        return ModelCall(
            model_call_id=model_call_id,
            request_message_id=self._request_message_id,
            task_id=request.task_id,
            stage=request.stage,
            model=model,
            context_version=context_version,
            usage=usage,
            price_version=self._price_version,
            estimated_cost_usd=cost if cost is not None else self._unknown_cost_usd,
            stop_reason=response.stop_reason if response is not None else None,
            tool_set_hash=tool_set_hash(request.tools),
            langsmith_run_id=langsmith_run_id,
            transcript_ref=self._transcript(
                request, model_call_id, model, response=response, error=failure_reason
            ),
            outcome=outcome,
            failure_reason=failure_reason,
            metadata=_metadata(request, response),
            started_at=started_at,
            ended_at=ended_at,
        )

    def _transcript(
        self,
        request: ModelRequest,
        model_call_id: str,
        model: str,
        *,
        response: ModelResponse | None,
        error: str | None,
    ) -> str | None:
        """Store the call's transcript; its ref, or None when transcripts are off."""
        if self._transcripts is None:
            return None
        record = transcript(request, model, response=response, error=error)
        return self._transcripts.write(self._request_message_id, model_call_id, record)


def _metadata(request: ModelRequest, response: ModelResponse | None) -> CallMetadata:
    """What the adapter reported about the answer, and the stage's model when a fallback
    served the call in its place."""
    metadata = dict(response.metadata) if response is not None else {}
    if request.requested_model is not None:
        metadata["requested_model"] = request.requested_model
    return metadata
