"""The one rule that keeps every open Context under open ancestors."""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.abi.context import ContextLifecycle
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.models import ContextRecord
from perdura.primitive.identities import ContextId


@unique
class ContextLifecycleRefusalReason(StrEnum):
    """Which Context of a lineage refused a transition by not being open."""

    CONTEXT_NOT_OPEN = "context_not_open"
    ANCESTOR_NOT_OPEN = "ancestor_not_open"


class ContextLifecycleRefused(ContextCommandRefused):
    """A transition needs an open Context, and `context_id` is not open."""

    def __init__(
        self,
        *,
        reason: ContextLifecycleRefusalReason,
        context_id: ContextId,
        lifecycle: ContextLifecycle,
    ) -> None:
        self.reason = reason
        self.context_id = context_id
        self.lifecycle = lifecycle
        super().__init__(
            f"{reason.value}: Context {context_id} is {lifecycle.value}"
            if reason is ContextLifecycleRefusalReason.CONTEXT_NOT_OPEN
            else f"{reason.value}: ancestor Context {context_id} is {lifecycle.value}"
        )

    @property
    def agent_sentence(self) -> str:
        if self.reason is ContextLifecycleRefusalReason.CONTEXT_NOT_OPEN:
            return (
                f"That Agent is {self.lifecycle.value}, so it accepts no work or "
                "messages; nothing was changed."
            )
        return (
            f"An Agent this one belongs to is {self.lifecycle.value}, so nothing "
            "under it accepts work or messages; nothing was changed."
        )


def require_open_ancestors(ancestors: tuple[ContextRecord, ...]) -> None:
    """Refuse when any ancestor, nearest first, is not open."""

    for node in reversed(ancestors):
        if node.lifecycle is not ContextLifecycle.OPEN:
            raise ContextLifecycleRefused(
                reason=ContextLifecycleRefusalReason.ANCESTOR_NOT_OPEN,
                context_id=node.context_id,
                lifecycle=node.lifecycle,
            )


def require_open_context(record: ContextRecord) -> None:
    """Refuse when the addressed Context itself is not open."""

    if record.lifecycle is not ContextLifecycle.OPEN:
        raise ContextLifecycleRefused(
            reason=ContextLifecycleRefusalReason.CONTEXT_NOT_OPEN,
            context_id=record.context_id,
            lifecycle=record.lifecycle,
        )


def require_open_lineage(nodes: tuple[ContextRecord, ...]) -> None:
    """Refuse a lineage whose owner (last node) or any ancestor is not open.

    The owner is checked first, so a closed target is reported as itself
    rather than as an ancestor of nothing.
    """

    require_open_context(nodes[-1])
    require_open_ancestors(nodes[:-1])


__all__ = [
    "ContextLifecycleRefusalReason",
    "ContextLifecycleRefused",
    "require_open_ancestors",
    "require_open_context",
    "require_open_lineage",
]
