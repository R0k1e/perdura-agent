from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any, Protocol

from perdura.abi.plugin.provider import ReasoningEffort
from perdura.kernel.config import RuntimeConfig
from perdura.primitive.secrets import EnvRef
from pydantic import BaseModel, ConfigDict, Field, field_validator


class OTelExporterType(StrEnum):
    """OpenTelemetry span exporter backend."""

    OTLP = "otlp"
    CONSOLE = "console"
    NONE = "none"


class StrategyKind(StrEnum):
    REACT = "react"


class RetryConfig(BaseModel):
    """Inference retry and back-off configuration."""

    model_config = ConfigDict(frozen=True)

    max_attempts: int = 10
    wait_min: float = 1.0
    wait_max: float = 60.0
    wait_multiplier: float = 2.0
    # The longest a streaming attempt may go without receiving any chunk
    # before it is treated as stalled and fails, yielding the retry loop's
    # turn back instead of silently consuming the whole operation deadline. Not placed on
    # ProviderInferenceConfig/ModelConfig: that per-provider/per-model surface
    # holds no timeout authority.
    stream_idle_timeout_seconds: float = 45.0


class OTelConfig(BaseModel, frozen=True):
    """OpenTelemetry tracing configuration (external export only)."""

    service_name: str = "perdura"
    exporter_type: OTelExporterType = OTelExporterType.NONE
    endpoint: str = "http://localhost:4317"


class ModelConfig(BaseModel):
    """Model instance configuration."""

    model_config = ConfigDict(frozen=True)

    model_name: str
    provider: str
    input_price_per_1m: float = 0.0
    output_price_per_1m: float = 0.0
    # Cached input is billed at a discount by every provider that offers it, so
    # estimating with the uncached price would overstate a cache-heavy run.
    cached_input_price_per_1m: float = 0.0
    context_window: int = Field(default=128_000, ge=1)
    api_base: str | None = None
    api_key: EnvRef | None = None
    args: dict[str, Any] = Field(
        default_factory=dict
    )  # Type-boundary rationale: Any — user-provided model kwargs, structure defined by external provider SDK
    stream: bool = True
    reasoning_effort: ReasoningEffort | None = None
    # What the operator states this model accepts; None leaves the answer to
    # the provider (decision a-pdf-degrades-to-what-the-provider-reads).
    supports_image_input: bool | None = None
    supports_pdf_input: bool | None = None
    supports_audio_input: bool | None = None
    supports_video_input: bool | None = None

    @field_validator("api_key", mode="before")
    @classmethod
    def _coerce_api_key(cls, v: object) -> object:
        return None if isinstance(v, str) else v

    @field_validator("provider")
    @classmethod
    def _validate_provider(cls, v: str) -> str:
        provider = v.strip()
        if not provider:
            raise ValueError("ModelConfig.provider must be a non-empty string")
        return provider


def model_streams_completion(
    models: Mapping[str, ModelConfig],
    *,
    model_id: str | None,
    default_model_id: str,
) -> bool:
    """Whether this Step's model streams, defaulting to the shipped ``True``.

    A missing model id or an unknown id is treated as streaming: that is the
    production default, and it is the conservative choice for the decision
    mint (idle-only rather than a total wall clock that would kill a
    healthy stream).
    """

    resolved = (model_id or default_model_id).strip()
    if not resolved:
        return True
    model = models.get(resolved)
    if model is None:
        return True
    return model.stream


class SystemRuntimeConfig(Protocol):
    @property
    def default_model_id(self) -> str: ...

    @property
    def seed(self) -> int: ...

    @property
    def temperature(self) -> float: ...

    @property
    def models(self) -> dict[str, ModelConfig]: ...

    @property
    def strategy_kind(self) -> StrategyKind: ...

    @property
    def context_budget_measured_factor(self) -> float: ...

    @property
    def context_budget_estimated_factor(self) -> float: ...

    @property
    def code_context_keep_steps(self) -> int: ...

    @property
    def observation_window(self) -> int: ...

    @property
    def observation_window_ceiling(self) -> int: ...

    @property
    def user_timezone(self) -> str | None: ...

    @property
    def provider_app_config(self) -> dict[str, dict[str, object]]: ...

    @property
    def public_base_url(self) -> str: ...

    @property
    def retry(self) -> RetryConfig: ...

    @property
    def otel(self) -> OTelConfig: ...

    @property
    def runtime(self) -> RuntimeConfig: ...

    def model_copy(
        self,
        *,
        update: dict[str, object] | None = None,
        deep: bool = False,
    ) -> SystemRuntimeConfig:
        del update, deep
        raise NotImplementedError
