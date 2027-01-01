"""A Context read observation, never an authorization or routing authority.

It carries no Context title and no Run name: those are labels for people,
and recording one changes nothing the Agent reads. A subscription may carry
the short name recorded when it was registered. That name is not a Context
title or a Run name, and it does not change when the subscription fires.
"""

from perdura.abi.context import ContextLifecycle, ResultRef
from perdura.abi.deferred_model import DeferredBoundaryModel
from perdura.abi.execution.code_run_notify import CodeRunNotify
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSubscriptionOrigin,
    FileEventSource,
    FilesystemWatchSource,
    MessageEventSource,
    RuntimeEventSourceSpec,
    SubscriptionId,
    SubscriptionName,
    TimerAtSource,
    TimerCronSource,
    TimerEverySource,
    WorkItemEventSource,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.result_reference import ResultVersionRef
from perdura.abi.temporal import render_iso_timestamp
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    WorkItemId,
)
from pydantic import ConfigDict, Field


class ContextWorkObservation(DeferredBoundaryModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    goal: str
    done_when: tuple[str, ...]
    phase: str
    references: tuple[MessageId, ...]


class ContextSubscriptionObservation(DeferredBoundaryModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    subscription_id: SubscriptionId
    source: RuntimeEventSourceSpec
    action: EventFunctionAction | None = None
    notify: CodeRunNotify = CodeRunNotify.ON_FAILURE
    origin: EventSubscriptionOrigin
    fire_count: int = Field(ge=0)
    next_fire_at: OccurredAt | None
    name: SubscriptionName = None
    # Why its function does not read; `action` is None then.
    unreadable: str | None = Field(default=None, exclude_if=lambda value: value is None)


class UnreadableSubscription(DeferredBoundaryModel):
    """A subscription whose own stored row is damaged, and why. It fires nothing."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    subscription_id: SubscriptionId
    unreadable: str


class ContextResultObservation(DeferredBoundaryModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    ref: ResultVersionRef | ResultRef
    at: OccurredAt
    title: str
    resources: tuple[ResourceAttachment, ...]


class ContextReadObservation(DeferredBoundaryModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    parent_context_id: ContextId | None
    instructions: str
    lifecycle: ContextLifecycle
    revision: int = Field(ge=0)
    position: LogPosition
    control_revision: int = Field(ge=0)
    paused: bool
    plan: tuple[ContextWorkObservation, ...]
    active_subscriptions: tuple[ContextSubscriptionObservation, ...]
    latest_result: ContextResultObservation | None
    unreadable_subscriptions: tuple[UnreadableSubscription, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


def _fired(count: int, limit: int | None) -> str:
    return f"{count} fired" if limit is None else f"{count}/{limit} fired"


def subscription_line(
    row: ContextSubscriptionObservation,
    *,
    file_location: str = "",
    timezone_name: str | None = None,
) -> str:
    """State the source, firing count and next scheduled fire without routing IDs.

    A recorded name leads the line. An unnamed subscription keeps the source
    line it had before names existed.
    """

    source = row.source
    if isinstance(source, TimerEverySource):
        line = f"timer every {source.seconds:g}s; {_fired(row.fire_count, source.max_fires)}"
    elif isinstance(source, TimerCronSource):
        line = f"timer {source.cron_expr!r}; {_fired(row.fire_count, source.max_fires)}"
    elif isinstance(source, TimerAtSource):
        line = "timer once"
    elif isinstance(source, FileEventSource):
        line = (
            "watch files "
            + ", ".join(source.paths)
            + (f" in {file_location}" if file_location else "")
        )
    elif isinstance(source, FilesystemWatchSource):
        line = "watch " + (file_location or "instructions")
    elif isinstance(source, WorkItemEventSource):
        line = f"WorkItem {source.work_item_id} ends"
    elif isinstance(source, MessageEventSource):
        line = "messages " + ", ".join(
            f"{name}={value}"
            for name, value in (
                ("channel", source.channel),
                ("sender", source.sender),
                ("reply_to", source.reply_to),
            )
            if value is not None
        )
    else:
        line = "webhook"
    if row.next_fire_at is not None:
        line += "; next " + render_iso_timestamp(
            float(row.next_fire_at), timezone_name=timezone_name
        )
    if row.name is not None:
        line = f"{row.name}; {line}"
    return line
