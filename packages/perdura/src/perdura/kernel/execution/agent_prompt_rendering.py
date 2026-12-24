"""Bounded rendering helpers for Agent prompt projections."""

from __future__ import annotations

from perdura.abi.notice.message_transform import (
    AgentVisibleMessageMemoryHit,
)
from perdura.kernel.execution.agent_prompt_data_plane_rendering import (
    build_data_plane_sections,
    render_data_plane_sections,
)
from perdura.kernel.execution.observation_render import to_single_line

# Re-exported unchanged: every existing importer of the Data Plane rendering
# pair keeps reading it from this module's own path
# (`agent_prompt_data_plane_rendering.py`).
__all__ = [
    "MAILBOX_WINDOW_JUMP_GUIDE",
    "build_data_plane_sections",
    "render_data_plane_sections",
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


# The exact meta fields the rendering prints, in order. Named rather than
# derived by removing keys from a dump, so a field added to
# AgentVisibleMessageMeta later is absent from the rendering until someone
# names it here (IDENTIFIER-POLICY-001). message_id and caused_by are
# deliberately not among them: message_id's address is this item's own
# coordinate, and caused_by is execution provenance rather than context.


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
