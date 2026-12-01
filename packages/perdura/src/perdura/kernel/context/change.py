"""One Job-scope change, stated as one line of one fact.

Eleven canonical Job facts told the Agent only that something changed, while
carrying a payload whose current value is authoritative somewhere the Agent
already reads -- the Data Plane for the Job's identity and its workspace,
`[Capabilities]` for what is callable, `work` and the WorkItem Handle for
Work. The pipeline is one canonical Message to zero or one mailbox item and
there is no grouping stage, so the merge can
only happen where the facts are minted: each Job command decision that commits
one of those facts also commits the `job.changed` summarising it, in the same
atomic batch.

Audience and wake are per line and are answered by the mechanism that already
exists: `MessageVisibility.admit` and `WakeWhen` are both read-only predicates
over one Message and one Task, evaluated once per pair by
`resolve_run_delivery`. That is what lets one fact carry three wake polarities
at once -- two of which are exact opposites over the same relation -- without
minting one Message per audience.
"""

from __future__ import annotations

from enum import StrEnum, unique
from hashlib import sha256
from typing import Annotated, Literal, Self, assert_never

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageReducer,
    MessageScope,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    MessageVisibility,
    MessageVisibilityCondition,
    MessageVisibilityContext,
    WakeWhen,
)
from perdura.kernel.context.message_visibility_state import context_visibility_state
from perdura.kernel.context.work.wait import WorkWaitWakeReason
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    PluginName,
    RuntimeComponentId,
    SchemaVersion,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

CONTEXT_CHANGED = parse_message_name("context.changed")
CONTEXT_CHANGED_SCHEMA_VERSION = SchemaVersion(1)
"""The one version `ContextChanged` is the payload shape of."""


@unique
class ContextChangeKind(StrEnum):
    """Discriminator for the closed set of Job-scope changes a line states."""

    JOB_METADATA = "job_metadata"
    PLUGIN = "plugin"
    WORK = "work"


@unique
class PluginChangeScope(StrEnum):
    """The binding scope one Plugin activation applied at."""

    JOB = "job"
    TASK = "task"


@unique
class WorkChangeTransition(StrEnum):
    """One member per visible Work fact this line replaces.

    CREATED, STARTED, COMPLETED, and CANCELLED are lifecycle transitions; none
    wakes its owner through this fact. A Task that completes an item and parks
    in the same block is resumed by the unread-at-park rule, not by a line.
    WAIT_RESOLVED and WAIT_DEADLINE_NOTICED are wait outcomes that
    exist to unblock exactly that owner and always wake it.
    """

    CREATED = "created"
    STARTED = "started"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    WAIT_RESOLVED = "wait_resolved"
    WAIT_DEADLINE_NOTICED = "wait_deadline_noticed"


_WORK_WAKING_TRANSITIONS: frozenset[WorkChangeTransition] = frozenset(
    {
        WorkChangeTransition.WAIT_RESOLVED,
        WorkChangeTransition.WAIT_DEADLINE_NOTICED,
    }
)


@unique
class WorkChangeCause(StrEnum):
    """Who caused the transition a Work line states.

    OWNER_CALL is a transition the owning Task's own tool call made -- its
    create, start, complete or cancel. The owner reads that call as its own
    tool_result row, so the line is committed for every reader that does not
    consult Task visibility (the opening summary, the Dashboard) and is
    admitted to no Task. RUNTIME is everything else: a WorkItem the runtime
    created for itself, and every wait outcome. It is also what a line recorded
    before this field existed decodes as, which is what such a line meant when
    it was recorded.
    """

    OWNER_CALL = "owner_call"
    RUNTIME = "runtime"


class ContextMetadataChangeLine(BaseModel):
    """The Job's own name and goal were replaced.

    No field beside the kind: `job.metadata_changed` replaces the pair
    wholesale and a partial update is not representable, so there is no
    sub-field to name, and the current pair is the Data Plane's.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[ContextChangeKind.JOB_METADATA] = ContextChangeKind.JOB_METADATA


class PluginChangeLine(BaseModel):
    """One Plugin activated, named the way `[Capabilities]` names it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[ContextChangeKind.PLUGIN] = ContextChangeKind.PLUGIN
    plugin: PluginName
    scope: PluginChangeScope
    # Admission input, never projected: a Task-scope activation is that Task's
    # alone, exactly as `task.plugin_activated`'s `OwnTaskAudience` was.
    context_id: ContextId | None = None

    @model_validator(mode="after")
    def _require_task_for_task_scope(self) -> Self:
        if (self.scope is PluginChangeScope.TASK) != (self.context_id is not None):
            raise ValueError(
                "PluginChangeLine.context_id is required for a Task-scope "
                f"activation and forbidden otherwise; scope={self.scope!r} "
                f"context_id={self.context_id!r}"
            )
        return self


class WorkChangeLine(BaseModel):
    """One WorkItem moved, named by its goal rather than by its id."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[ContextChangeKind.WORK] = ContextChangeKind.WORK
    transition: WorkChangeTransition
    goal: str = Field(min_length=1)
    # Wake input, never projected: the Task whose WorkItem this is about.
    owner_context_id: ContextId
    # Structured wake reason for wait outcomes. None on lifecycle lines and
    # on facts recorded before this field existed.
    wake_reason: WorkWaitWakeReason | None = None
    # Admission input, never projected: whose call made this transition. Derived
    # once, where the line is minted (`work_change_lines`), from the batch's own
    # canonical facts.
    cause: WorkChangeCause = WorkChangeCause.RUNTIME
    # Delivery inputs, never projected: which WorkItem and which wait
    # registration a wait outcome is about, copied from the wait fact that
    # produced the line. Set on WAIT_RESOLVED and WAIT_DEADLINE_NOTICED only;
    # None on every lifecycle line and on a line recorded before these fields
    # existed, which is never read as stale.
    work_item_id: WorkItemId | None = None
    registration_id: MessageId | None = None
    resolution_ids: tuple[MessageId, ...] = ()

    @model_validator(mode="after")
    def _require_a_whole_wait_identity(self) -> Self:
        """The pair is either the whole identity of a wait, or absent.

        Half an identity cannot answer the question the pair exists for --
        which registration this notice is about -- so a line carrying one of
        the two, or carrying either on a transition that is not a wait
        outcome, is refused rather than read as a line from before the fields
        existed.
        """

        identity = (self.work_item_id, self.registration_id)
        if (self.work_item_id is None) != (self.registration_id is None):
            raise ValueError(
                "WorkChangeLine: a wait identity is whole or absent; "
                f"transition={self.transition!r} identity={identity!r}"
            )
        if self.work_item_id is not None and self.transition not in (
            _WORK_WAKING_TRANSITIONS
        ):
            raise ValueError(
                "WorkChangeLine: only a wait outcome names a wait; "
                f"transition={self.transition!r} identity={identity!r}"
            )
        return self


ContextChangeLine = Annotated[
    ContextMetadataChangeLine | PluginChangeLine | WorkChangeLine,
    Field(discriminator="kind"),
]


def line_addresses_context(line: ContextChangeLine, context_id: ContextId) -> bool:
    """Whether one change line belongs in one Task's inbox."""

    match line:
        case ContextMetadataChangeLine():
            return True
        case WorkChangeLine():
            return (
                line.cause is WorkChangeCause.RUNTIME
                and line.owner_context_id == context_id
            )
        case PluginChangeLine():
            return line.context_id is None or line.context_id == context_id
        case _:
            assert_never(line)


def line_is_a_wait_outcome(line: ContextChangeLine) -> bool:
    """Whether one change line states the outcome of a registered wait.

    The one reading of that class: both the wake polarity below and the
    read-time deliverability check ask it rather than re-listing the two
    transitions.
    """

    return (
        isinstance(line, WorkChangeLine) and line.transition in _WORK_WAKING_TRANSITIONS
    )


def line_wakes_context(line: ContextChangeLine, context_id: ContextId) -> bool:
    """Whether one change line, already addressed to one Task, wakes it."""

    match line:
        case ContextMetadataChangeLine() | PluginChangeLine():
            return False
        case WorkChangeLine():
            if line_is_a_wait_outcome(line):
                return line.owner_context_id == context_id
            return False
        case _:
            assert_never(line)


def _line_audience_key(line: ContextChangeLine) -> ContextId | None:
    match line:
        case ContextMetadataChangeLine():
            return None
        case WorkChangeLine():
            return line.owner_context_id
        case PluginChangeLine():
            return line.context_id
        case _:
            assert_never(line)


class ContextChanged(BaseModel):
    """One Job command's Agent-visible consequence, one line per change."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lines: tuple[ContextChangeLine, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _require_one_audience(self) -> Self:
        """Every line of one fact addresses the same Tasks.

        An admitted Task reads every line the fact carries, so a fact mixing a
        Task-scoped line with a Job-wide one would show one Task a change
        addressed to another. No reachable Job command batch produces one --
        the only batch committing two summarised changes is a maintenance
        request, whose two Work lines are about one WorkItem -- so this makes
        an unreachable state unrepresentable rather than guarding a live one.
        """

        keys = {_line_audience_key(line) for line in self.lines}
        if len(keys) > 1:
            raise ValueError(
                "ContextChanged.lines must all address the same audience; "
                f"audiences={sorted(str(key) for key in keys)!r}"
            )
        return self

    @model_validator(mode="after")
    def _require_one_cause(self) -> Self:
        """Every Work line of one fact shares one cause.

        An admitted Task reads every line the fact carries, so a fact mixing
        an owner-caused line with a runtime-caused one would show the owner
        the line admission removes. No reachable batch produces one -- a
        maintenance request's created and started lines are both
        runtime-caused -- so this too makes an unreachable state
        unrepresentable.
        """

        causes = {line.cause for line in self.lines if isinstance(line, WorkChangeLine)}
        if len(causes) > 1:
            raise ValueError(
                "ContextChanged.lines must all share the same cause; "
                f"causes={sorted(str(cause) for cause in causes)!r}"
            )
        return self


def _context_changed_payload(message: Message, *, location: str) -> ContextChanged:
    return require_closed_frozen_model_instance(
        message.data,
        model_type=ContextChanged,
        location=location,
    )


def _addresses_task(message: Message, context: MessageVisibilityContext) -> bool:
    payload = _context_changed_payload(message, location="job.job_change.admit")
    if not _context_has_started(context):
        return False
    return any(
        line_addresses_context(line, context.context_id) for line in payload.lines
    )


def _context_has_started(context: MessageVisibilityContext) -> bool:
    """Suppress opening declarations only before the Context's first Step."""

    state = context_visibility_state(context, location="job.job_change.admit")
    return context.run_id is not None and state.conversation.head is not None


def _wakes_task(message: Message, context: MessageVisibilityContext) -> bool:
    payload = _context_changed_payload(message, location="job.job_change.wake")
    return any(
        line_addresses_context(line, context.context_id)
        and line_wakes_context(line, context.context_id)
        for line in payload.lines
    )


CONTEXT_CHANGED_VISIBILITY = MessageVisibility(
    audience=ContextBroadcastAudience(),
    admit=MessageVisibilityCondition(
        predicate=_addresses_task,
        rule=(
            "Admits an execution, once its Context's first Step has started, when any line of "
            "this fact addresses it. A "
            "metadata or Job-scope Plugin line addresses every Task in "
            "the Job; a Work line addresses only the Task that owns the "
            "WorkItem, and only when the runtime caused the transition -- a "
            "line the owner's own tool call caused is committed but "
            "addressed to no Task, because the call's tool_result is the "
            "owner's acknowledgement; a Task-scope Plugin line addresses the "
            "one Task it activated for."
        ),
    ),
    wake=WakeWhen(
        condition=MessageVisibilityCondition(
            predicate=_wakes_task,
            rule=(
                "Job metadata and Plugin changes are visible on the "
                "next Step without waking a Task. A Work line addressed to its "
                "owner wakes it for a registered wait outcome or a bounded "
                "wait's deadline only; CREATED, STARTED, COMPLETED, and "
                "CANCELLED do not wake it."
            ),
        )
    ),
)


def derive_context_changed_message_id(caused_by: MessageId) -> MessageId:
    """One id per summarising batch, seeded off the fact it summarises.

    The seed is the first summarised Message's id, which is the Command's own
    `message_id`, so an idempotent re-issue of the identical Command derives
    the identical Message -- the property `derive_step_report_message_id`
    already relies on.
    """

    digest = sha256(
        bytes(f"perdura.context-change.v1\x00{caused_by}", encoding="utf-8")
    ).hexdigest()
    return MessageId(f"context-change:{digest}")


def context_changed_message_definition(reducer: MessageReducer) -> MessageDefinition:
    return MessageDefinition(
        name=CONTEXT_CHANGED,
        scope=MessageScope.CONTEXT,
        payload=ContextChanged,
        schema_version=CONTEXT_CHANGED_SCHEMA_VERSION,
        reducer=reducer,
    )


def context_changed_messages(
    state_messages: tuple[Message, ...],
    lines: tuple[ContextChangeLine, ...],
) -> tuple[Message, ...]:
    """Zero or one `job.changed` for the changes one command batch commits.

    Seeded off that batch's first Message, whose id and timestamp the Command
    itself supplied, so the derivation is deterministic and an idempotent
    re-issue of the identical Command produces the identical Message.
    """

    if not lines:
        return ()
    if not state_messages:
        raise ValueError(
            "context_changed_messages: lines were derived from an empty batch; "
            f"lines={len(lines)}"
        )
    origin = state_messages[0].meta
    return (
        Message(
            meta=MessageMeta(
                id=derive_context_changed_message_id(origin.id),
                name=CONTEXT_CHANGED,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("actor:job"),
                ),
                at=origin.at,
                caused_by=origin.id,
            ),
            data=ContextChanged(lines=lines),
        ),
    )


__all__ = [
    "CONTEXT_CHANGED",
    "CONTEXT_CHANGED_SCHEMA_VERSION",
    "CONTEXT_CHANGED_VISIBILITY",
    "ContextChangeKind",
    "ContextChangeLine",
    "ContextChanged",
    "ContextMetadataChangeLine",
    "PluginChangeLine",
    "PluginChangeScope",
    "WorkChangeCause",
    "WorkChangeLine",
    "WorkChangeTransition",
    "context_changed_message_definition",
    "context_changed_messages",
    "derive_context_changed_message_id",
    "line_addresses_context",
    "line_is_a_wait_outcome",
    "line_wakes_context",
]
