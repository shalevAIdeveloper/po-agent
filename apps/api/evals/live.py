"""Live mode of the eval runner (M1 PR 8): the real provider, a cost cap, an explicit go-ahead.

- **Configuration** (D2): `Settings()` (the environment, plus the repo `.env` locally, as
  everywhere else) → `app.llm.factory.create_llm_client`. The key is a `SecretStr` and is
  never formatted: every refusal names settings only (exit 10).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import ValidationError

from app.config import Settings
from app.llm import factory, pricing
from app.llm.errors import LLMError

if TYPE_CHECKING:
    from app.extraction.pipeline import PipelineSettings
    from app.llm.client import LLMClient


class LiveConfigError(Exception):
    """Live mode can't start. Fixed text and setting names only, never a value."""


@dataclass(frozen=True)
class LiveConfig:
    pipeline: PipelineSettings
    client: LLMClient


def load_settings() -> Settings:
    """The app settings, read as everywhere else (tests replace this)."""
    return Settings()


def live_config() -> LiveConfig:
    """The settings and the provider client for a live run, or `LiveConfigError`.

    Refused (names only): settings that don't validate (their errors hide the input),
    `LLM_PROVIDER` other than `anthropic`, no `LLM_API_KEY`, no extraction or mapping
    model, a model with no price in `app.llm.pricing` (the cost could not be bounded),
    and anything the factory refuses (e.g. an `ANTHROPIC_*` variable the adapter refuses).
    No client is built unless every check passed.
    """
    try:
        settings = load_settings()
    except ValidationError:
        raise LiveConfigError("the settings do not validate") from None
    problems: list[str] = []
    if settings.llm_provider != "anthropic":
        problems.append("LLM_PROVIDER (must be anthropic)")
    key = settings.llm_api_key
    if key is None or not key.get_secret_value().strip():
        problems.append("LLM_API_KEY")
    for name, model in (
        ("LLM_EXTRACTION_MODEL", settings.llm_extraction_model),
        ("LLM_MAPPING_MODEL", settings.llm_mapping_model),
    ):
        if not model:
            problems.append(name)
        elif model not in pricing.PRICES:
            problems.append(f"{name} (no price: the cost can't be bounded)")
    if problems:
        raise LiveConfigError(", ".join(problems))

    from app.extraction.pipeline import pipeline_settings

    try:
        pipeline = pipeline_settings(settings)
        client = factory.create_llm_client(settings)
    except LLMError as error:
        # Our own fixed text (setting or variable names), never provider text.
        raise LiveConfigError(error.detail or error.code) from None
    return LiveConfig(pipeline=pipeline, client=client)
