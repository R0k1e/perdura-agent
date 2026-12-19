"""The Job change fact's projection.

The projection states each line in the vocabulary the Agent reads that thing
in and carries no runtime identifier: the `context_id` a Task-scope Plugin line
holds and the `owner_context_id` a Work line holds are admission inputs,
never rendered text.
"""

from __future__ import annotations

from typing import assert_never

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    normalize_agent_visible_data,
)
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    ContextChangeKind,
    ContextChangeLine,
    ContextMetadataChangeLine,
    PluginChangeLine,
    PluginChangeScope,
    WorkChangeLine,
    WorkChangeTransition,
)
from perdura.primitive.identities import PluginName
from pydantic import (
    BaseModel,
    ConfigDict,
)


class ContextChangeEntry(BaseModel):
    """One rendered Job-scope change.

    `change` is the line's own kind; the remaining fields are the ones that
    kind states, and a kind that states none renders none.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    change: ContextChangeKind
    plugin: PluginName | None = None
    scope: PluginChangeScope | None = None
    transition: WorkChangeTransition | None = None
    goal: str | None = None


class ContextChangedProjection(BaseModel):
    """The Agent-visible shape of one Job command's consequence."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lines: tuple[ContextChangeEntry, ...]


def _project_line(line: ContextChangeLine) -> ContextChangeEntry:
    match line:
        case ContextMetadataChangeLine():
            return ContextChangeEntry(change=line.kind)
        case PluginChangeLine():
            return ContextChangeEntry(
                change=line.kind,
                plugin=line.plugin,
                scope=line.scope,
            )
        case WorkChangeLine():
            return ContextChangeEntry(
                change=line.kind,
                transition=line.transition,
                goal=line.goal,
            )
        case _:
            assert_never(line)


def _job_changed(message: Message, *, location: str) -> ContextChanged:
    return require_closed_frozen_model_instance(
        message.data,
        model_type=ContextChanged,
        location=location,
    )


class ContextChangedPresentation:
    """Project the typed Context change lines through their registered guides."""

    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        if message.meta.name != CONTEXT_CHANGED:
            raise ValueError(
                "ContextChangedPresentation: expected job.changed; "
                f"name={message.meta.name!r}"
            )
        payload = _job_changed(message, location="job.job_change.projection")
        projection = ContextChangedProjection(
            lines=tuple(_project_line(line) for line in payload.lines)
        )
        return AgentVisibleMessageProjection(
            data=normalize_agent_visible_data(projection)
        )


__all__ = [
    "ContextChangeEntry",
    "ContextChangedPresentation",
    "ContextChangedProjection",
]
