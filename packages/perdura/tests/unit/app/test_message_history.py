"""Definition-independent history retains its actor owner and operator caller."""

import pytest
from perdura.abi.notice.message_history import MessageHistoryPage
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    UnauthenticatedBoundaryError,
)
from perdura.app.message_history import MessageHistoryUseCases
from perdura.primitive.identities import ContextId, LogPosition, PrincipalId, RequestId


class Reads:
    def __init__(self):
        self.context_id = None

    async def instance(self, call, *, after, limit):
        return MessageHistoryPage(records=(), next_after_position=None)

    async def context(self, call, context_id, *, after, limit):
        self.context_id = context_id
        if context_id != ContextId("retained"):
            raise LookupError("Context not found")
        return MessageHistoryPage(records=(), next_after_position=None)


OPERATOR = PrincipalId("operator")


def call(principal=OPERATOR):
    return BoundaryCallContext(
        request_id=RequestId("history"),
        principal_id=principal,
        source_plane=BoundarySourcePlane.DASHBOARD,
        capabilities=frozenset(),
        trace_context=BoundaryTraceContext(),
    )


@pytest.mark.anyio
async def test_history_keeps_empty_success_distinct_from_missing_owner_and_no_authority():
    reads = Reads()
    queries = MessageHistoryUseCases(reads)
    empty = (
        await queries.context(
            call(), ContextId("retained"), after=LogPosition(0), limit=50
        )
    ).unwrap()
    assert empty.records == ()
    assert reads.context_id == ContextId("retained")
    missing = await queries.context(
        call(), ContextId("missing"), after=LogPosition(0), limit=50
    )
    assert missing.failure().problem.message
    denied = await queries.instance(call(None), after=LogPosition(0), limit=50)
    assert isinstance(denied.failure(), UnauthenticatedBoundaryError)
    invalid = await queries.context(
        call(), ContextId("retained"), after=LogPosition(0), limit=201
    )
    assert invalid.failure().problem.message
