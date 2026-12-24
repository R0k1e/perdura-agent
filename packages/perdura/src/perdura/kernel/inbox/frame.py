"""The committed Message an Inbox input stands for, as the Inbox keeps it."""

from __future__ import annotations

from typing import Annotated, Protocol, Self, runtime_checkable

from perdura.abi.json import validate_json_object_projection
from perdura.abi.notice.message import (
    ExternalProtocolData,
    Message,
    MessageMeta,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.message_log import FramedMessage
from perdura.primitive.identities import MessageId, SchemaVersion
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    JsonValue,
    model_validator,
)


@runtime_checkable
class ReferencedInboxMessage(Protocol):
    def source_framed_message(
        self, definitions: EffectiveMessageDefinitionRegistry
    ) -> FramedMessage: ...


class RunInboxFrame(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    schema_version: SchemaVersion
    meta: MessageMeta
    # The Message payload as a JSON value, not as the JSON text of one. A
    # string here is escaped a second time when the record holding it is
    # serialized, which cost about half of every stored frame: the largest row
    # of the store that first hit SQLite's per-value ceiling was 883,759,860
    # bytes of job.task_inbox_frame carrying a 445,366,383-byte step.report
    # payload. Every consumer already called parse_json_object on it, so
    # holding the value costs nothing to read either.
    #
    # Type-boundary rationale: the frame is generic over every registered
    # Message name, so its payload's model is known only to the definition
    # registry `framed_message` decodes through. This is the same boundary the
    # string form already stood at; only its encoding changes. The annotation
    # is a JsonValue the schema closure accepts, narrowed to an object by the one
    # projection validator, so "a Message payload is a JSON object" keeps one
    # authority rather than gaining a second.
    payload: Annotated[
        JsonValue,
        BeforeValidator(
            lambda value: validate_json_object_projection(
                value,
                location="RunInboxFrame.payload",
            )
        ),
        ExternalProtocolData(protocol="run.inbox_frame.payload"),
    ]

    @model_validator(mode="after")
    def _validate_identity(self) -> Self:
        if self.meta.id != self.message_id:
            raise ValueError(
                "RunInboxFrame.meta: Message identity mismatch; "
                f"message_id={self.message_id!r} meta_id={self.meta.id!r}"
            )
        return self

    def framed_message(
        self,
        definitions: EffectiveMessageDefinitionRegistry,
    ) -> FramedMessage:
        payload = definitions.decode_payload(
            self.meta.name,
            self.schema_version,
            self.payload,
        )
        if isinstance(payload, ReferencedInboxMessage):
            return payload.source_framed_message(definitions)
        return self.schema_version, Message(meta=self.meta, data=payload)


def inbox_frame(message: Message, schema_version: SchemaVersion) -> RunInboxFrame:
    """The committed Message as the Inbox keeps it."""

    return RunInboxFrame(
        message_id=message.meta.id,
        schema_version=schema_version,
        meta=message.meta,
        payload=message.data.model_dump(mode="json"),
    )


__all__ = ["ReferencedInboxMessage", "RunInboxFrame", "inbox_frame"]
