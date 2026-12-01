"""The Skills and MCP servers effective for one Task when it starts.

Resolved by the impure caller at first admission and carried on `StartTask`,
so the opening message states what `skill.list()` and `mcp.list()` would answer
at that moment without the kernel reading a package or a configuration.
Each list is bounded and states how many it left out.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

CAPABILITY_LIST_LIMIT = 24


class BoundSkill(BaseModel):
    """One effective Skill the Task has not activated, with its own description."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    description: str = ""


class BoundMcpServer(BaseModel):
    """One effective MCP server and whether it can be called now."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    connect_id: str = Field(min_length=1)
    description: str = ""
    can_be_called: bool


class RunBoundCapabilityListing(BaseModel):
    """What is effective for one Task at its start, bounded."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    skills: tuple[BoundSkill, ...] = ()
    skills_not_listed: int = Field(default=0, ge=0)
    mcp_servers: tuple[BoundMcpServer, ...] = ()
    mcp_servers_not_listed: int = Field(default=0, ge=0)


__all__ = [
    "CAPABILITY_LIST_LIMIT",
    "BoundMcpServer",
    "BoundSkill",
    "RunBoundCapabilityListing",
]
