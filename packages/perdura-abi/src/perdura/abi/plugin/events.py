"""Typed durable contracts for external event-source subscriptions."""

from __future__ import annotations

import keyword
from enum import StrEnum
from typing import Annotated, Literal, NewType, NoReturn

from perdura.abi.deferred_model import DeferredBoundaryModel
from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.code_run_notify import CodeRunNotify
from perdura.abi.execution.done_when import CelCondition, referenced_names
from perdura.abi.execution.filesystem_identity import FilesystemIdentity
from perdura.abi.execution.python_value import PythonValueRef
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, RequestFlags
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import ExternalProtocolData
from perdura.abi.plugin.data_plane import DataPlaneContentRoot
from perdura.abi.plugin.webhook import WebhookHeaders
from perdura.abi.tool.shell_arguments import ShellSpawnArguments
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    ScheduleId,
    SubscriptionId,
    WorkItemId,
)
from pydantic import (
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    model_validator,
)

FireOrdinal = NewType("FireOrdinal", Annotated[int, Field(ge=1)])

# The same bound a Context title uses: one short line a person can scan.
SUBSCRIPTION_NAME_MAX_CHARS = 80
_SUBSCRIPTION_NAME_BREAKS = ("\n", "\r", "\v", "\f", "\u2028", "\u2029")


def admit_subscription_name(value: object) -> str | None:
    """Admit an optional short display name, or None when it was omitted.

    A blank, multi-line, or over-long value is refused. Nothing is clipped
    and nothing is taken from the action text.
    """

    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Event subscription name must be a string; name={value!r}")
    if any(mark in value for mark in _SUBSCRIPTION_NAME_BREAKS):
        raise ValueError("Event subscription name must be a single line")
    normalized = value.strip()
    if not normalized:
        raise ValueError("Event subscription name must not be blank")
    if len(normalized) > SUBSCRIPTION_NAME_MAX_CHARS:
        raise ValueError(
            "Event subscription name exceeds "
            f"{SUBSCRIPTION_NAME_MAX_CHARS} characters; "
            f"length={len(normalized)}"
        )
    return normalized


SubscriptionName = Annotated[
    Annotated[str, Field(min_length=1, max_length=SUBSCRIPTION_NAME_MAX_CHARS)] | None,
    BeforeValidator(admit_subscription_name),
]

_FIRING_JSON = TypeAdapter(JsonObject)

REGISTER_EVENT_SUBSCRIPTION = CommandName("event.register_subscription")
UPDATE_EVENT_SUBSCRIPTION = CommandName("event.update_subscription")
CANCEL_EVENT_SUBSCRIPTION = CommandName("event.cancel_subscription")
RESUME_EVENT_SUBSCRIPTION = CommandName("event.resume_subscription")
RECORD_EXTERNAL_EVENT_FIRE = CommandName("event.record_external_fire")
FIRE_EVENT_TIMER = CommandName("event.fire_timer")


_REGISTERED_SUBSCRIPTION_PREFIX = "event:"


def registered_subscription_id(operation_id: str) -> SubscriptionId:
    """The subscription one ``event.register_subscription`` operation registers."""

    return SubscriptionId(f"{_REGISTERED_SUBSCRIPTION_PREFIX}{operation_id}")


WEBHOOK_ENDPOINT_NOT_REGISTERED = "event_webhook_endpoint_not_registered"
"""The error code of a subscription refused for naming an unregistered endpoint."""


class WebhookEndpointNotRegistered(Exception):
    """A webhook subscription named an endpoint the instance has not registered.

    An expected failure: a subscription to such an endpoint could never fire,
    so the register call is refused and states the id it was given. The same
    refusal covers an endpoint another Job owns.
    """

    def __init__(self, endpoint_id: str) -> None:
        super().__init__(
            f"webhook endpoint is not registered; endpoint_id={endpoint_id!r}"
        )
        self.endpoint_id = endpoint_id

    @property
    def agent_sentence(self) -> str:
        return (
            f"No webhook endpoint with id {self.endpoint_id!r} is registered on "
            "this instance, so nothing was subscribed. Register one with "
            "events.webhook.register, or use an endpoint this Job already owns."
        )


FILE_WATCH_DIRECTORY_MISSING = "event_file_watch_directory_missing"
"""The error code of a file subscription refused for naming a missing directory."""


class FileWatchDirectoryMissing(Exception):
    """A file subscription named a directory that does not exist.

    An expected failure: no notification can be armed on a missing directory,
    so the register call is refused, nothing is subscribed, and the refusal
    carries the absolute directory it resolved so the Agent can watch an
    existing parent instead.
    """

    def __init__(self, directory: str) -> None:
        super().__init__(
            f"file watch directory does not exist; directory={directory!r}"
        )
        self.directory = directory

    @property
    def agent_sentence(self) -> str:
        return (
            f"The folder {self.directory} does not exist, so nothing was "
            "subscribed. Watch an existing parent folder instead."
        )


class InertEventSpec:
    """Mixin: mark a constructor's return value inert until subscribed.

    Every ``events.source.*`` constructor returns a plain data spec, not a
    coroutine (API-SHAPE-002). Awaiting such a value directly -- a common
    mistake once a caller starts writing ``await`` before every Event call --
    must fail immediately with a message naming the one correct next call,
    ``events.subscribe(source, action)``, rather than the opaque interpreter
    default ("object ... can't be used in 'await' expression") or silently
    doing nothing.
    """

    __slots__ = ()

    def __await__(self) -> NoReturn:
        raise TypeError(
            f"{type(self).__name__} is an inert Event spec, not a coroutine; it "
            "never fires on its own. Pass it to events.subscribe(source, action) "
            "to activate it."
        )


class EventSourceKind(StrEnum):
    TIMER = "timer"
    WEBHOOK = "webhook"
    FILE = "file"
    WORK_ITEM = "work_item"
    MESSAGE = "message"


class TimerScheduleKind(StrEnum):
    """Closed vocabulary of the three timer schedules a subscription can hold.

    A one-shot relative timer is `EVERY` with `max_fires=1`: it is not a
    fourth member. `_is_exhausted` and `_first_due`
    (`perdura.kernel.context.events.models`/`event_commands`) already computed the
    one-shot and the bounded-recurring case identically before this member
    was removed; the type now says what the scheduler already did.
    """

    AT = "at"
    EVERY = "every"
    CRON = "cron"


class EventExecutionKind(StrEnum):
    """What one firing did: woke the owner's model, or ran its action's code."""

    WAKE = "wake"
    CODE = "code"


class EventActionKind(StrEnum):
    """v0.1.4 event action discriminator; superseded by EventFunctionAction."""

    MSG = "msg"
    SPAWN = "spawn"
    CODE = "code"


class EventSubscriptionOrigin(StrEnum):
    """Who set a subscription up: an Agent's own call, or the runtime for it."""

    AGENT = "agent"
    RUNTIME = "runtime"


# The stable id form of the runtime's declared-content watches.
RUNTIME_INSTRUCTION_WATCH_ID_PREFIX = "event:instructions:"


class EventSubscriptionStatus(StrEnum):
    """Public lifecycle of one retained event subscription."""

    ACTIVE = "active"
    EXHAUSTED = "exhausted"
    CANCELLED = "cancelled"
    PAUSED = "paused"


class SubscriptionHoldReason(StrEnum):
    """Why a subscription stopped firing until it is resumed."""

    CONSECUTIVE_FAILURES = "consecutive_failures"
    OUTCOME_UNKNOWN = "outcome_unknown"


SpawnHoldReason = SubscriptionHoldReason


class EventSourceRuntimeStatus(StrEnum):
    READY = "ready"
    STARTING = "starting"
    FAILED = "failed"
    UNAVAILABLE = "unavailable"


class EventActivityKind(StrEnum):
    SOURCE_REJECTED = "source_rejected"
    FIRED = "fired"


class FileChangeKind(StrEnum):
    """What a watched path did.

    A rename inside a watched root is a deletion of the old name and a creation
    of the new one. There is no `moved`: whether a rename could be reported as
    one depended on the watch boundary happening to contain both of its ends,
    so it was never a uniform observation.
    """

    CREATED = "created"
    MODIFIED = "modified"
    DELETED = "deleted"


class TimerAtSource(InertEventSpec, DeferredBoundaryModel):
    """Fire once at one absolute instant."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[EventSourceKind.TIMER] = EventSourceKind.TIMER
    schedule: Literal[TimerScheduleKind.AT] = TimerScheduleKind.AT
    # API-SHAPE-001 reviewed this parameter and retained its name: `fire_at`
    # names an absolute instant, not a seconds-denominated duration, so there
    # is no shared vocabulary with `seconds` to align to. The model stores
    # epoch seconds; the Agent-facing `events.source.timer.at` also accepts an
    # ISO-8601 string with a UTC offset or an aware datetime and normalises it
    # through `perdura.abi.temporal.admit_instant_epoch_seconds` before this
    # model is built.
    fire_at: float


def _require_fire_bound(max_fires: int | None) -> None:
    """A stated fire bound allows at least one firing."""

    if max_fires is not None and max_fires < 1:
        raise ValueError(f"max_fires must be >= 1; max_fires={max_fires!r}")


class TimerEverySource(InertEventSpec, DeferredBoundaryModel):
    """Re-arm one interval after each scheduled instant, up to an optional fire bound."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[EventSourceKind.TIMER] = EventSourceKind.TIMER
    schedule: Literal[TimerScheduleKind.EVERY] = TimerScheduleKind.EVERY
    # API-SHAPE-001: named `seconds`, not `delay_s`/`interval_s` -- a caller
    # predicting the vocabulary of a relative timer writes `seconds=`, and the
    # observed failure trace lost three Steps to exactly that guess.
    seconds: float
    # None fires until the subscription is cancelled. The lower bound is
    # checked below so the published schema stays a plain optional integer.
    max_fires: int | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def _validate_source(self) -> TimerEverySource:
        _require_fire_bound(self.max_fires)
        if self.seconds <= 0:
            raise ValueError(
                f"TimerEverySource.seconds must be > 0; seconds={self.seconds!r}"
            )
        return self


class TimerCronSource(InertEventSpec, DeferredBoundaryModel):
    """Re-arm at each instant one cron expression names."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[EventSourceKind.TIMER] = EventSourceKind.TIMER
    schedule: Literal[TimerScheduleKind.CRON] = TimerScheduleKind.CRON
    # API-SHAPE-001 reviewed this parameter and retained its name: `fire_at`
    # (an absolute instant) and `cron_expr` (a schedule string) carry no
    # seconds-duration meaning, so there is no shared vocabulary to align to;
    # renaming either to `seconds` would misstate what it holds.
    cron_expr: str
    timezone_name: str | None = None
    # None fires until the subscription is cancelled. The lower bound is
    # checked below so the published schema stays a plain optional integer.
    max_fires: int | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def _validate_source(self) -> TimerCronSource:
        _require_fire_bound(self.max_fires)
        if not self.cron_expr:
            raise ValueError("TimerCronSource.cron_expr must be non-empty")
        return self


TimerEventSource = TimerAtSource | TimerEverySource | TimerCronSource
RecurringTimerEventSource = TimerEverySource | TimerCronSource


class WebhookEventSource(InertEventSpec, DeferredBoundaryModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[EventSourceKind.WEBHOOK] = EventSourceKind.WEBHOOK
    endpoint_id: str
    condition: CelCondition | None = None

    @model_validator(mode="after")
    def _validate_source(self) -> WebhookEventSource:
        if not self.endpoint_id:
            raise ValueError("WebhookEventSource.endpoint_id must be non-empty")
        condition = self.condition
        if condition is None:
            return self
        names = referenced_names(condition)
        if names != ("webhook",):
            raise ValueError(
                "WebhookEventSource.condition must read only the webhook binding; "
                f"referenced_names={names!r}"
            )
        return self


class FileEventSource(InertEventSpec, DeferredBoundaryModel):
    """Watch one directory, for paths below it matching its patterns.

    `root` names which of the Context's filesystem roots the patterns resolve
    against, in the same vocabulary a resident-content declaration uses. It
    defaults to the workspace. `directory` instead names a directory outside
    the Context's roots; the patterns then resolve against it and `root` is
    not read. The Task constructor expands `~` in its own logical environment;
    raw Host or SDK paths must be absolute. Preparation retains the actual
    directory and its canonical namespace, requested spelling and verified
    aliases. Registration and every observation use current object authority;
    a replaced path cannot redirect the retained source.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[EventSourceKind.FILE] = EventSourceKind.FILE
    root: DataPlaneContentRoot = DataPlaneContentRoot.RUN_WORKDIR
    directory: str | None = None
    paths: tuple[str, ...]
    changes: tuple[FileChangeKind, ...] = tuple(FileChangeKind)
    recursive: bool = True

    @model_validator(mode="after")
    def _validate_source(self) -> FileEventSource:
        if len(self.paths) == 0:
            raise ValueError("FileEventSource.paths must be non-empty")
        if len(self.changes) == 0:
            raise ValueError("FileEventSource.changes must be non-empty")
        if self.directory is not None and not _names_absolute_directory(self.directory):
            raise ValueError(
                "FileEventSource.directory must be an absolute path or start "
                f"with '~'; directory={self.directory!r}"
            )
        for path in self.paths:
            normalized = path.strip()
            if not normalized:
                raise ValueError(
                    "FileEventSource.paths must contain non-empty patterns"
                )
            if normalized.startswith("/") or normalized.startswith("~"):
                raise ValueError(
                    "FileEventSource.paths must be relative to the declared root; "
                    f"path={path!r}"
                )
            if any(part == ".." for part in normalized.split("/")):
                raise ValueError(
                    "FileEventSource.paths must not escape the declared root; "
                    f"path={path!r}"
                )
        return self


def _names_absolute_directory(path: str) -> bool:
    return path.startswith("/") or path == "~" or path.startswith("~/")


def watched_patterns(
    patterns: tuple[str, ...],
) -> tuple[str | None, tuple[str, ...]]:
    """Split watch patterns into the directory they name and their entries.

    Relative patterns name entries of a Context root and name no directory.
    Absolute patterns, or patterns starting with `~`, each name one entry of
    the directory before their last `/`, and all of them must name the same
    directory; a pattern ending in `/` names every entry of that directory.
    The directory is literal: a wildcard in it names no single directory.
    """

    absolute = tuple(
        pattern for pattern in patterns if _names_absolute_directory(pattern.strip())
    )
    if not absolute:
        return None, patterns
    if len(absolute) != len(patterns):
        raise OperationRefused(
            "file watch: patterns must all be relative to the "
            "workspace or all name one directory by an absolute or '~' path.",
            details={"paths": list(patterns)},
        )
    directories: set[str] = set()
    entries: list[str] = []
    for pattern in absolute:
        directory, _, entry = pattern.strip().rpartition("/")
        directory = directory or "/"
        if pattern.strip() == "~":
            directory, entry = "~", ""
        if any(character in "*?[" for character in directory):
            raise OperationRefused(
                "file watch: the directory of an absolute pattern "
                "must be literal; only its last component may hold a wildcard.",
                details={"path": pattern},
            )
        directories.add(directory)
        entries.append(entry or "*")
    if len(directories) != 1:
        raise OperationRefused(
            "file watch: one source watches one directory; "
            "subscribe once per directory.",
            details={"directories": sorted(directories)},
        )
    return directories.pop(), tuple(entries)


class WorkItemEventSource(InertEventSpec, DeferredBoundaryModel, frozen=True):
    """Observe the next terminal transition of one local WorkItem."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[EventSourceKind.WORK_ITEM] = EventSourceKind.WORK_ITEM
    work_item_id: WorkItemId = Field(min_length=1)


class MessageEventSource(InertEventSpec, DeferredBoundaryModel, frozen=True):
    """Messages this Agent receives, matched by equality on the fields given.

    ``channel`` is a channel id, ``sender`` the sending endpoint id and
    ``reply_to`` the message the received one answers, such as a card. A
    field left None matches anything; at least one is given.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[EventSourceKind.MESSAGE] = EventSourceKind.MESSAGE
    channel: str | None = Field(default=None, min_length=1)
    sender: str | None = Field(default=None, min_length=1)
    reply_to: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _require_a_field(self) -> MessageEventSource:
        if self.channel is None and self.sender is None and self.reply_to is None:
            raise ValueError(
                "messages() needs channel=, sender= or reply_to= to match on"
            )
        return self

    def matches(self, *, channel: str, sender: str, reply_to: str | None) -> bool:
        return (
            (self.channel is None or self.channel == channel)
            and (self.sender is None or self.sender == sender)
            and (self.reply_to is None or self.reply_to == reply_to)
        )


RuntimeEventSourceSpec = Annotated[
    Annotated[TimerEventSource, Field(discriminator="schedule")]
    | WebhookEventSource
    | FileEventSource
    | WorkItemEventSource
    | MessageEventSource,
    Field(discriminator="kind"),
]


class EventFunctionAction(DeferredBoundaryModel, frozen=True):
    """The ``async def`` function each firing of a subscription calls.

    ``code`` is the function's definition as it was registered. A firing's
    CodeRun calls ``name`` in the Agent's namespace, and defines it from
    ``code`` first when the namespace no longer holds that name.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    code: str

    @model_validator(mode="after")
    def _validate_function(self) -> EventFunctionAction:
        if not self.name.isidentifier() or keyword.iskeyword(self.name):
            raise ValueError(
                f"EventFunctionAction.name must be a Python name; name={self.name!r}"
            )
        if not self.code.strip():
            raise ValueError("EventFunctionAction.code must be non-empty")
        return self


class MsgActionSpec(InertEventSpec, DeferredBoundaryModel, frozen=True):
    """v0.1.4 message event action spec; retained for plugin import compatibility."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[EventActionKind.MSG] = EventActionKind.MSG
    text: str

    @model_validator(mode="after")
    def _validate_msg_action(self) -> MsgActionSpec:
        if not self.text:
            raise ValueError("MsgActionSpec.text must be non-empty")
        return self


class CodeActionSpec(DeferredBoundaryModel, frozen=True):
    """v0.1.4 code event action spec; retained for plugin import compatibility."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[EventActionKind.CODE] = EventActionKind.CODE
    name: str
    program: str
    arguments_ref: PythonValueRef
    arguments_excerpt: str | None = None

    @model_validator(mode="after")
    def _validate_code_action(self) -> CodeActionSpec:
        if not self.name:
            raise ValueError("CodeActionSpec.name must be non-empty")
        if not self.program:
            raise ValueError("CodeActionSpec.program must be non-empty")
        return self


class SpawnActionSpec(InertEventSpec, DeferredBoundaryModel, frozen=True):
    """v0.1.4 shell-spawn event action spec; retained for plugin import compatibility."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[EventActionKind.SPAWN] = EventActionKind.SPAWN
    call: ShellSpawnArguments


EventActionSpec = MsgActionSpec | SpawnActionSpec | CodeActionSpec


class FilesystemWatchSource(DeferredBoundaryModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    identity: FilesystemIdentity
    requested_identity: FilesystemIdentity
    aliases: tuple[FilesystemIdentity, ...]

    @model_validator(mode="after")
    def _require_same_instance(self) -> FilesystemWatchSource:
        if any(
            identity.instance_id != self.identity.instance_id
            for identity in (self.requested_identity, *self.aliases)
        ):
            raise ValueError("File watch source evidence belongs to another Instance")
        return self


class EventSubscription(DeferredBoundaryModel):
    """One Context's retained subscription to an event source.

    ``action`` is the function each firing runs as a CodeRun of the owner
    Context; without one, each firing is an input that wakes the owner's
    model. ``notify`` says which of those CodeRuns' settlements wake the
    model. ``origin`` states who set the subscription up: its owner may
    cancel one an Agent's call registered and not one the runtime registered
    for it. ``name`` is an optional short label for people. It is not part of
    the subscription's identity and does not change the source, the action,
    or when it fires.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId
    owner_context_id: ContextId
    registered_by_run_id: RunId | None = None
    source: RuntimeEventSourceSpec
    filesystem_source: FilesystemWatchSource | None
    action: EventFunctionAction | None = None
    notify: CodeRunNotify = CodeRunNotify.ON_FAILURE
    origin: EventSubscriptionOrigin
    name: SubscriptionName = None
    # The sandbox and approval of the request that registered it, which its
    # firings work under. Absent on older records: their registering Run's.
    request_flags: RequestFlags | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The Allow once its registration took on a card that named this watch.
    # It covers this watch's own observations while the watch is active.
    allowed_once: tuple[AlwaysAllowEntry, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def _require_file_origin(self) -> EventSubscription:
        if self.action is None and self.notify is not CodeRunNotify.ON_FAILURE:
            raise ValueError("notify applies only to a subscription with an action")
        if self.allowed_once and not isinstance(self.source, FileEventSource):
            raise ValueError("Only a file watch holds an Allow once")
        if isinstance(self.source, FileEventSource) != (
            self.filesystem_source is not None
        ):
            raise ValueError(
                "Exactly a File subscription requires its canonical filesystem source"
            )
        return self


class TimerEventValue(DeferredBoundaryModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[EventSourceKind.TIMER] = EventSourceKind.TIMER
    schedule_id: ScheduleId
    fired_at: OccurredAt
    fire_ordinal: FireOrdinal


class FileEventValue(DeferredBoundaryModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[EventSourceKind.FILE] = EventSourceKind.FILE
    path: str = Field(min_length=1)
    change: FileChangeKind
    occurred_at: OccurredAt


class WebhookEventValue(DeferredBoundaryModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[EventSourceKind.WEBHOOK] = EventSourceKind.WEBHOOK
    endpoint_id: str = Field(min_length=1)
    event_name: str = Field(min_length=1)
    headers: WebhookHeaders
    payload: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="event.webhook.payload"),
    ]
    occurred_at: OccurredAt


class WorkItemEventPhase(StrEnum):
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class WorkItemEventValue(DeferredBoundaryModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[EventSourceKind.WORK_ITEM] = EventSourceKind.WORK_ITEM
    work_item_id: WorkItemId
    terminal_message_id: MessageId
    phase: WorkItemEventPhase
    attachments: tuple[str, ...] = ()
    occurred_at: OccurredAt


class MessageEventValue(DeferredBoundaryModel):
    """One received message, as a message-source subscription's action gets it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[EventSourceKind.MESSAGE] = EventSourceKind.MESSAGE
    id: MessageId
    channel: str
    sender: str
    reply_to: MessageId | None = None
    text: str = ""
    attachments: tuple[str, ...] = ()
    occurred_at: OccurredAt


EventSourceValue = Annotated[
    TimerEventValue
    | FileEventValue
    | WebhookEventValue
    | WorkItemEventValue
    | MessageEventValue,
    Field(discriminator="kind"),
]


def event_task_argument(source: EventSourceValue) -> JsonObject:
    """One firing as the subscription's action receives it."""

    return _FIRING_JSON.validate_python(source.model_dump(mode="json"))


def event_firing_facts(source: EventSourceValue) -> JsonObject:
    """One firing as its owner's ``event.fired`` item states it."""

    return event_task_argument(source)


class RegisterEventSubscription(DeferredBoundaryModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription: EventSubscription
    event_message_id: MessageId
    schedule_message_id: MessageId | None
    occurred_at: OccurredAt
    code_goal_revision: int | None = Field(default=None, ge=0)


class CancelEventSubscription(DeferredBoundaryModel):
    """Cancel one subscription and whatever timer schedule it still holds.

    ``schedule_message_id`` reserves the id of the schedule cancellation. The
    decision reads the committed schedules: a timer whose last firing
    committed after the caller prepared this command has nothing left to
    cancel, and the reserved id then stays unused.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId
    event_message_id: MessageId
    schedule_message_id: MessageId | None
    occurred_at: OccurredAt


class ResumeEventSubscription(DeferredBoundaryModel):
    """Resume a paused subscription from its next regular time.

    ``schedule_message_id`` reserves the timer schedule that time arms; it is
    absent when no firing is left to arm.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId
    event_message_id: MessageId
    schedule_message_id: MessageId | None
    occurred_at: OccurredAt


class UpdateEventSubscription(DeferredBoundaryModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription: EventSubscription
    event_message_id: MessageId
    cancel_schedule_message_id: MessageId | None
    register_schedule_message_id: MessageId | None
    occurred_at: OccurredAt


class FireEventTimer(DeferredBoundaryModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schedule_id: ScheduleId
    fired_at: OccurredAt
    schedule_message_id: MessageId
    event_message_id: MessageId
    next_schedule_message_id: MessageId | None


class RecordExternalEventFire(DeferredBoundaryModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: SubscriptionId
    source: EventSourceValue
    event_message_id: MessageId
    instance_delivery_message_id: MessageId | None = None
    occurred_at: OccurredAt

    @model_validator(mode="after")
    def _reject_timer(self) -> RecordExternalEventFire:
        if isinstance(self.source, TimerEventValue):
            raise ValueError("RecordExternalEventFire.source cannot be a timer")
        return self


__all__ = [
    "CANCEL_EVENT_SUBSCRIPTION",
    "FILE_WATCH_DIRECTORY_MISSING",
    "FIRE_EVENT_TIMER",
    "RECORD_EXTERNAL_EVENT_FIRE",
    "REGISTER_EVENT_SUBSCRIPTION",
    "RESUME_EVENT_SUBSCRIPTION",
    "RUNTIME_INSTRUCTION_WATCH_ID_PREFIX",
    "UPDATE_EVENT_SUBSCRIPTION",
    "WEBHOOK_ENDPOINT_NOT_REGISTERED",
    "CancelEventSubscription",
    "CodeActionSpec",
    "EventActionKind",
    "EventActionSpec",
    "EventActivityKind",
    "EventExecutionKind",
    "EventFunctionAction",
    "EventSourceKind",
    "EventSourceRuntimeStatus",
    "EventSourceValue",
    "EventSubscription",
    "EventSubscriptionOrigin",
    "EventSubscriptionStatus",
    "FileChangeKind",
    "FileEventSource",
    "FileEventValue",
    "FileWatchDirectoryMissing",
    "FireEventTimer",
    "FireOrdinal",
    "MessageEventSource",
    "MessageEventValue",
    "MsgActionSpec",
    "RecordExternalEventFire",
    "RecurringTimerEventSource",
    "RegisterEventSubscription",
    "ResumeEventSubscription",
    "RuntimeEventSourceSpec",
    "SpawnActionSpec",
    "SpawnHoldReason",
    "SubscriptionHoldReason",
    "SubscriptionId",
    "TimerAtSource",
    "TimerCronSource",
    "TimerEventSource",
    "TimerEventValue",
    "TimerEverySource",
    "TimerScheduleKind",
    "UpdateEventSubscription",
    "WebhookEndpointNotRegistered",
    "WebhookEventSource",
    "WebhookEventValue",
    "WorkItemEventPhase",
    "WorkItemEventSource",
    "WorkItemEventValue",
    "event_firing_facts",
    "event_task_argument",
    "registered_subscription_id",
    "watched_patterns",
]
