"""The one closed wire representation of object authority failures."""

from enum import StrEnum
from typing import Annotated, Literal

from perdura.abi.plugin.permission import (
    PendingObjectApproval,
    PermissionDeniedError,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from pydantic import BaseModel, ConfigDict, Field


class PermissionRefusalKind(StrEnum):
    REQUIRED = "required"
    DENIED = "denied"
    UNAVAILABLE = "unavailable"


class PendingPermissionRefusal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[PermissionRefusalKind.REQUIRED] = PermissionRefusalKind.REQUIRED
    pending_approvals: tuple[PendingObjectApproval, ...] = Field(min_length=1)

    @property
    def requirements(self) -> tuple[PermissionRequirement, ...]:
        return tuple(item.requirement for item in self.pending_approvals)

    def to_exception(self) -> PermissionRequiredError:
        return PermissionRequiredError(
            requirements=self.requirements,
            request_message_ids=tuple(
                item.request_message_id for item in self.pending_approvals
            ),
        )


class DeniedPermissionRefusal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[PermissionRefusalKind.DENIED] = PermissionRefusalKind.DENIED
    requirements: tuple[PermissionRequirement, ...] = Field(min_length=1)
    writable_roots_only: bool = False

    def to_exception(self) -> PermissionDeniedError:
        return PermissionDeniedError(
            self.requirements, writable_roots_only=self.writable_roots_only
        )


class UnavailablePermissionRefusal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[PermissionRefusalKind.UNAVAILABLE] = PermissionRefusalKind.UNAVAILABLE
    requirements: tuple[PermissionRequirement, ...] = Field(min_length=1)
    reason: PermissionUnavailableReason

    def to_exception(self) -> PermissionUnavailableError:
        return PermissionUnavailableError(self.requirements, reason=self.reason)


type PermissionRefusal = Annotated[
    PendingPermissionRefusal | DeniedPermissionRefusal | UnavailablePermissionRefusal,
    Field(discriminator="kind"),
]
type ObjectPermissionError = (
    PermissionRequiredError | PermissionDeniedError | PermissionUnavailableError
)


def permission_refusal(error: ObjectPermissionError) -> PermissionRefusal:
    if isinstance(error, PermissionRequiredError):
        return PendingPermissionRefusal(pending_approvals=error.pending_approvals)
    if isinstance(error, PermissionDeniedError):
        return DeniedPermissionRefusal(
            requirements=error.requirements,
            writable_roots_only=error.writable_roots_only,
        )
    return UnavailablePermissionRefusal(
        requirements=error.requirements, reason=error.reason
    )
