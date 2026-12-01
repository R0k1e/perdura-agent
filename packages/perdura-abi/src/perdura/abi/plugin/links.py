"""Per-task link-map: the visible tool subset for one runtime shell.

Link visibility is no longer an authorization surface. It is a runtime
projection of the registered tool catalog after startup/runtime feature
selection, and is not a second source of truth for file/process permissions.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class LinkMap(BaseModel):
    """Per-task projection of the visible tool subset.

    Never persisted; recomputed from the runtime tool registry.
    """

    model_config = ConfigDict(frozen=True)

    visible_modules: frozenset[str] = frozenset()
    visible_top_level_tools: frozenset[str] = frozenset()
    visible_tool_qualified_names: frozenset[str] = frozenset()


__all__ = ["LinkMap"]
