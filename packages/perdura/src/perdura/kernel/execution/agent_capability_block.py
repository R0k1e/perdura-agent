"""Rendering of the static Capabilities block one Agent prompt carries.

Split out of ``agent_prompt`` along its own seam: everything here answers one
question -- how the capability inventory a prompt declares is written down --
and nothing here reads a mailbox, a turn, or a data-plane observation. The
module's one public function is what ``render_agent_prompt`` calls to build
``AgentPromptSnapshot.static_prompt_content``; the catalog lines are the
folded rendering ``perdura.abi.tool.catalog.render_capability_catalog`` also
gives the unqualified ``man()`` index.

"""

from __future__ import annotations

from perdura.abi.notice.agent_context import AgentDataPlane, AgentDefinition
from perdura.abi.tool.catalog import render_capability_catalog


def render_static_prompt(
    definition: AgentDefinition, *, data_plane: AgentDataPlane
) -> str:
    authored = "\n\n".join(definition.base_instructions)
    capability_rows = render_capability_catalog(definition.capabilities)
    capability_parts = tuple(
        part
        for part in (
            definition.capability_instruction,
            "\n".join(capability_rows),
        )
        if part
    )
    capabilities = "\n\n".join(capability_parts)
    sections = [authored] if authored else []
    if capabilities:
        sections.append(f"[Capabilities]\n{capabilities}")
    return "\n\n".join(sections)


__all__ = ["render_static_prompt"]
