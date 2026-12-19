from __future__ import annotations

from perdura.abi.notice.agent_context import (
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSectionKind,
    TimezonePolicy,
)
from perdura.primitive.identities import ContextId


def empty_agent_data_plane() -> AgentDataPlane:
    return AgentDataPlane(
        context=AgentDataPlaneContext(
            context_id=ContextId("context-test"), instructions="Test"
        ),
        skills=(),
        timezone_policy=TimezonePolicy(),
    )


def empty_namespace_observation() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(),
        variable_memory_total_bytes=0,
    )


def memory_index_body(plane: AgentDataPlane) -> str | None:
    """The Memory Index contribution's body, or None when the plane carries none.

    The Memory index reaches the Data Plane as one declared contribution among
    others, so a reader selects it by kind rather than by field. A Job whose
    memory surface produced nothing contributes no block at all, which is the
    None this returns.
    """

    bodies = [
        contribution.body
        for contribution in plane.contributions
        if contribution.kind is AgentDataPlaneSectionKind.MEMORY_INDEX
    ]
    if not bodies:
        return None
    if len(bodies) > 1:
        raise ValueError(
            "memory_index_body: the Data Plane must carry at most one Memory "
            f"Index contribution; found {len(bodies)}"
        )
    return bodies[0]


__all__ = [
    "empty_agent_data_plane",
    "empty_namespace_observation",
    "memory_index_body",
]
