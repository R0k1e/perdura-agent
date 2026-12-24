"""Final restart-required bootstrap configuration contract."""

from __future__ import annotations

from perdura.app.config.experiment import ExperimentConfig
from perdura.kernel.config import RuntimeConfig
from perdura.kernel.execution.profile_config import OTelConfig
from perdura.kernel.instance.settings_models import InstanceSettingsState
from pydantic import BaseModel, Field


class FinalBootstrapConfig(BaseModel, frozen=True, extra="forbid"):
    """Closed static input read before the MessageLog opens."""

    public_base_url: str = ""
    otel: OTelConfig = Field(default_factory=OTelConfig)
    runtime: RuntimeConfig


def project_runtime_wiring_config(config: FinalBootstrapConfig) -> ExperimentConfig:
    """Build the disposable wiring carrier consumed by existing composition roots."""

    return ExperimentConfig(
        observation_window_ceiling=InstanceSettingsState().observation_window_ceiling,
        public_base_url=config.public_base_url,
        otel=config.otel.model_dump(mode="python"),
        runtime=RuntimeConfig.model_validate(config.runtime.model_dump(mode="python")),
    )


__all__ = [
    "FinalBootstrapConfig",
    "project_runtime_wiring_config",
]
