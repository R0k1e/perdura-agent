"""What the Inbox of a Context holds: one entry per input.

An entry is written when its input arrives and claimed in place. Once the
inference or CodeRun that claimed it has ended, it leaves the live Inbox for
its settled form, which a Context opens without and reads with its history.
"""

from __future__ import annotations

from typing import Self

from perdura.abi.execution.run_inbox_delivery import InputClaim, RunInboxDeliveryPhase
from perdura.abi.notice.message import MessageMeta
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.inbox.frame import RunInboxFrame
from perdura.kernel.inbox.request_source import RequestSource
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.message_log import FramedMessage
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator


class RunDelivery(BaseModel):
    """One Run recorded before native execution that this input was given to."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: RunId
    phase: RunInboxDeliveryPhase

    @property
    def read(self) -> bool:
        return self.phase is RunInboxDeliveryPhase.CONSUMED


class InboxEntry(BaseModel):
    """One input: where it came from, who claimed it and the Message it is."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    position: LogPosition
    source_context_id: ContextId
    source_message_id: MessageId
    channel_id: ChannelId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    claimed_by: InputClaim | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    frame: RunInboxFrame
    # The request whose work it goes on with; its answer has those permissions.
    goes_on_from: RequestSource
    # The Runs it was given to before native execution, in the order they
    # were; an input that arrived since has none.
    run_deliveries: tuple[RunDelivery, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    # Its consumer has ended, so nothing acts on this input any more.
    ended: bool = Field(default=False, exclude_if=lambda value: not value)
    # Something took it past the Agent, whom no turn has told of it yet.
    untold: bool = Field(default=False, exclude_if=lambda value: not value)
    # The turn that was open then, whose prompt was written without it.
    taken_during: OperationId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _require_own_frame(self) -> Self:
        if self.frame.message_id != self.message_id:
            raise ValueError(
                "InboxEntry.frame: the frame of another Message; "
                f"message_id={self.message_id!r} frame={self.frame.message_id!r}"
            )
        return self

    @property
    def meta(self) -> MessageMeta:
        return self.frame.meta

    @property
    def name(self) -> MessageName:
        return self.frame.meta.name

    @property
    def at(self) -> OccurredAt:
        return self.frame.meta.at

    @property
    def schema_version(self) -> SchemaVersion:
        return self.frame.schema_version

    @property
    def body(self) -> JsonValue:
        """The committed Message payload as a JSON value."""

        return self.frame.payload

    @property
    def claimed(self) -> bool:
        return self.claimed_by is not None

    @property
    def unowned(self) -> bool:
        """Whether no consumer claimed this input."""

        return self.claimed_by is None

    def message(self, definitions: EffectiveMessageDefinitionRegistry) -> FramedMessage:
        """The input decoded as the Message it stands for."""

        return self.frame.framed_message(definitions)


__all__ = ["InboxEntry", "RunDelivery"]
