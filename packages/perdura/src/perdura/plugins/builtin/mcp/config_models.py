"""MCP configuration and launch models owned by the builtin runtime."""

from __future__ import annotations

from enum import StrEnum

from perdura.abi.plugin.ownership import OwnerScopeKind
from pydantic import BaseModel, ConfigDict, Field


class MCPServerOrigin(StrEnum):
    OWNERLESS = "ownerless"
    PACKAGE = "package"


class MCPServerStatus(StrEnum):
    AVAILABLE = "available"
    NEEDS_AUTHORIZATION = "needs_authorization"


class MCPServerDescriptor(BaseModel):
    """One effective MCP connection entry visible to the Agent."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    connect_id: str = Field(min_length=1)
    description: str = ""
    origin: MCPServerOrigin
    plugin_name: str | None = None
    scope: OwnerScopeKind
    status: MCPServerStatus


__all__ = [
    "MCPServerDescriptor",
    "MCPServerOrigin",
    "MCPServerStatus",
]
