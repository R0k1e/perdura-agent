"""Public list of every Context with the Agent layer that runs it."""

from perdura.abi.context import ContextLifecycle
from perdura.abi.tool.availability import AgentRole
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict


class PublicContextListItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    parent_context_id: ContextId | None
    # Personal at the root, a workspace beneath it, a worker (`child`) below.
    layer: AgentRole
    title: str | None
    instructions: str
    lifecycle: ContextLifecycle


class PublicContextListView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    items: tuple[PublicContextListItem, ...]


__all__ = ["PublicContextListItem", "PublicContextListView"]
