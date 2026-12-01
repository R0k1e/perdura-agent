from __future__ import annotations

from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, ApprovalPolicy
from perdura.kernel.execution.profile_config import RetryConfig
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ExecutionSettingsView(BaseModel):
    model_config = ConfigDict(frozen=True)

    temperature: float | None = None
    seed: int | None = None
    context_budget_measured_factor: float | None = None
    context_budget_estimated_factor: float | None = None
    code_context_keep_steps: int | None = None
    observation_window: int | None = None
    observation_window_ceiling: int | None = None
    retry: RetryConfig = Field(default_factory=RetryConfig)
    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST
    network: bool = True
    subagents_enabled: bool = True
    always_allow: tuple[AlwaysAllowEntry, ...] = ()


class ExecutionSettingsPatch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    temperature: float | None = None
    seed: int | None = None
    context_budget_measured_factor: float | None = None
    context_budget_estimated_factor: float | None = None
    code_context_keep_steps: int | None = None
    observation_window: int | None = None
    observation_window_ceiling: int | None = None
    retry: RetryConfig | None = None
    sandbox: SandboxMode | None = None
    approval: ApprovalPolicy | None = None
    network: bool | None = None
    subagents_enabled: bool | None = None
    always_allow: tuple[AlwaysAllowEntry, ...] | None = None

    @model_validator(mode="before")
    @classmethod
    def _reject_removed_code_context_limit(cls, value: object) -> object:
        """SETTINGS-MIGRATION-001: name the replacement settings instead of
        letting a stale client's key surface as an opaque 'extra field'
        rejection."""
        if isinstance(value, dict) and "code_context_limit" in value:
            raise ValueError(
                "execution.code_context_limit was removed; set "
                "context_budget_measured_factor and context_budget_estimated_factor "
                "instead"
            )
        if isinstance(value, dict) and "replay_retained_calls" in value:
            raise ValueError(
                "execution.replay_retained_calls was removed; new Steps always "
                "replay retained execute_python calls"
            )
        return value
