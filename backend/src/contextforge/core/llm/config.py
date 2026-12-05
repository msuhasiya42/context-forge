"""Model configuration (config/models.yaml): the models, effort and token cap per stage."""

from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import field_validator

from contextforge.core.entities import Entity

# Every stage runs on Gemini (infra/gemini.py); no other provider is wired.
MODEL_PREFIX = "gemini-"


@dataclass(frozen=True)
class ModelRoute:
    """The model a stage calls, then the models tried in order, for one call, while the ones
    before them are down (``worker.routing``)."""

    primary: str
    fallbacks: tuple[str, ...] = ()
    # The stage's output token cap (config/models.yaml maxTokens), set on every call it routes;
    # Gemini counts thinking against it. None leaves the request's own.
    max_tokens: int | None = None


class StageConfig(Entity):
    model: str
    # Gemini model ids with a price row; tried in order when the model before is down.
    fallbacks: list[str] = []
    effort: str
    max_tokens: int

    @field_validator("model")
    @classmethod
    def _gemini_model(cls, model: str) -> str:
        return _gemini_id(model)

    @field_validator("fallbacks")
    @classmethod
    def _gemini_fallbacks(cls, fallbacks: list[str]) -> list[str]:
        return [_gemini_id(model) for model in fallbacks]

    @property
    def route(self) -> ModelRoute:
        return ModelRoute(self.model, tuple(self.fallbacks), self.max_tokens)


class ModelsConfig(Entity):
    # Recorded on every ModelCall so a later price change never rewrites past costs.
    price_version: str
    # USD per million tokens, keyed by model then price kind. Every ModelCall is priced from its
    # usage with these (``core.llm.recording.cost_usd``).
    prices: dict[str, dict[str, float]]
    # Keyed by stage value: plan, execute, cite, compress.
    stages: dict[str, StageConfig]


def load_models_config(path: Path = Path("config/models.yaml")) -> ModelsConfig:
    return ModelsConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def _gemini_id(model: str) -> str:
    """``model`` when it is a Gemini id; ``ValueError`` for any other, so a stale id (a Bedrock
    one) fails at startup instead of on a request's first call."""
    if not model.startswith(MODEL_PREFIX):
        raise ValueError(f"{model} is not a Gemini model id; every stage runs on Gemini.")
    return model
