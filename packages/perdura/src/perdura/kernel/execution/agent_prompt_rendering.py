"""Bounded rendering helpers for Agent prompt projections."""

from __future__ import annotations

from perdura.abi.json import JsonObject
from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentCapabilityMember,
    AgentContext,
    AgentDefinition,
)
from perdura.abi.notice.message_transform import (
    AgentVisibleMessageMemoryHit,
)
from perdura.abi.tool.agent_handle import (
    CONTEXT_SEARCH_HANDLE_TYPE,
    CONTEXT_SEARCH_METHOD,
)
from perdura.kernel.execution.agent_prompt_data_plane_rendering import (
    build_data_plane_sections,
    render_data_plane_sections,
)
from perdura.kernel.execution.agent_prompt_namespace_rendering import python_literal
from perdura.kernel.execution.observation_render import to_single_line
from perdura.primitive.identities import StepSeq

# Re-exported unchanged: every existing importer of the Data Plane rendering
# pair keeps reading it from this module's own path
# (`agent_prompt_data_plane_rendering.py`).
__all__ = [
    "MAILBOX_WINDOW_JUMP_GUIDE",
    "build_data_plane_sections",
    "declares_history_search",
    "mailbox_coordinates",
    "mailbox_window_jumped",
    "render_data_plane_sections",
    "render_guide_lines",
]


MAILBOX_WINDOW_JUMP_GUIDE = (
    "# guide\n"
    "Older turns have left the rendered window. This Step's mailbox items "
    "remain. Read a dropped item with me.mailbox[step][i]. Retrieve dropped code "
    "with await me.context.search('<words>', plane='code'), or dropped output "
    "with plane='observation'. Retrieve earlier evidence rather than re-running it."
)
# The same guide when exact history outside the retained window is not readable.
# It does not offer a dropped mailbox coordinate or a search of dropped code.


def declares_history_search(definition: AgentDefinition) -> bool:
    """Whether this run's capabilities declare the Context history search."""

    def declares(capability: AgentCapability | AgentCapabilityMember) -> bool:
        return (
            capability.name == CONTEXT_SEARCH_HANDLE_TYPE
            and any(
                member.name == CONTEXT_SEARCH_METHOD for member in capability.members
            )
        ) or any(declares(member) for member in capability.members)

    return any(declares(capability) for capability in definition.capabilities)


def mailbox_window_jumped(
    prior_turns: tuple[object, ...],
    retained_turns: tuple[object, ...],
) -> bool:
    """True when this Step dropped more than one oldest retained turn.

    A jumping floor holds, then advances by more than one Step; a sliding
    window that drops a single oldest turn is not a jump and must not
    annotate every later Mailbox.
    """

    if not prior_turns:
        return False
    if not retained_turns:
        return True
    oldest_prior = getattr(prior_turns[0], "step_index", None)
    oldest_retained = getattr(retained_turns[0], "step_index", None)
    if oldest_prior is None or oldest_retained is None:
        return False
    return int(oldest_retained) > int(oldest_prior) + 1


def _mailbox_coordinate(step_index: StepSeq, message_index: int) -> str:
    return f"me.mailbox[{int(step_index)}][{message_index}]"


def mailbox_coordinates(
    context: AgentContext, *, step_index: StepSeq
) -> dict[str, str]:
    """Every MessageId this rendering can state a coordinate for.

    Only this Step's own items: a coordinate is an expression that reads an
    item, and the renderer is handed no recorded prior mailbox to address one
    in. A `reply_to` that resolves to nothing here prints no pair at all,
    because a bare MessageId is exactly what IDENTIFIER-POLICY-002 forbids.
    """

    return {
        str(message.meta.message_id): _mailbox_coordinate(step_index, message_index)
        for message_index, message in enumerate(context.visible_messages)
    }


# The exact meta fields the rendering prints, in order. Named rather than
# derived by removing keys from a dump, so a field added to
# AgentVisibleMessageMeta later is absent from the rendering until someone
# names it here (IDENTIFIER-POLICY-001). message_id and caused_by are
# deliberately not among them: message_id's address is this item's own
# coordinate, and caused_by is execution provenance rather than context.


def render_guide_lines(values: tuple[str, ...] | tuple[JsonObject, ...]) -> list[str]:
    if not values:
        return []
    return [
        "# guide",
        *(
            to_single_line(value if isinstance(value, str) else python_literal(value))
            for value in values
        ),
    ]


def render_memory_lines(
    hits: tuple[AgentVisibleMessageMemoryHit, ...],
) -> list[str]:
    if not hits:
        return []
    return [
        "# memory",
        *(
            to_single_line(
                f"path={hit.path} "
                f"score={round(hit.score, 2)} "
                f"title={hit.title} tags={','.join(hit.tags)}"
                f"{''.join(f' [{marker}]' for marker in hit.markers)} "
                f"excerpt={hit.excerpt}"
            )
            for hit in hits
        ),
    ]
