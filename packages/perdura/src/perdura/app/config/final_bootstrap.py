"""Final restart-required bootstrap configuration contract."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.plugin.gateway import IngressQueuesConfig
from perdura.app.config.configuration_authority import validate_mapping_against_model
from perdura.app.config.experiment import ExperimentConfig
from perdura.app.config.provider_app_registry import (
    ProviderAppConfigEntry,
)
from perdura.kernel.ablation import AblationPolicy
from perdura.kernel.config import (
    ResidencyConfig,
    RuntimeConfig,
    SecurityConfig,
    StepExecutionConfig,
    SyscallLimitConfig,
    default_syscall_limits,
)
from perdura.kernel.execution.profile_config import OTelConfig, StrategyKind
from perdura.kernel.instance.settings_models import InstanceSettingsState
from pydantic import BaseModel, Field, field_validator, model_validator

_RESIDENCY_DEFAULTS = ResidencyConfig()
_INGRESS_QUEUE_DEFAULTS = IngressQueuesConfig()
_SECURITY_DEFAULTS = SecurityConfig()
_ABLATION_DEFAULTS = AblationPolicy()
_MAILBOX_QUEUE_MAXSIZE_DEFAULT = 512


class FinalSyscallLimitEntry(BaseModel, frozen=True, extra="forbid"):
    operation: str
    limit: SyscallLimitConfig


def _default_syscall_limits() -> tuple[FinalSyscallLimitEntry, ...]:
    limits = default_syscall_limits()
    return tuple(
        FinalSyscallLimitEntry(operation=operation, limit=limit)
        for operation, limit in sorted(limits.items())
    )


class FinalRuntimeBootstrapConfig(BaseModel, frozen=True, extra="forbid"):
    """Closed projection of the sole kernel RuntimeConfig."""

    residency: ResidencyConfig = _RESIDENCY_DEFAULTS
    step_execution: StepExecutionConfig
    mailbox_queue_maxsize: int = _MAILBOX_QUEUE_MAXSIZE_DEFAULT
    ingress_queues: IngressQueuesConfig = _INGRESS_QUEUE_DEFAULTS
    syscall_limits: tuple[FinalSyscallLimitEntry, ...] = Field(
        default_factory=_default_syscall_limits
    )
    security: SecurityConfig = _SECURITY_DEFAULTS
    ablation: AblationPolicy = _ABLATION_DEFAULTS
    webhook_endpoints_per_job: int = 8
    webhook_owned_deliveries_per_minute: int = 60

    @model_validator(mode="before")
    @classmethod
    def _validate_current_runtime_contract(cls, value: object) -> object:
        if isinstance(value, cls):
            return value
        validate_mapping_against_model(
            value,
            model=RuntimeConfig,
            prefix=("runtime",),
        )
        RuntimeConfig.model_validate(value)
        return value

    @field_validator("syscall_limits", mode="before")
    @classmethod
    def _validate_syscall_limits(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        return tuple(
            {"operation": operation, "limit": limit}
            for operation, limit in sorted(value.items(), key=lambda item: str(item[0]))
        )


class FinalBootstrapConfig(BaseModel, frozen=True, extra="forbid"):
    """Closed static input read before the MessageLog opens."""

    strategy_kind: StrategyKind = StrategyKind.REACT
    provider_app_config: tuple[ProviderAppConfigEntry, ...] = ()
    public_base_url: str = ""
    otel: OTelConfig = Field(default_factory=OTelConfig)
    runtime: FinalRuntimeBootstrapConfig


def project_runtime_wiring_config(config: FinalBootstrapConfig) -> ExperimentConfig:
    """Build the disposable wiring carrier consumed by existing composition roots."""

    runtime_payload = config.runtime.model_dump(mode="python")
    runtime_payload["syscall_limits"] = {
        item.operation: item.limit.model_dump(mode="python")
        for item in config.runtime.syscall_limits
    }
    return ExperimentConfig(
        observation_window_ceiling=InstanceSettingsState().observation_window_ceiling,
        strategy_kind=config.strategy_kind,
        provider_app_config={
            entry.provider_id: entry.payload.model_dump(mode="python")
            for entry in config.provider_app_config
        },
        public_base_url=config.public_base_url,
        otel=config.otel.model_dump(mode="python"),
        runtime=RuntimeConfig.model_validate(runtime_payload),
    )


__all__ = [
    "FinalBootstrapConfig",
    "FinalRuntimeBootstrapConfig",
    "FinalSyscallLimitEntry",
    "project_runtime_wiring_config",
]
