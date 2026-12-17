"""Host-private source facts for an admitted native Web effect."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Literal, Protocol, Self

from perdura.abi.execution.admitted_egress import AdmittedEgress
from perdura.abi.execution.verified_route import GrantedObject, VerifiedRoute
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    FilesystemRefusalAliases,
    NetworkEndpointPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OperationId,
    RunId,
    StepId,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from perdura.abi.execution.context import FilesystemEntryPort


class WebTransferAdmissionKind(StrEnum):
    WEB_TRANSFER = "web_transfer"


class WebTransferKind(StrEnum):
    DOWNLOAD = "download"
    REQUEST = "request"


class WebTransferAdmission(BaseModel):
    """The exact source and already admitted scope, without live native leases."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[WebTransferAdmissionKind.WEB_TRANSFER] = (
        WebTransferAdmissionKind.WEB_TRANSFER
    )
    transfer_kind: WebTransferKind
    source_operation_id: OperationId
    context_id: ContextId
    run_id: RunId | None = Field(default=None, exclude_if=lambda value: value is None)
    step_id: StepId | None = Field(default=None, exclude_if=lambda value: value is None)
    code_run_claim_id: MessageId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    goal_epoch: int = Field(ge=0)
    directory: PermissionRequirement
    endpoint: PermissionRequirement
    bindings: tuple[SecretBindingMetadata, ...]
    refusal_aliases: FilesystemRefusalAliases = ()

    @model_validator(mode="after")
    def _closed_scope(self) -> Self:
        if self.code_run_claim_id is None:
            if self.run_id is None or self.step_id is None:
                raise ValueError("Web transfer requires its actual Run and Step")
        elif (
            self.run_id is not None
            or self.step_id is not None
            or self.transfer_kind is not WebTransferKind.DOWNLOAD
        ):
            raise ValueError("A CodeRun download requires only its actual claim")
        if (
            not isinstance(self.directory.object, FilesystemPermissionObject)
            or self.directory.object.extent is not FilesystemObjectExtent.DIRECTORY
            or self.directory.level is not PermissionLevel.READ_WRITE
            or not isinstance(self.endpoint.object, NetworkEndpointPermissionObject)
            or self.endpoint.level
            is not (
                PermissionLevel.READ
                if self.transfer_kind is WebTransferKind.DOWNLOAD
                else PermissionLevel.READ_WRITE
            )
            or self.directory.object.instance_id != self.endpoint.object.instance_id
        ):
            raise ValueError(
                "Web transfer admission requires its exact directory and endpoint level"
            )
        if len({binding.name for binding in self.bindings}) != len(self.bindings):
            raise ValueError(
                "Web transfer admission requires unique exact secret bindings"
            )
        if any(
            requirement != self.directory for requirement, _ in self.refusal_aliases
        ):
            raise ValueError(
                "Web transfer refusal aliases must describe its admitted directory"
            )
        return self


class WebTransferOperationPort(Protocol):
    """Current authority for one actual executing native Web transfer Handle."""

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str = "Continue the admitted Web transfer effect",
        ownership: tuple[PermissionRequirement, ...] = (),
        refusal_aliases: FilesystemRefusalAliases = (),
    ) -> GrantedObject: ...

    def admit_filesystem_routes(
        self,
        targets: tuple[FilesystemEntryPort, ...],
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> AbstractAsyncContextManager[tuple[VerifiedRoute, ...]]: ...

    def admit_filesystem_route(
        self,
        target: FilesystemEntryPort,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> AbstractAsyncContextManager[VerifiedRoute]: ...

    def write_revision(self) -> object:
        """Read what this transfer's authority was decided from, without waiting.

        Two equal revisions mean no grant, revocation, lifecycle step or Handle
        phase changed between the reads, so a write checked against the first
        is still authorized. A revision that cannot be read never equals any
        other value.
        """
        ...


@dataclass(frozen=True, slots=True)
class WebTransferGrant:
    """A transfer's admitted scope with the egress capability its admission granted."""

    admission: WebTransferAdmission
    egress: AdmittedEgress
