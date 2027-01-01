"""The one title every surface shows for a Context.

Use the recorded title when present. The Personal Context displays Perdura
when its title is missing or still seeded. Other untitled Contexts display a
clipped instructions or their identifier.
"""

from __future__ import annotations

from perdura.abi.context import ContextTitleSource
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import ContextMetadata
from perdura.primitive.identities import ContextId
from perdura.primitive.text import clip_cell

CONTEXT_TITLE_MAX_CHARS = 80
PERSONAL_CONTEXT_SEEDED_TITLE = "Personal"


def project_context_title(
    context_id: ContextId,
    layer: AgentRole,
    title: str | None,
    title_source: ContextTitleSource,
    instructions: str,
) -> str:
    if layer is AgentRole.PERSONAL and (
        title is None
        or (
            title == PERSONAL_CONTEXT_SEEDED_TITLE
            and title_source is ContextTitleSource.UNKNOWN
        )
    ):
        return "Perdura"
    if title is not None:
        return title
    clipped = clip_cell(" ".join(instructions.split()), CONTEXT_TITLE_MAX_CHARS)
    return clipped or str(context_id)


def context_display_title(record: ContextMetadata) -> str:
    return project_context_title(
        record.context_id,
        record.layer,
        record.title,
        record.title_source,
        record.instructions,
    )


__all__ = [
    "CONTEXT_TITLE_MAX_CHARS",
    "PERSONAL_CONTEXT_SEEDED_TITLE",
    "context_display_title",
    "project_context_title",
]
