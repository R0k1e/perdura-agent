"""Public Context creation requests and receipts."""

from typing import Self

from perdura.abi.execution.context_creation import (
    ContextCreationDeclarations,
)
from perdura.abi.json import JsonObject
from perdura.abi.tool.availability import AgentRole
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.primitive.identities import ChannelId, ContextId
from pydantic import BaseModel, ConfigDict, Field, model_validator

# Declarations a Personal delivery keeps from its request: Personal runs the
# Task under its own settings, so every other declaration must stay unset.
_PERSONAL_REQUIRED_DECLARATIONS = frozenset({"layer", "model_id", "mcp_servers"})


class ContextCreateSpec(ContextCreationDeclarations):
    # An existing Host folder the workspace works in; omitted for its own one.
    folder: str | None = Field(default=None, min_length=1)
    # The Agent layer that runs the Task. `workspace` creates a workspace that
    # runs it; `child` creates an empty workspace that runs no Agent and the
    # Task's worker under it; `personal` sends the Task to the existing
    # Personal as a message and creates nothing.
    layer: AgentRole = AgentRole.WORKSPACE

    @model_validator(mode="after")
    def _personal_takes_only_the_task(self) -> Self:
        if self.layer is not AgentRole.PERSONAL:
            return self
        if self.mcp_servers:
            raise ValueError("A Task sent to Personal declares no MCP servers")
        declared = tuple(
            name
            for name, field in type(self).model_fields.items()
            if name not in _PERSONAL_REQUIRED_DECLARATIONS
            and getattr(self, name) != field.get_default(call_default_factory=True)
        )
        if declared:
            raise ValueError(
                "A Task sent to Personal runs under Personal's own declarations; "
                f"remove {', '.join(declared)}"
            )
        return self


class ContextCreateRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    goal: str = Field(min_length=1)
    args: JsonObject = Field(default_factory=dict, json_schema_extra={"default": {}})
    spec: ContextCreateSpec

    @model_validator(mode="after")
    def _personal_takes_no_arguments(self) -> Self:
        if self.spec.layer is AgentRole.PERSONAL and self.args:
            raise ValueError("A Task sent to Personal is a message and takes no args")
        return self


class ContextCreated(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    channel_id: ChannelId
    message_cursor: MessageLogCursor


__all__ = [
    "ContextCreateRequest",
    "ContextCreateSpec",
    "ContextCreated",
]
