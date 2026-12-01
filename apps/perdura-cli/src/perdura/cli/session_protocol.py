"""Machine-only NDJSON protocol models owned by the CLI adapter."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal, NewType

from perdura.abi.json import JsonObject
from perdura.cli.local_im_profile import LocalIMProfileInput
from perdura.contracts.messaging.cursor import (
    MessageLogCursor,
    decode_message_log_cursor,
)
from perdura.contracts.public.context_creation import ContextCreateRequest
from perdura.primitive.identities import ChannelId, ContextId, MessageId
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    model_validator,
)

SessionRequestId = NewType("SessionRequestId", str)


class SessionInputKind(StrEnum):
    START = "session.start"
    ATTACH = "session.attach"
    SEND_MESSAGE = "message.send"
    FINISH = "session.finish"
    CANCEL = "session.cancel"


class SessionOutputKind(StrEnum):
    STARTED = "session.started"
    ATTACHED = "session.attached"
    MESSAGE_ACCEPTED = "message.accepted"
    MESSAGE_RECEIVED = "message.received"
    FINISHED = "session.finished"
    CANCELLED = "session.cancelled"
    ERROR = "error"


class SessionErrorCode(StrEnum):
    MALFORMED_INPUT = "malformed_input"
    UNKNOWN_CONTEXT = "unknown_context"
    INVALID_STATE = "invalid_state"
    APPLICATION_FAILURE = "application_failure"
    TRANSPORT_LOSS = "transport_loss"


class SessionBindingPhase(StrEnum):
    STARTING = "starting"
    ACTIVE = "active"
    FINISHING = "finishing"
    CANCELLING = "cancelling"
    CLOSED = "closed"
    FAILED = "failed"


class _ProtocolModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def context_creation_request(task: str, spec: JsonObject) -> ContextCreateRequest:
    creation_spec = dict(spec)
    goal = creation_spec.pop("goal", task)
    arguments = creation_spec.pop("args", {})
    return ContextCreateRequest.model_validate(
        {"goal": goal, "args": arguments, "spec": creation_spec}
    )


class SessionStartInput(_ProtocolModel):
    kind: Literal[SessionInputKind.START] = SessionInputKind.START
    request_id: SessionRequestId = Field(min_length=1)
    task: str = Field(min_length=1)
    spec: JsonObject
    im_profile: LocalIMProfileInput | None = None

    @model_validator(mode="after")
    def _validate_creation(self) -> SessionStartInput:
        context_creation_request(self.task, self.spec)
        return self


class SessionAttachInput(_ProtocolModel):
    kind: Literal[SessionInputKind.ATTACH] = SessionInputKind.ATTACH
    request_id: SessionRequestId = Field(min_length=1)
    context_id: ContextId
    after_cursor: MessageLogCursor | None = None

    @model_validator(mode="after")
    def _validate_context_cursor(self) -> SessionAttachInput:
        if self.after_cursor is not None:
            decode_message_log_cursor(self.after_cursor, context_id=self.context_id)
        return self


class MessageSendInput(_ProtocolModel):
    kind: Literal[SessionInputKind.SEND_MESSAGE] = SessionInputKind.SEND_MESSAGE
    request_id: SessionRequestId = Field(min_length=1)
    context_id: ContextId
    message: str = Field(min_length=1)


class SessionFinishInput(_ProtocolModel):
    kind: Literal[SessionInputKind.FINISH] = SessionInputKind.FINISH
    request_id: SessionRequestId = Field(min_length=1)
    context_id: ContextId


class SessionCancelInput(_ProtocolModel):
    kind: Literal[SessionInputKind.CANCEL] = SessionInputKind.CANCEL
    request_id: SessionRequestId = Field(min_length=1)
    context_id: ContextId


SessionInput = Annotated[
    SessionStartInput
    | SessionAttachInput
    | MessageSendInput
    | SessionFinishInput
    | SessionCancelInput,
    Field(discriminator="kind"),
]
SESSION_INPUT_ADAPTER = TypeAdapter(SessionInput)


class SessionStartedOutput(_ProtocolModel):
    kind: Literal[SessionOutputKind.STARTED] = SessionOutputKind.STARTED
    request_id: SessionRequestId
    context_id: ContextId
    channel_id: ChannelId
    cursor: MessageLogCursor


class SessionAttachedOutput(_ProtocolModel):
    kind: Literal[SessionOutputKind.ATTACHED] = SessionOutputKind.ATTACHED
    request_id: SessionRequestId
    context_id: ContextId
    channel_id: ChannelId
    cursor: MessageLogCursor


class MessageAcceptedOutput(_ProtocolModel):
    kind: Literal[SessionOutputKind.MESSAGE_ACCEPTED] = (
        SessionOutputKind.MESSAGE_ACCEPTED
    )
    request_id: SessionRequestId
    context_id: ContextId
    message_id: MessageId


class MessageReceivedOutput(_ProtocolModel):
    kind: Literal[SessionOutputKind.MESSAGE_RECEIVED] = (
        SessionOutputKind.MESSAGE_RECEIVED
    )
    context_id: ContextId
    event: JsonObject

    @model_validator(mode="after")
    def _require_committed_message_event(self) -> MessageReceivedOutput:
        if self.event.get("kind") != "message":
            raise ValueError("message.received requires a message ChannelEvent")
        if self.event.get("cursor") is None:
            raise ValueError("message.received requires event.cursor")
        return self


class SessionFinishedOutput(_ProtocolModel):
    kind: Literal[SessionOutputKind.FINISHED] = SessionOutputKind.FINISHED
    request_id: SessionRequestId
    context_id: ContextId
    result: JsonObject


class SessionCancelledOutput(_ProtocolModel):
    kind: Literal[SessionOutputKind.CANCELLED] = SessionOutputKind.CANCELLED
    request_id: SessionRequestId
    context_id: ContextId
    result: JsonObject


class SessionErrorOutput(_ProtocolModel):
    kind: Literal[SessionOutputKind.ERROR] = SessionOutputKind.ERROR
    request_id: SessionRequestId | None = None
    context_id: ContextId | None = None
    code: SessionErrorCode
    message: str = Field(min_length=1)
    binding_state: SessionBindingPhase | None = None


SessionOutput = (
    SessionStartedOutput
    | SessionAttachedOutput
    | MessageAcceptedOutput
    | MessageReceivedOutput
    | SessionFinishedOutput
    | SessionCancelledOutput
    | SessionErrorOutput
)


def encode_session_output(output: SessionOutput, *, protocol_seq: int) -> str:
    if protocol_seq < 1:
        raise ValueError(
            "encode_session_output: protocol_seq must be positive; "
            f"protocol_seq={protocol_seq!r}"
        )
    payload = output.model_dump(mode="json")
    return (
        TypeAdapter(dict[str, object])
        .dump_json({"protocol_seq": protocol_seq, **payload})
        .decode("utf-8")
    )


__all__ = (
    "SESSION_INPUT_ADAPTER",
    "MessageAcceptedOutput",
    "MessageReceivedOutput",
    "MessageSendInput",
    "SessionAttachInput",
    "SessionAttachedOutput",
    "SessionBindingPhase",
    "SessionCancelInput",
    "SessionCancelledOutput",
    "SessionErrorCode",
    "SessionErrorOutput",
    "SessionFinishInput",
    "SessionFinishedOutput",
    "SessionInput",
    "SessionInputKind",
    "SessionOutput",
    "SessionOutputKind",
    "SessionRequestId",
    "SessionStartInput",
    "SessionStartedOutput",
    "encode_session_output",
)
