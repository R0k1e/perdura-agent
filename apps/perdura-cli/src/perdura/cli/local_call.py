"""How a command calls the local application, and how it words a refusal."""

from __future__ import annotations

from uuid import uuid4

from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundarySourcePlane,
    BoundaryTraceContext,
    InternalBoundaryError,
    MutationCallContext,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import PrincipalId, RequestId


def local_call_context() -> BoundaryCallContext:
    """One fresh call identity for one call of the local application."""

    return BoundaryCallContext(
        request_id=RequestId(uuid4().hex),
        principal_id=PrincipalId("local-cli"),
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.LOCAL_CLI,
        trace_context=BoundaryTraceContext(),
    )


def local_mutation_context(idempotency_key: str | None = None) -> MutationCallContext:
    """One mutating call; a caller that states no key asks for a new effect."""

    return MutationCallContext(
        call=local_call_context(),
        idempotency_key=IdempotencyKey(
            uuid4().hex if idempotency_key is None else idempotency_key
        ),
    )


def boundary_error_message(error: BoundaryError) -> str:
    if isinstance(error, InternalBoundaryError):
        return error.message
    return error.problem.message


__all__ = [
    "boundary_error_message",
    "local_call_context",
    "local_mutation_context",
]
