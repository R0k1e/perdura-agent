"""Public list of every Context with the Agent layer that runs it."""

from perdura.abi.context import ContextLifecycle
from perdura.abi.observability import ContextOwnerFailure, ContextUnavailableCause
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


class PublicUnavailableContext(BaseModel):
    """A Context a list leaves out of its items because it cannot open."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    parent_context_id: ContextId | None
    layer: AgentRole
    title: str | None
    # The one that cannot open: this Context or one above it.
    unavailable_context_id: ContextId
    cause: ContextUnavailableCause | None
    failure: ContextOwnerFailure | None
    plugins: tuple[str, ...]


class PublicContextListView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    items: tuple[PublicContextListItem, ...]
    # Left out of the answer while every Context opens.
    unavailable: tuple[PublicUnavailableContext, ...] = ()


__all__ = [
    "PublicContextListItem",
    "PublicContextListView",
    "PublicUnavailableContext",
]
