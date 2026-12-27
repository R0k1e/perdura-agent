"""The names of the Tools one Agent sees, as a package of v0.1.4 states them.

No Host interface takes or gives one; which Tools an Agent sees is decided by
their declared availability.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class LinkMap(BaseModel):
    """Modules, top-level Tools and `module.tool` names that are visible."""

    model_config = ConfigDict(frozen=True)

    visible_modules: frozenset[str] = frozenset()
    visible_top_level_tools: frozenset[str] = frozenset()
    visible_tool_qualified_names: frozenset[str] = frozenset()


__all__ = ["LinkMap"]
