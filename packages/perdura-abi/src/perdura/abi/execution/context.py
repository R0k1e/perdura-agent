"""Capability-only context exposed to execution plugin operations."""

from __future__ import annotations

from collections.abc import Set
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from enum import StrEnum, unique
from os import stat_result
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, Self

from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary, SandboxMode
from perdura.abi.execution.sandbox_policy import (
    ApprovalPolicy,
    migrate_persisted_security,
)
from perdura.abi.execution.verified_route import (
    FilesystemAdmission,
    GrantedObject,
    RouteObservation,
    VerifiedRoute,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    FilesystemRefusalAliases,
    LivePermissionResolver,
    PermissionDisclosureContext,
    PermissionRequirement,
    RequestDisplay,
)
from perdura.abi.temporal import resolve_timezone
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    OperationId,
    ResourceId,
    RunId,
    StepId,
    normalized_model_id,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

if TYPE_CHECKING:
    from perdura.abi.execution.agent_signal import AgentSignal
    from perdura.abi.execution.context_operations import ContextOperationPort
    from perdura.abi.execution.deadline import LocalDeadline
    from perdura.abi.execution.filesystem_identity import FilesystemIdentity
    from perdura.abi.execution.filesystem_plan import ExecutionFilesystemPlan
    from perdura.abi.execution.network import (
        NetworkEgressPort,
        TaskSessionControlledEgressRoute,
    )
    from perdura.abi.execution.python_value import PythonValueRef
    from perdura.abi.execution.sandbox import SandboxProfile
    from perdura.abi.execution.syscall import (
        OperationOrigin,
        OperationRecord,
        SyscallRequest,
    )
    from perdura.abi.execution.task_environment import PreparedTaskEnvironmentPort
    from perdura.abi.plugin.email import EmailOutboundIntent, EmailOutboundQueuedReceipt
    from perdura.abi.plugin.file_shown import FileShowDetection
    from perdura.abi.plugin.gateway import GatewaySessionLifecyclePort, IMOperationPort
    from perdura.abi.plugin.memory_provider import MemoryRuntime
    from perdura.abi.plugin.observation_shown import ObservationShownFact
    from perdura.abi.plugin.provider import ProviderCapability
    from perdura.abi.plugin.runtime_settings import (
        PackageMcpServer,
        ToolRuntimeConfigServicePort,
    )
    from perdura.abi.plugin.selected_model import SelectedProviderModelMetadata
    from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot


class ExecutionSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    default_model_id: str | None = None
    user_timezone: str | None = None
    # The default limit, in seconds, of one external operation this Agent's
    # code calls, when the call states no `timeout=` of its own. It replaces
    # the default a tool declares and never bounds a call that carries no wall
    # clock. `operation_limit_seconds` reads it and raises it to its floor.
    operation_timeout: float | None = Field(default=None, gt=0)
    # The first interval, in seconds, of the reminder that this Agent's
    # CodeRun still runs, when its `code` call states none; 0 turns it off.
    progress_reminder: float | None = Field(default=None, ge=0)
    # Readable by execution code, and deliberately without a member on
    # ExecutionContextSettingsPatch. The pair is the instance setting unless a
    # run flag overrides it. An Agent cannot write it.
    sandbox: SandboxMode | None = None
    approval: ApprovalPolicy | None = None
    network: bool | None = None
    # The effective deadline the runtime enforces on this Task's own
    # `code.start` programs, read from the same configuration the enforcing
    # port reads. Readable, but never patchable: it is instance configuration,
    # not a Task-owned setting. There is no companion per-syscall number:
    # what one syscall may run is `min(its declared class ceiling, what the
    # Step has left)`, which is not a configured value.
    code_program_timeout_seconds: float | None = None
    # Whether a human is expected to answer this Job's requests. Stated at Job
    # scope only, by the operator's own command, and readable like the other
    # permission-bearing settings: it decides whether a confirmation is asked,
    # so no subject of that decision writes it.
    interaction_mode: RunInteractionMode | None = None
    # Operator presentation preference for the worker agents.create entrance.
    # Readable, and absent from ExecutionContextSettingsPatch, so an Agent
    # cannot write it. None means this scope did not state it; the instance
    # default is true. False hides the entrance from the admitted catalog
    # and manuals.
    subagents_enabled: bool | None = None

    @model_validator(mode="before")
    @classmethod
    def _migrate_removed_security_keys(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        if not any(key in value for key in ("sandbox_mode", "access_level")):
            return value
        migrated = migrate_persisted_security(value)
        if not isinstance(migrated, dict):
            return migrated
        migrated.pop("explicit_fields", None)
        migrated.pop("security_migration_notice", None)
        if "network" not in value:
            migrated.pop("network", None)
        return migrated

    @field_validator("default_model_id")
    @classmethod
    def _validate_default_model_id(cls, value: str | None) -> str | None:
        return normalized_model_id(value)

    @field_validator("user_timezone")
    @classmethod
    def _validate_user_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            return None
        resolve_timezone(normalized)
        return normalized


@unique
class ExecutionSettingField(StrEnum):
    """One nullable execution setting a Job or Task may own or release."""

    DEFAULT_MODEL_ID = "default_model_id"
    USER_TIMEZONE = "user_timezone"
    OPERATION_TIMEOUT = "operation_timeout"
    PROGRESS_REMINDER = "progress_reminder"


class ExecutionContextSettingsPatch(BaseModel):
    """The execution settings a Task may change about itself.

    Every member here carries no authority: choosing a model or a
    timezone cannot widen what the Task may reach. The sandbox mode, the
    approval policy and the network switch are readable on `ExecutionSettings`
    and absent here, because a permission decision input is not written by the
    subject of that decision.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    default_model_id: str | None = None
    user_timezone: str | None = None
    operation_timeout: float | None = Field(default=None, gt=0)
    progress_reminder: float | None = Field(default=None, ge=0)
    reset_fields: tuple[ExecutionSettingField, ...] = ()

    @field_validator("default_model_id")
    @classmethod
    def _normalize_default_model_id(cls, value: str | None) -> str | None:
        return normalized_model_id(value)

    @field_validator("user_timezone")
    @classmethod
    def _normalize_user_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            return None
        resolve_timezone(normalized)
        return normalized

    @field_validator("reset_fields")
    @classmethod
    def _canonical_reset_fields(
        cls,
        value: tuple[ExecutionSettingField, ...],
    ) -> tuple[ExecutionSettingField, ...]:
        return tuple(sorted(set(value), key=lambda field: field.value))

    @model_validator(mode="after")
    def _require_change(self) -> Self:
        concrete_fields = {
            field_name
            for field_name in self.model_fields_set
            if field_name != "reset_fields" and getattr(self, field_name) is not None
        }
        reset_fields = {field.value for field in self.reset_fields}
        conflicts = concrete_fields & reset_fields
        if conflicts:
            raise ValueError(
                "ExecutionContextSettingsPatch: a field cannot be assigned and "
                "reset in the same patch; "
                f"conflicting_fields={tuple(sorted(conflicts))!r}"
            )
        if concrete_fields or self.reset_fields:
            return self
        if not self.model_fields_set:
            raise ValueError(
                "ExecutionContextSettingsPatch: expected at least one concrete "
                "setting or explicit reset; "
                "default_model_id=None user_timezone=None "
                "reset_fields=()"
            )
        raise ValueError(
            "ExecutionContextSettingsPatch: expected at least one concrete "
            "setting or explicit reset; declared nullable fields must carry "
            "a concrete value or appear in reset_fields; "
            f"declared_fields={tuple(sorted(self.model_fields_set))!r}"
        )


class FilesystemSourcePort(Protocol):
    """A native-view entry lease, selected without granting authority."""

    @property
    def identity(self) -> FilesystemIdentity: ...

    @property
    def canonical_path(self) -> str: ...

    def observe_route(self) -> RouteObservation:
        """Verify the whole route once. Only the admission boundary calls this."""
        ...

    def close(self) -> None: ...


class FilesystemEntryPort(FilesystemSourcePort, Protocol):
    def borrow_parent(
        self, route: VerifiedRoute
    ) -> AbstractContextManager[tuple[int, str]]: ...


class FilesystemDirectoryPort(FilesystemSourcePort, Protocol):
    """A retained directory: a held resource whose liveness is checked at its use."""

    def require_current(self) -> None: ...

    @property
    def ownership(self) -> tuple[PermissionRequirement, ...]: ...

    @property
    def source_path(self) -> Path: ...

    @property
    def host_path(self) -> Path: ...

    @property
    def host_location(self) -> Path | None: ...

    def borrow_descriptor(self) -> AbstractContextManager[int]: ...

    def prepare_creation(self, name: str) -> FilesystemCreationPort: ...

    def source_identity(self, relative: str) -> FilesystemIdentity: ...

    def prepare_entry(
        self,
        relative: str,
        *,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        follow_final_symlink: bool = True,
        follow_symlinks: bool = True,
    ) -> FilesystemTargetPort: ...

    def require_published(
        self,
        relative: str,
        *,
        storage_profile: SandboxProfile,
        is_write: bool = False,
    ) -> None: ...


class FilesystemParentEntryPort(FilesystemSourcePort, Protocol):
    """A retained namespace entry: a held resource checked at its own use."""

    def require_current(self) -> None: ...

    def borrow_parent(self) -> AbstractContextManager[tuple[int, str]]: ...

    def information(self) -> stat_result | None: ...


class FilesystemTargetPort(FilesystemEntryPort, Protocol):
    def retain_parent(
        self, observation: RouteObservation
    ) -> FilesystemParentEntryPort: ...

    def retain_directory(
        self, observation: RouteObservation
    ) -> FilesystemDirectoryPort: ...

    def borrow_descriptor(
        self, route: VerifiedRoute
    ) -> AbstractContextManager[int]: ...

    def open_descriptor(
        self, route: VerifiedRoute, flags: int
    ) -> AbstractContextManager[int]: ...

    def actual_path(self, route: VerifiedRoute) -> str:
        """The authorized target's canonical backing path."""
        ...

    def read_bytes(self, route: VerifiedRoute, *, limit: int) -> bytes: ...

    def discard(self, directory: int) -> None:
        """Remove the entry this lease created, if it still names the same inode."""
        ...


class FilesystemCreationPort(FilesystemEntryPort, Protocol):
    @property
    def missing_components(self) -> tuple[str, ...]: ...

    def missing_ancestor_requirements(
        self, observation: RouteObservation
    ) -> tuple[
        tuple[FilesystemIdentity, FilesystemIdentity, tuple[FilesystemIdentity, ...]],
        ...,
    ]: ...

    def borrow_existing_parent(
        self, route: VerifiedRoute
    ) -> AbstractContextManager[int]: ...

    def retain_parent(
        self, observation: RouteObservation
    ) -> FilesystemParentEntryPort: ...

    def finish_creation(
        self, route: VerifiedRoute, descriptor: int
    ) -> FilesystemTargetPort: ...

    def create_descriptor(
        self, route: VerifiedRoute, flags: int, mode: int = 0o600
    ) -> AbstractContextManager[int]: ...


class ExecutionFileAdmission(Protocol):
    async def prepare_file_service_target(
        self,
        path: str,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        follow_final_symlink: bool = True,
    ) -> FilesystemTargetPort: ...

    async def prepare_file_service_creation(
        self,
        path: str,
        *,
        required_access: FileAccess = FileAccess.READ_WRITE,
    ) -> FilesystemCreationPort: ...

    @property
    def filesystem_ownership(self) -> tuple[PermissionRequirement, ...]: ...

    async def admit_filesystem(
        self,
        target: FilesystemSourcePort,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> FilesystemAdmission:
        """Admit a target for the effect that will run it: the requirement it asks for.

        This is the admission boundary of a prepared effect. It resolves the
        permissions and verifies the route once. The effect admits the target
        again, as a new boundary, when it runs after any approval wait.
        """
        ...

    async def prepare_task_environment(
        self, *, workdir: Path, shared_dir: Path | None
    ) -> PreparedTaskEnvironmentPort: ...

    def authorized_execution(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        ownership: tuple[PermissionRequirement, ...] = (),
        refusal_aliases: FilesystemRefusalAliases = (),
        verify: tuple[FilesystemSourcePort, ...] = (),
    ) -> AbstractAsyncContextManager[ExecutionFilesystemPlan]: ...

    def authorized_execution_routes(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        ownership: tuple[PermissionRequirement, ...] = (),
        refusal_aliases: FilesystemRefusalAliases = (),
        verify: tuple[FilesystemSourcePort, ...] = (),
        read: tuple[FilesystemSourcePort, ...] = (),
    ) -> AbstractAsyncContextManager[
        tuple[ExecutionFilesystemPlan, tuple[VerifiedRoute, ...]]
    ]: ...


class StepKernelCtx(ExecutionFileAdmission, Protocol):
    async def prepare_host_resource_target(
        self,
        path: str,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        follow_final_symlink: bool = True,
    ) -> FilesystemTargetPort: ...

    def prepare_filesystem_target(
        self,
        path: str,
        *,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        follow_final_symlink: bool = True,
    ) -> FilesystemTargetPort: ...

    def prepare_filesystem_creation(self, path: str) -> FilesystemCreationPort: ...

    def resume_filesystem_route(
        self,
        target: FilesystemSourcePort,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        ownership: tuple[PermissionRequirement, ...] | None = None,
    ) -> AbstractAsyncContextManager[VerifiedRoute]:
        """Grant a route to an effect approved at its admission; it never asks."""
        ...

    def admit_filesystem_route(
        self,
        target: FilesystemSourcePort,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> AbstractAsyncContextManager[VerifiedRoute]:
        """Grant one verified route for the duration of one filesystem effect."""
        ...

    def filesystem_target(
        self,
        path: str,
        *,
        required_access: FileAccess = FileAccess.READ_ONLY,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        follow_final_symlink: bool = True,
    ) -> AbstractAsyncContextManager[tuple[FilesystemTargetPort, VerifiedRoute]]:
        """Prepare one target, hold its verified route, and close it at the end."""
        ...

    async def python_value_fingerprint(self, reference: PythonValueRef) -> str: ...

    @property
    def run_id(self) -> RunId | None:
        """What submitted the code that makes the call, for an operation of a package:
        the Inference, or the code itself without one. None outside code."""
        ...

    @property
    def context_id(self) -> ContextId: ...

    @property
    def context_lineage(self) -> tuple[ContextId, ...]: ...

    @property
    def workspace_context_id(self) -> ContextId | None:
        """The lineage Context that recorded itself a workspace; None in Personal."""
        ...

    @property
    def context_operations(self) -> ContextOperationPort: ...

    @property
    def deadline(self) -> LocalDeadline: ...

    @property
    def workdir(self) -> Path | None: ...

    @property
    def private_root(self) -> Path: ...

    @property
    def runtime_root(self) -> Path: ...

    @property
    def environment_root(self) -> Path: ...

    @property
    def media_inputs_root(self) -> Path: ...

    @property
    def shared_dir(self) -> Path | None: ...

    @property
    def settings(self) -> ExecutionSettings: ...

    @property
    def active_model_metadata(self) -> SelectedProviderModelMetadata | None: ...

    def resolve_provider_capability(
        self, provider_name: str
    ) -> ProviderCapability | None: ...

    @property
    def im_operations(self) -> IMOperationPort: ...

    @property
    def gateway_sessions(self) -> GatewaySessionLifecyclePort: ...

    @property
    def live_permissions(self) -> LivePermissionResolver: ...

    @property
    def tool_docs_snapshot(self) -> ToolDocsSnapshot | None: ...

    def tool_call_operations(self) -> tuple[OperationRecord, ...]:
        """The recorded operations of the Tool call this request belongs to."""
        ...

    @property
    def instance_id(self) -> InstanceId: ...

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str = "Permission required for this effect",
        ownership: tuple[PermissionRequirement, ...] = (),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display: RequestDisplay | None = None,
    ) -> GrantedObject: ...

    @property
    def network_egress(self) -> NetworkEgressPort | None: ...

    @property
    def task_session_controlled_routes(
        self,
    ) -> tuple[TaskSessionControlledEgressRoute, ...]: ...

    @property
    def input_resource_ids(self) -> tuple[ResourceId, ...]:
        """Always empty: no call has resources attached to it."""
        ...

    @property
    def readonly_resource_roots(self) -> tuple[Path, ...]:
        """The directories this call reads at most: Host storage and reference files."""
        ...

    async def submit_outbound_email(
        self, intent: EmailOutboundIntent
    ) -> EmailOutboundQueuedReceipt: ...

    async def publish_file_shown(
        self, fact: FileShowDetection, content: bytes
    ) -> None: ...

    async def publish_observation_shown(self, fact: ObservationShownFact) -> None: ...

    async def resolve_runtime_config(
        self, plugin_name: str
    ) -> ToolRuntimeConfigServicePort: ...

    async def resolve_package_mcp_servers(self) -> tuple[PackageMcpServer, ...]:
        """Resolve package-owned MCP declarations for this effective Task."""
        ...

    def resolve_memory_runtime(self, owner: ContextId) -> MemoryRuntime | None: ...

    def memory_context_ids(self) -> tuple[ContextId, ...]: ...

    async def authorize_memory(self, owner: ContextId, access: FileAccess) -> None: ...

    @property
    def request(self) -> SyscallRequest: ...

    @property
    def operation_id(self) -> OperationId: ...

    @property
    def operation_origin(self) -> OperationOrigin: ...

    @property
    def step_id(self) -> StepId | None:
        """The code that makes the call, for an operation of a package."""
        ...

    @property
    def effective_sandbox_profile(self) -> SandboxProfile:
        """The file and process authority a process of this call starts under."""
        ...

    @property
    def process_boundary(self) -> ResolvedProcessBoundary: ...

    @property
    def pending_signals(self) -> Set[AgentSignal]: ...


__all__ = [
    "ExecutionContextSettingsPatch",
    "ExecutionSettingField",
    "ExecutionSettings",
    "FilesystemCreationPort",
    "FilesystemDirectoryPort",
    "FilesystemEntryPort",
    "FilesystemParentEntryPort",
    "FilesystemSourcePort",
    "FilesystemTargetPort",
    "StepKernelCtx",
]
