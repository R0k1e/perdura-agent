from __future__ import annotations

from pathlib import Path

import pytest
from loguru import logger
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryProblem,
    BoundarySourcePlane,
    BoundaryTraceContext,
    ConflictBoundaryError,
    ForbiddenBoundaryError,
    InternalBoundaryError,
    MutationCallContext,
    NotFoundBoundaryError,
    RemoteProblemKind,
    TimeoutBoundaryError,
    UnavailableBoundaryError,
    boundary_error_from_exception,
    boundary_result,
)
from perdura.app.context_actor_access import (
    ContextNotFoundError,
    ContextRuntimeUnavailableError,
)
from perdura.app.execution.sandbox_capability import DangerousSandboxCapabilityMissing
from perdura.kernel.actor.ref import (
    ActorAdmissionTimeoutError,
    ActorClosedError,
    ActorFaultedError,
    ActorReplyTimeoutError,
)
from perdura.kernel.messaging.definition_publication import (
    CommittedDefinitionInstallationFailed,
)
from perdura.kernel.messaging.message_log import MessageLogOperationFailed
from perdura.kernel.resource.errors import ResourceNotRegistered
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CapabilityToken,
    ContextId,
    PrincipalId,
    RequestId,
    ResourceId,
)
from pydantic import ValidationError


def test_boundary_error_domain_is_complete_and_frozen() -> None:
    assert frozenset(RemoteProblemKind) == frozenset(
        {
            RemoteProblemKind.VALIDATION,
            RemoteProblemKind.UNAUTHENTICATED,
            RemoteProblemKind.FORBIDDEN,
            RemoteProblemKind.NOT_FOUND,
            RemoteProblemKind.CONTEXT_DELETED,
            RemoteProblemKind.CONFLICT,
            RemoteProblemKind.IDEMPOTENCY_CONFLICT,
            RemoteProblemKind.RATE_LIMITED,
            RemoteProblemKind.UNAVAILABLE,
            RemoteProblemKind.TIMEOUT,
            RemoteProblemKind.INTERNAL,
        }
    )
    error = ConflictBoundaryError(
        problem=BoundaryProblem(
            message="The operation conflicts with current state.",
            detail={"state": "running"},
        )
    )

    with pytest.raises(ValidationError, match="frozen"):
        # Intentionally statically invalid: this assignment exists to prove the
        # frozen model rejects it at runtime, which pytest.raises captures below.
        error.problem = BoundaryProblem(message="changed")  # ty: ignore[invalid-assignment]


def test_query_and_mutation_contexts_make_idempotency_authority_explicit() -> None:
    call = BoundaryCallContext(
        request_id=RequestId("request-1"),
        principal_id=PrincipalId("principal-1"),
        capabilities=frozenset(
            {
                CapabilityToken("jobs:write"),
                CapabilityToken("channels:read"),
            }
        ),
        source_plane=BoundarySourcePlane.PUBLIC,
        trace_context=BoundaryTraceContext(
            traceparent="00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0be902b7-01",
            tracestate="vendor=value",
        ),
    )
    context = MutationCallContext(
        call=call,
        idempotency_key=IdempotencyKey("operation-1"),
    )

    assert context.idempotency_key == IdempotencyKey("operation-1")
    assert context.call.source_plane is BoundarySourcePlane.PUBLIC
    assert context.call.trace_context.tracestate == "vendor=value"
    with pytest.raises(ValidationError, match="frozen"):
        # Intentionally statically invalid: this assignment exists to prove the
        # frozen model rejects it at runtime, which pytest.raises captures below.
        context.idempotency_key = IdempotencyKey("operation-2")  # ty: ignore[invalid-assignment]


def test_query_context_cannot_represent_an_idempotency_key() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        # Intentionally statically invalid: `idempotency_key` is not a parameter
        # of BoundaryCallContext (extra="forbid"); this proves the query context
        # rejects it at runtime, which pytest.raises captures below.
        BoundaryCallContext(
            request_id=RequestId("request-1"),
            idempotency_key=IdempotencyKey("operation-1"),  # ty: ignore[unknown-argument]
            principal_id=None,
            capabilities=frozenset(),
            source_plane=BoundarySourcePlane.PUBLIC,
            trace_context=BoundaryTraceContext(),
        )


def test_boundary_source_plane_covers_every_inbound_plane_once() -> None:
    assert frozenset(BoundarySourcePlane) == frozenset(
        {
            BoundarySourcePlane.PUBLIC,
            BoundarySourcePlane.DASHBOARD,
            BoundarySourcePlane.INGRESS,
            BoundarySourcePlane.BRIDGE,
            BoundarySourcePlane.HOST,
            BoundarySourcePlane.LOCAL_CLI,
        }
    )


def test_internal_failure_does_not_expose_mechanism_detail() -> None:
    error = boundary_error_from_exception(RuntimeError("database password leaked"))

    assert isinstance(error, InternalBoundaryError)
    assert error.kind is RemoteProblemKind.INTERNAL
    assert error.message == "The application operation failed."


@pytest.mark.anyio
async def test_unexpected_failure_is_recorded_once_with_boundary_context() -> None:
    records: list[object] = []
    sink_id = logger.add(records.append)

    async def update_timezone() -> None:
        raise RuntimeError("settings store unavailable")

    try:
        with logger.contextualize(request_id="request-1"):
            await boundary_result(update_timezone)
    finally:
        logger.remove(sink_id)

    matching = [
        message.record
        for message in records
        if "[app.application_boundary] unexpected failure" in message.record["message"]
    ]
    assert len(matching) == 1
    assert matching[0]["extra"]["request_id"] == "request-1"
    assert "update_timezone" in matching[0]["message"]
    assert "RuntimeError" in matching[0]["message"]


def test_known_missing_context_is_preserved_without_exposing_mechanism_detail() -> None:
    error = boundary_error_from_exception(ContextNotFoundError(ContextId("context-1")))

    assert isinstance(error, NotFoundBoundaryError)
    assert error.problem.message == "Context does not exist."
    assert error.problem.detail == {"context_id": "context-1"}


def test_unavailable_context_runtime_preserves_owner_identity() -> None:
    error = boundary_error_from_exception(
        ContextRuntimeUnavailableError(ContextId("context-1"))
    )

    assert isinstance(error, UnavailableBoundaryError)
    assert error.problem.message == "Context owner is temporarily unavailable."
    assert error.problem.detail == {"context_id": "context-1"}


def test_a_faulted_actor_is_unavailable_not_internal() -> None:
    error = boundary_error_from_exception(
        ActorFaultedError("JobActor is faulted and rejects new asks; cause=...")
    )

    assert isinstance(error, UnavailableBoundaryError)


def test_a_closed_actor_is_unavailable_not_internal() -> None:
    error = boundary_error_from_exception(
        ActorClosedError("JobActor is closed and rejects new asks")
    )

    assert isinstance(error, UnavailableBoundaryError)


def test_an_actor_admission_timeout_is_a_timeout_not_internal() -> None:
    error = boundary_error_from_exception(
        ActorAdmissionTimeoutError("JobActor mailbox admission timed out")
    )

    assert isinstance(error, TimeoutBoundaryError)


def test_an_actor_reply_timeout_is_a_timeout_not_internal() -> None:
    error = boundary_error_from_exception(
        ActorReplyTimeoutError("JobActor reply timed out")
    )

    assert isinstance(error, TimeoutBoundaryError)


def test_a_message_log_operation_failure_is_unavailable_not_internal() -> None:
    """The request whose processing raised the fault must not be the gap.

    Every ask *after* a InstanceActor/ContextActor owner fault sees
    ``ActorFaultedError`` (already mapped above), but the one request whose
    processing actually raised sees this cause directly.
    """

    error = boundary_error_from_exception(
        MessageLogOperationFailed(
            location="SQLiteMessageLog.commit_batch",
            path=Path("/tmp/domain.db"),
            reason="IntegrityError: injected",
        )
    )

    assert isinstance(error, UnavailableBoundaryError)


def test_a_definition_installation_failure_is_unavailable_not_internal() -> None:
    error = boundary_error_from_exception(
        CommittedDefinitionInstallationFailed("a prevalidated publication failed")
    )

    assert isinstance(error, UnavailableBoundaryError)


@pytest.mark.anyio
async def test_missing_dangerous_sandbox_capability_is_forbidden_not_internal() -> None:
    """DangerousSandboxCapabilityMissing still maps to a forbidden boundary error.

    full-access does not raise it and does not require a capability. The mapping
    stays so a caller sees a clear rejection rather than an opaque internal failure.
    """

    records: list[object] = []
    sink_id = logger.add(records.append)

    async def start_dangerous_run() -> None:
        raise DangerousSandboxCapabilityMissing(
            "run_use_case.py:RunApplicationService._start: dangerous_skip "
            "requires the operator capability"
        )

    try:
        result = await boundary_result(start_dangerous_run)
    finally:
        logger.remove(sink_id)

    error = result.failure()
    assert isinstance(error, ForbiddenBoundaryError)
    assert all(
        "[app.application_boundary] unexpected failure" not in message.record["message"]
        for message in records
    )


@pytest.mark.anyio
async def test_missing_owned_resource_is_not_found_without_internal_logging() -> None:
    records: list[object] = []
    sink_id = logger.add(records.append)

    async def read_resource() -> None:
        raise ResourceNotRegistered(
            resource_id=ResourceId("resource-1"),
            scope="job:job-1",
        )

    try:
        result = await boundary_result(read_resource)
    finally:
        logger.remove(sink_id)

    error = result.failure()
    assert isinstance(error, NotFoundBoundaryError)
    assert error.problem.message == "Resource does not exist."
    assert error.problem.detail is None
    assert all(
        "[app.application_boundary] unexpected failure" not in message.record["message"]
        for message in records
    )
