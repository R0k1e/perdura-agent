"""System-level application configuration."""

from __future__ import annotations

from perdura.abi.plugin.provider_search import (
    USER_CONFIGURABLE_WEB_SEARCH_PROVIDERS as USER_CONFIGURABLE_WEB_SEARCH_PROVIDERS,
)
from perdura.abi.plugin.provider_search import WebSearchProvider as WebSearchProvider
from perdura.kernel.config import RuntimeConfig
from perdura.kernel.execution.profile_config import (
    ModelConfig,
    OTelConfig,
    RetryConfig,
    StrategyKind,
)
from perdura.kernel.execution.profile_config import (
    OTelExporterType as OTelExporterType,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ExperimentConfig(BaseModel):
    """Application-level experiment configuration."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    default_model_id: str = ""
    seed: int = 42
    temperature: float = 0.0
    models: dict[str, ModelConfig] = Field(default_factory=dict)
    strategy_kind: StrategyKind = StrategyKind.REACT
    context_budget_measured_factor: float = 0.95
    context_budget_estimated_factor: float = 0.92
    code_context_keep_steps: int = 10
    observation_window: int = 10
    observation_window_ceiling: int
    user_timezone: str | None = None
    provider_app_config: dict[str, dict[str, object]] = Field(default_factory=dict)
    public_base_url: str = ""
    retry: RetryConfig = Field(default_factory=RetryConfig)
    otel: OTelConfig = Field(default_factory=OTelConfig)
    runtime: RuntimeConfig

    @model_validator(mode="after")
    def _validate_default_model_id(self) -> ExperimentConfig:
        if not self.models:
            return self
        if not self.default_model_id.strip():
            return self
        if self.default_model_id in self.models:
            return self
        available_models = ", ".join(sorted(self.models))
        raise ValueError(
            "default_model_id must reference a configured model: "
            f"default_model_id={self.default_model_id!r}, "
            f"available_models=[{available_models}]"
        )

    @model_validator(mode="after")
    def _validate_observation_window_ceiling(self) -> ExperimentConfig:
        if self.observation_window_ceiling < self.observation_window:
            raise ValueError(
                "observation_window_ceiling must be at least observation_window: "
                f"observation_window={self.observation_window}, "
                f"observation_window_ceiling={self.observation_window_ceiling}"
            )
        return self
