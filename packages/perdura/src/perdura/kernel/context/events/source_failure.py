"""The Agent-visible facts of the one source supervision contract.

Every event source and inbound channel handles a failure one of three ways
(see ``docs/architecture/event-system.md``): an item deterministically refused
is skipped and stated, a transient failure is retried with backoff, and a
source unavailable as a whole is stated to the Contexts subscribed to it and
retried in the background until it is available again. The first and the
third reach the Agent through the facts declared here and nowhere else; the
second is retried below the Agent and reaches it only if it becomes the third.

One Command, `event.record_source_failure`, carries all of them, and its
`handling` selects the one Message it appends. The facts are addressed to the
Context that owns the source or that the refused item was routed to, and
change no Context state: the Dashboard reads a file source's availability from
the latest of these Messages, the way it reads every other Event activity.
"""

from __future__ import annotations

from enum import StrEnum
from typing import assert_never

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    normalize_agent_visible_data,
)
from perdura.abi.notice.message_visibility import (
    MessageVisibility,
    OwnerContextAudience,
    WakeAlways,
)
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from perdura.primitive.text import clip_cell
from pydantic import BaseModel, ConfigDict, Field, model_validator

RECORD_SOURCE_FAILURE = CommandName("event.record_source_failure")

EVENT_SOURCE_ITEM_REFUSED = parse_message_name("event.source_item_refused")
EVENT_SOURCE_UNAVAILABLE = parse_message_name("event.source_unavailable")
EVENT_SOURCE_RESTORED = parse_message_name("event.source_restored")

# The Agent reads a reason inside one sentence of a mailbox item; a provider
# or OS error can be long prose, so it is one line cut to this bound here.
MAX_SOURCE_REASON_CHARS = 300
MAX_SOURCE_ITEM_CHARS = 200


class SourceKind(StrEnum):
    """Which kind of source a fact is about."""

    FILE_EVENTS = "file_events"
    IM = "im"
    EMAIL = "email"


class SourceHandling(StrEnum):
    """Which of the contract's Agent-visible handlings one fact states."""

    ITEM_REFUSED = "item_refused"
    UNAVAILABLE = "unavailable"
    RESTORED = "restored"


class SourceIdentity(BaseModel):
    """The source a fact names: its kind and the name a person gave it.

    `name` is the connection name for an IM or email connection and empty for
    a Context's file events, which have one watcher per Context.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: SourceKind
    platform: str = ""
    name: str = ""

    @property
    def label(self) -> str:
        match self.kind:
            case SourceKind.FILE_EVENTS:
                return "file events"
            case SourceKind.IM:
                return f"{self.platform or 'IM'} connection {self.name!r}"
            case SourceKind.EMAIL:
                return f"email connection {self.name!r}"
            case _:  # pragma: no cover - the enum is closed
                assert_never(self.kind)


def bounded_source_text(text: str, limit: int = MAX_SOURCE_REASON_CHARS) -> str:
    """One line of at most `limit` characters, never empty."""

    normalized = " ".join(text.split()) or "no reason was given"
    return clip_cell(normalized, limit)


class RecordSourceFailure(BaseModel):
    """Command: state one handling of the supervision contract to a Context."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    owner_context_id: ContextId
    source: SourceIdentity
    handling: SourceHandling
    item: str = Field(default="", max_length=MAX_SOURCE_ITEM_CHARS)
    reason: str = Field(default="", max_length=MAX_SOURCE_REASON_CHARS)
    message_id: MessageId
    occurred_at: OccurredAt

    @model_validator(mode="after")
    def _require_handling_fields(self) -> RecordSourceFailure:
        if self.handling is SourceHandling.ITEM_REFUSED and not self.item:
            raise ValueError("a refused item fact names the item")
        if self.handling is not SourceHandling.RESTORED and not self.reason:
            raise ValueError("a refused or unavailable fact states its reason")
        return self


class SourceItemRefused(BaseModel):
    """Fact: one item of a source was refused alone and skipped."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    owner_context_id: ContextId
    source: SourceIdentity
    item: str = Field(min_length=1, max_length=MAX_SOURCE_ITEM_CHARS)
    reason: str = Field(min_length=1, max_length=MAX_SOURCE_REASON_CHARS)


class SourceUnavailable(BaseModel):
    """Fact: a source is unavailable as a whole and is retried in the background."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    owner_context_id: ContextId
    source: SourceIdentity
    reason: str = Field(min_length=1, max_length=MAX_SOURCE_REASON_CHARS)


class SourceRestored(BaseModel):
    """Fact: a source stated unavailable is available again."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    owner_context_id: ContextId
    source: SourceIdentity


SOURCE_FAILURE_PAYLOADS: tuple[tuple[MessageName, type[BaseModel]], ...] = (
    (EVENT_SOURCE_ITEM_REFUSED, SourceItemRefused),
    (EVENT_SOURCE_UNAVAILABLE, SourceUnavailable),
    (EVENT_SOURCE_RESTORED, SourceRestored),
)
SOURCE_FAILURE_MESSAGE_NAMES: tuple[MessageName, ...] = tuple(
    name for name, _payload in SOURCE_FAILURE_PAYLOADS
)


def source_failure_owner(message: Message) -> ContextId:
    """The Context one source fact is addressed to."""

    data = message.data
    if isinstance(data, (SourceItemRefused, SourceUnavailable, SourceRestored)):
        return data.owner_context_id
    raise TypeError(
        "source_failure_owner requires a source fact; "
        f"name={message.meta.name!r} data_type={type(data).__name__!r}"
    )


def derive_source_failure_command_id(*parts: str) -> CommandId:
    """One stable identity per stated handling, so a retry states it once."""

    return CommandId(derive_intent_digest("event-source-failure", *parts))


def decide_record_source_failure(command: RecordSourceFailure) -> tuple[Message, ...]:
    name: MessageName
    data: BaseModel
    match command.handling:
        case SourceHandling.ITEM_REFUSED:
            name = EVENT_SOURCE_ITEM_REFUSED
            data = SourceItemRefused(
                owner_context_id=command.owner_context_id,
                source=command.source,
                item=command.item,
                reason=command.reason,
            )
        case SourceHandling.UNAVAILABLE:
            name = EVENT_SOURCE_UNAVAILABLE
            data = SourceUnavailable(
                owner_context_id=command.owner_context_id,
                source=command.source,
                reason=command.reason,
            )
        case SourceHandling.RESTORED:
            name = EVENT_SOURCE_RESTORED
            data = SourceRestored(
                owner_context_id=command.owner_context_id,
                source=command.source,
            )
        case _:  # pragma: no cover - the enum is closed
            assert_never(command.handling)
    return (
        Message(
            meta=MessageMeta(
                id=command.message_id,
                name=name,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    component_id=RuntimeComponentId("actor:job:event-source"),
                    content_authority=MessageAuthority.RUNTIME,
                ),
                at=command.occurred_at,
            ),
            data=data,
        ),
    )


class SourceRestoredProjection(BaseModel):
    """The Agent-visible shape of a restored source; the name says what happened."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str
    next: str = "Items from this source arrive again."


class SourceUnavailableProjection(BaseModel):
    """The Agent-visible shape of a source unavailable as a whole."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str
    reason: str
    next: str = (
        "Nothing arrives from this source until it is available again; it is "
        "retried in the background and a later item says when it is."
    )


class SourceItemRefusedProjection(BaseModel):
    """The Agent-visible shape of one refused item."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str
    item: str
    reason: str
    next: str = "This item was skipped; later items still arrive."


class SourceFailurePresentation:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        del context
        data = message.data
        projection: BaseModel
        if isinstance(data, SourceItemRefused):
            projection = SourceItemRefusedProjection(
                source=data.source.label, item=data.item, reason=data.reason
            )
        elif isinstance(data, SourceUnavailable):
            projection = SourceUnavailableProjection(
                source=data.source.label, reason=data.reason
            )
        else:
            restored = require_closed_frozen_model_instance(
                data,
                model_type=SourceRestored,
                location="event.source_failure.projection",
            )
            projection = SourceRestoredProjection(source=restored.source.label)
        return AgentVisibleMessageProjection(
            data=normalize_agent_visible_data(projection)
        )


SOURCE_FAILURE_VISIBILITY = MessageVisibility(
    audience=OwnerContextAudience(field="owner_context_id"),
    wake=WakeAlways(),
)


__all__ = [
    "EVENT_SOURCE_ITEM_REFUSED",
    "EVENT_SOURCE_RESTORED",
    "EVENT_SOURCE_UNAVAILABLE",
    "MAX_SOURCE_ITEM_CHARS",
    "MAX_SOURCE_REASON_CHARS",
    "RECORD_SOURCE_FAILURE",
    "SOURCE_FAILURE_MESSAGE_NAMES",
    "SOURCE_FAILURE_PAYLOADS",
    "SOURCE_FAILURE_VISIBILITY",
    "RecordSourceFailure",
    "SourceFailurePresentation",
    "SourceHandling",
    "SourceIdentity",
    "SourceItemRefused",
    "SourceItemRefusedProjection",
    "SourceKind",
    "SourceRestored",
    "SourceRestoredProjection",
    "SourceUnavailable",
    "SourceUnavailableProjection",
    "bounded_source_text",
    "decide_record_source_failure",
    "derive_source_failure_command_id",
    "source_failure_owner",
]
