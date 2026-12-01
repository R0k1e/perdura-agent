"""Dashboard DTOs for operator-owned remote MCP authorization."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class McpOAuthBeginRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    client_id: str = Field(min_length=1)
    client_id_metadata_document: str | None = None
    scopes: tuple[str, ...] = ()


class McpOAuthStepUpRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    scopes: tuple[str, ...] = ()


__all__ = ["McpOAuthBeginRequest", "McpOAuthStepUpRequest"]
