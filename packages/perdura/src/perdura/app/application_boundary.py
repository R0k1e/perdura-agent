"""Immutable values shared by every inbound Application boundary."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from enum import StrEnum, unique
from types import FunctionType, MethodType
from typing import Annotated, Literal

from loguru import logger
from perdura.abi.json import JsonValue
from perdura.app.config.scoped_settings_document import ScopedSettingsPatchRejected
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextDeletionRefused,
    ContextLineageNotOpen,
    ContextNotFoundError,
    ContextRuntimeUnavailableError,
)
from perdura.app.execution.sandbox_capability import DangerousSandboxCapabilityMissing
from perdura.app.plugin_host.validation.model import PluginAppProfileRefused, RuleId
from perdura.app.runtime_availability import InstanceRootUnavailableError
from perdura.contracts.public.problem import RemoteProblemKind
from perdura.kernel.actor.ref import (
    ActorAdmissionTimeoutError,
    ActorClosedError,
    ActorFaultedError,
    ActorReplyTimeoutError,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.open_lineage import ContextLifecycleRefused
from perdura.kernel.instance.context_provisioning import ContextDeletedError
from perdura.kernel.messaging.definition_publication import (
    CommittedDefinitionInstallationFailed,
)
from perdura.kernel.messaging.message_log import (
    CommandIdReuseDetected,
    MessageLogOperationFailed,
)
from perdura.kernel.plugin_disable import PluginDisableRefused
from perdura.kernel.resource.errors import ResourceNotRegistered
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import CapabilityToken, PrincipalId, RequestId
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from returns.result import Failure, Result, Success


class BoundaryProblem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message: str
    detail: JsonValue = None


class ValidationBoundaryError(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RemoteProblemKind.VALIDATION] = RemoteProblemKind.VALIDATION
    problem: BoundaryProblem


class UnauthenticatedBoundaryError(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RemoteProblemKind.UNAUTHENTICATED] = RemoteProblemKind.UNAUTHENTICATED
    problem: BoundaryProblem


class ForbiddenBoundaryError(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RemoteProblemKind.FORBIDDEN] = RemoteProblemKind.FORBIDDEN
    problem: BoundaryProblem


class NotFoundBoundaryError(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RemoteProblemKind.NOT_FOUND] = RemoteProblemKind.NOT_FOUND
    problem: BoundaryProblem


class ContextDeletedBoundaryError(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RemoteProblemKind.CONTEXT_DELETED] = RemoteProblemKind.CONTEXT_DELETED
    problem: BoundaryProblem


class ConflictBoundaryError(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RemoteProblemKind.CONFLICT] = RemoteProblemKind.CONFLICT
    problem: BoundaryProblem


class IdempotencyConflictBoundaryError(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RemoteProblemKind.IDEMPOTENCY_CONFLICT] = (
        RemoteProblemKind.IDEMPOTENCY_CONFLICT
    )
    problem: BoundaryProblem


class RateLimitedBoundaryError(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RemoteProblemKind.RATE_LIMITED] = RemoteProblemKind.RATE_LIMITED
    problem: BoundaryProblem


class UnavailableBoundaryError(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RemoteProblemKind.UNAVAILABLE] = RemoteProblemKind.UNAVAILABLE
    problem: BoundaryProblem


class TimeoutBoundaryError(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RemoteProblemKind.TIMEOUT] = RemoteProblemKind.TIMEOUT
    problem: BoundaryProblem


class InternalBoundaryError(BaseModel):
    """Opaque internal failure; mechanism detail is deliberately unrepresentable."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[RemoteProblemKind.INTERNAL] = RemoteProblemKind.INTERNAL
    message: str = "The application operation failed."


BoundaryError = Annotated[
    ValidationBoundaryError
    | UnauthenticatedBoundaryError
    | ForbiddenBoundaryError
    | NotFoundBoundaryError
    | ContextDeletedBoundaryError
    | ConflictBoundaryError
    | IdempotencyConflictBoundaryError
    | RateLimitedBoundaryError
    | UnavailableBoundaryError
    | TimeoutBoundaryError
    | InternalBoundaryError,
    Field(discriminator="kind"),
]


@unique
class BoundarySourcePlane(StrEnum):
    PUBLIC = "public"
    DASHBOARD = "dashboard"
    INGRESS = "ingress"
    BRIDGE = "bridge"
    HOST = "host"
    LOCAL_CLI = "local_cli"


class BoundaryTraceContext(BaseModel):
    """Validated W3C trace propagation values, absent when no parent exists."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    traceparent: str | None = None
    tracestate: str | None = None


class BoundaryCallContext(BaseModel):
    """Authenticated query metadata propagated beside domain DTOs."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: RequestId
    principal_id: PrincipalId | None
    capabilities: frozenset[CapabilityToken]
    source_plane: BoundarySourcePlane
    trace_context: BoundaryTraceContext


class MutationCallContext(BaseModel):
    """A request-driven command with one mandatory idempotency identity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    call: BoundaryCallContext
    idempotency_key: IdempotencyKey


class BoundaryAuthorization(BaseModel):
    """Authenticated principal and capabilities established by one adapter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    principal_id: PrincipalId
    capabilities: frozenset[CapabilityToken]


def authorize_operator_call(call: BoundaryCallContext) -> None:
    if call.principal_id is None or call.source_plane not in {
        BoundarySourcePlane.PUBLIC,
        BoundarySourcePlane.DASHBOARD,
        BoundarySourcePlane.LOCAL_CLI,
    }:
        raise ContextAccessDenied("Context operator ingress is required")


def _lifecycle_detail(refusal: ContextLifecycleRefused) -> JsonValue:
    return {
        "reason": refusal.reason.value,
        "context_id": refusal.context_id,
        "lifecycle": refusal.lifecycle.value,
    }


def boundary_error_from_exception(error: Exception) -> BoundaryError:
    """Normalize an uncaught mechanism failure exactly once at Application ingress."""

    if isinstance(error, ContextLineageNotOpen):
        return ForbiddenBoundaryError(
            problem=BoundaryProblem(
                message=str(error), detail=_lifecycle_detail(error.refusal)
            )
        )
    if isinstance(error, ContextAccessDenied):
        return ForbiddenBoundaryError(problem=BoundaryProblem(message=str(error)))
    if isinstance(error, ContextDeletedError):
        return ContextDeletedBoundaryError(
            problem=BoundaryProblem(
                message="Context was deleted.",
                detail={"context_id": error.context_id},
            )
        )
    if isinstance(error, ContextNotFoundError):
        return NotFoundBoundaryError(
            problem=BoundaryProblem(
                message="Context does not exist.",
                detail={"context_id": error.context_id},
            )
        )
    if isinstance(error, ContextRuntimeUnavailableError):
        return UnavailableBoundaryError(
            problem=BoundaryProblem(
                message="Context owner is temporarily unavailable.",
                detail=error.detail(),
            )
        )
    if isinstance(error, ContextLifecycleRefused):
        return ConflictBoundaryError(
            problem=BoundaryProblem(message=str(error), detail=_lifecycle_detail(error))
        )
    if isinstance(error, ContextDeletionRefused):
        return ConflictBoundaryError(
            problem=BoundaryProblem(message=str(error), detail=error.detail())
        )
    if isinstance(error, PluginDisableRefused):
        return ConflictBoundaryError(
            problem=BoundaryProblem(
                message=str(error),
                detail={
                    "reason": error.reason.value,
                    "plugin": str(error.name),
                    "dependents": [str(item) for item in error.dependents],
                },
            )
        )
    if isinstance(error, PluginAppProfileRefused):
        return ValidationBoundaryError(
            problem=BoundaryProblem(
                message=str(error), detail={"rules": [RuleId.APP_PROFILE.value]}
            )
        )
    if isinstance(error, ContextCommandRefused):
        return ConflictBoundaryError(problem=BoundaryProblem(message=str(error)))

    # ActorFaultedError and ActorClosedError both mean "this Actor is not
    # accepting or completing asks any more" -- a faulted mailbox and a
    # closed one are the same shape from the caller's side, so both surface
    # the same recognised unavailable result an unavailable Context owner already
    # returns, never the opaque InternalBoundaryError a raw ActorRefError
    # used to fall through to.
    if isinstance(error, InstanceRootUnavailableError):
        return UnavailableBoundaryError(problem=BoundaryProblem(message=str(error)))
    if isinstance(error, ActorFaultedError | ActorClosedError):
        return UnavailableBoundaryError(
            problem=BoundaryProblem(message="The Actor runtime is unavailable.")
        )
    # ActorAdmissionTimeoutError and ActorReplyTimeoutError are a distinct
    # shape: the Actor is still alive, an ask just did not clear its deadline
    # -- the existing TimeoutBoundaryError already exists for exactly this.
    if isinstance(error, ActorAdmissionTimeoutError | ActorReplyTimeoutError):
        return TimeoutBoundaryError(
            problem=BoundaryProblem(message="The Actor runtime timed out.")
        )
    # The two InstanceActor/ContextActor owner-fault causes themselves. Every ask
    # *after* the fault sees ActorFaultedError (mapped above), but the one
    # request whose processing raised this sees the raw cause directly --
    # that request must not be the one gap that still reports an opaque
    # internal error.
    if isinstance(
        error, CommittedDefinitionInstallationFailed | MessageLogOperationFailed
    ):
        return UnavailableBoundaryError(
            problem=BoundaryProblem(
                message="The Instance or Context control plane is unavailable."
            )
        )
    if isinstance(error, DangerousSandboxCapabilityMissing):
        return ForbiddenBoundaryError(
            problem=BoundaryProblem(
                message=(
                    "A sandbox mode that releases isolation requires the "
                    "operator capability, which only local Run/session "
                    "execution can carry."
                )
            )
        )
    if isinstance(error, ResourceNotRegistered):
        return NotFoundBoundaryError(
            problem=BoundaryProblem(message="Resource does not exist.")
        )
    if isinstance(error, CommandIdReuseDetected):
        return IdempotencyConflictBoundaryError(
            problem=BoundaryProblem(
                message="Idempotency-Key was reused with different input.",
                detail={"command_id": str(error.command_id)},
            )
        )
    if isinstance(error, ScopedSettingsPatchRejected):
        return ValidationBoundaryError(problem=BoundaryProblem(message=str(error)))
    if isinstance(error, ValidationError):
        return ValidationBoundaryError(problem=BoundaryProblem(message=str(error)))
    if isinstance(error, LookupError):
        return NotFoundBoundaryError(problem=BoundaryProblem(message=str(error)))
    if isinstance(error, ValueError):
        return ValidationBoundaryError(problem=BoundaryProblem(message=str(error)))
    del error
    return InternalBoundaryError()


async def boundary_result[ResultT](
    operation: Callable[[], Awaitable[ResultT]],
) -> Result[ResultT, BoundaryError]:
    """Execute one adapter-facing Application operation at its exception boundary."""

    try:
        return Success(await operation())
    except Exception as error:
        return Failure(_record_and_normalize_exception(operation, error))


async def boundary_result_passthrough[ResultT](
    operation: Callable[[], Awaitable[Result[ResultT, BoundaryError]]],
) -> Result[ResultT, BoundaryError]:
    """Preserve known railway failures and normalize only mechanism exceptions."""

    try:
        return await operation()
    except Exception as error:
        return Failure(_record_and_normalize_exception(operation, error))


def _record_and_normalize_exception(
    operation: Callable[[], Awaitable[object]],
    error: Exception,
) -> BoundaryError:
    normalized_error = boundary_error_from_exception(error)
    if isinstance(normalized_error, InternalBoundaryError):
        logger.opt(exception=error).error(
            "[app.application_boundary] unexpected failure "
            "operation_location={} exception_type={} cause={!r}",
            _operation_location(operation),
            type(error).__qualname__,
            str(error),
        )
    return normalized_error


def _operation_location(operation: Callable[[], Awaitable[object]]) -> str:
    if isinstance(operation, FunctionType | MethodType):
        return operation.__qualname__
    return type(operation).__qualname__


__all__ = [
    "BoundaryAuthorization",
    "BoundaryCallContext",
    "BoundaryError",
    "BoundaryProblem",
    "BoundarySourcePlane",
    "BoundaryTraceContext",
    "ConflictBoundaryError",
    "ContextDeletedBoundaryError",
    "ForbiddenBoundaryError",
    "IdempotencyConflictBoundaryError",
    "InternalBoundaryError",
    "MutationCallContext",
    "NotFoundBoundaryError",
    "RateLimitedBoundaryError",
    "RemoteProblemKind",
    "TimeoutBoundaryError",
    "UnauthenticatedBoundaryError",
    "UnavailableBoundaryError",
    "ValidationBoundaryError",
    "authorize_operator_call",
    "boundary_error_from_exception",
    "boundary_result",
    "boundary_result_passthrough",
]
