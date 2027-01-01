"""Count persisted reads beneath the existing native query protocols."""

from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.primitive.identities import (
    RequestId,
)


def call_context() -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId("long-context-read"),
        principal_id="local:operator",
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.DASHBOARD,
        trace_context=BoundaryTraceContext(),
    )
