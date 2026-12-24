"""Security configuration shared by the Host and its sandbox runtime."""

from __future__ import annotations

from perdura.abi.execution.network import TaskEgressProxySetting
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.process_environment import HostExecutionPolicy
from perdura.abi.execution.sandbox_policy import (
    ApprovalPolicy,
    migrate_persisted_security,
)
from perdura.primitive.secrets import SecretBackendKind
from pydantic import BaseModel, Field, model_validator


class SecurityConfig(BaseModel, frozen=True, extra="forbid"):
    """Restart-required host and sandbox security boundaries."""

    max_var_value_len: int = Field(default=400, ge=1)
    variable_memory_hard_limit_bytes: int = Field(default=0, ge=0)
    variable_memory_top_n: int = Field(default=8, ge=1)
    variable_memory_estimate_max_depth: int = Field(default=3, ge=1)
    variable_memory_estimate_max_nodes: int = Field(default=1000, ge=1)
    variable_memory_full_recompute_interval_steps: int = Field(default=20, ge=1)
    step_timeout: float = Field(default=300.0, ge=0)
    sandbox_silence_timeout: float = Field(default=30.0, gt=0)
    sandbox_spare_processes: int = Field(default=1, ge=0)
    rlimit_fsize_mb: float = Field(default=500.0, ge=0)
    rlimit_nofile: int = Field(default=512, ge=0)
    rlimit_as_mb: float = Field(default=0.0, ge=0)
    rlimit_cpu_seconds: int = Field(default=3600, ge=0)
    secret_backend: SecretBackendKind = SecretBackendKind.LOCAL
    host_execution: HostExecutionPolicy = Field(default_factory=HostExecutionPolicy)
    # Whole-file write capture: above this size, a captured write
    # carries a change fact with no content rather than fabricated or partial
    # text. 1 MiB by default, configurable.
    write_capture_threshold_bytes: int = Field(default=1024 * 1024, ge=0)
    task_egress_proxy: TaskEgressProxySetting = Field(
        default_factory=lambda: TaskEgressProxySetting("auto")
    )
    # Defaults for the instance pair. A Dashboard value in explicit fields wins.
    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST
    network: bool = True
    migrated_permissions: bool = Field(default=False, exclude=True)

    @model_validator(mode="before")
    @classmethod
    def _drop_removed_queue_length(cls, value: object) -> object:
        """A file written before each sandbox had its own channel still loads."""

        if not isinstance(value, dict):
            return value
        return {name: item for name, item in value.items() if name != "sandbox_zmq_hwm"}

    @model_validator(mode="before")
    @classmethod
    def _migrate_removed_permissions_key(cls, value: object) -> object:
        if not isinstance(value, dict) or "permissions" not in value:
            return value
        migrated = migrate_persisted_security(value)
        if not isinstance(migrated, dict):
            return migrated
        return {**migrated, "migrated_permissions": True}
