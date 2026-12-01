"""The Job change fact's projection and its one guide contributor.

The projection states each line in the vocabulary the Agent reads that thing
in and carries no runtime identifier: the `context_id` a Task-scope Plugin line
holds and the `owner_context_id` a Work line holds are admission and wake inputs,
never rendered text. The guide reads the canonical lines and runs the bodies
that were bound to the retired names, unchanged.
"""

from __future__ import annotations

from typing import assert_never

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    MessageGuideContribution,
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
from perdura.kernel.context.work.tool_guide import (
    work_wait_deadline_noticed_guides,
    work_wait_resolved_guides,
)
from perdura.primitive.identities import PluginName
from pydantic import (
    BaseModel,
    ConfigDict,
)

CONTEXT_CHANGE_CONTRIBUTOR_ID = "job-change-next-call"

CONTEXT_CHANGE_GUIDE_RULE = "Work wait lines state the WorkItem transitions now available; other changes add no next call."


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
    wake_reason: str | None = None
    item: str | None = None
    settled_handles: tuple[str, ...] | None = None


class ContextChangedProjection(BaseModel):
    """The Agent-visible shape of one Job command's consequence."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lines: tuple[ContextChangeEntry, ...]


def _project_line(
    line: ContextChangeLine,
    context: AgentViewContext,
) -> ContextChangeEntry:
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
                item=next(
                    (
                        name.public_path
                        for name in context.handle_names
                        if name.identity_value("work_item_id") == line.work_item_id
                    ),
                    None,
                ),
                settled_handles=tuple(
                    f"{name.public_path}: {result.outcome.value}"
                    for result in context.handle_results
                    if result.message_id in line.resolution_ids
                    and result.outcome is not None
                    for name in context.handle_names
                    if (
                        name.identity_value("operation_id") == result.operation_id
                        or (
                            result.context_id is not None
                            and name.identity_value("context_id") == result.context_id
                        )
                    )
                )
                or None,
                wake_reason=(
                    None if line.wake_reason is None else line.wake_reason.value
                ),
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
            lines=tuple(_project_line(line, context) for line in payload.lines)
        )
        return AgentVisibleMessageProjection(
            data=normalize_agent_visible_data(projection)
        )


def _line_guides(line: ContextChangeLine, context: AgentViewContext) -> tuple[str, ...]:
    match line:
        case ContextMetadataChangeLine() | PluginChangeLine():
            return ()
        case WorkChangeLine():
            if line.transition is WorkChangeTransition.WAIT_RESOLVED:
                return work_wait_resolved_guides(context)
            if line.transition is WorkChangeTransition.WAIT_DEADLINE_NOTICED:
                return work_wait_deadline_noticed_guides(context)
            return ()
        case _:
            assert_never(line)


def job_change_guide(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """Every next call this fact's own lines already determine."""

    if message.meta.name != CONTEXT_CHANGED:
        return ()
    payload = _job_changed(message, location="job.job_change.guide")
    guides: list[str] = []
    for line in payload.lines:
        guides.extend(_line_guides(line, context))
    return tuple(guides)


def context_change_guide_contribution() -> MessageGuideContribution:
    return MessageGuideContribution(
        target=CONTEXT_CHANGED,
        contributor_id=CONTEXT_CHANGE_CONTRIBUTOR_ID,
        contributor=job_change_guide,
        injection_rule=CONTEXT_CHANGE_GUIDE_RULE,
    )


__all__ = [
    "CONTEXT_CHANGE_CONTRIBUTOR_ID",
    "CONTEXT_CHANGE_GUIDE_RULE",
    "ContextChangeEntry",
    "ContextChangedPresentation",
    "ContextChangedProjection",
    "context_change_guide_contribution",
    "job_change_guide",
]
