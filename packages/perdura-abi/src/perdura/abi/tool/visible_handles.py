from __future__ import annotations

from collections.abc import Generator, Mapping
from types import MappingProxyType
from typing import ClassVar, Literal, NotRequired, TypedDict

from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.channel import (
    AgentChannelMessagePage,
    AgentChannelMessageView,
    AgentChannelReplyThreadPage,
    ChannelOperation,
    ProjectedAttachment,
)
from perdura.abi.plugin.interaction_protocol import (
    INTERACTION_REQUEST_HANDLE_TYPES,
    PERSON_PRESENT_METHODS,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    PermissionRequest,
)
from perdura.abi.plugin.security import (
    OpaqueSecretRef,
)
from perdura.abi.tool.async_result import (
    InteractionDeliveryFailed,
    InteractionHandleError,
)
from perdura.abi.tool.communication_message import (
    COMMUNICATION_MESSAGE_HANDLE_TYPE,
    CommunicationMessageHandle,
    read_channel_messages,
    read_channel_reply_thread,
    send_to_channel,
)
from perdura.abi.tool.definition import ToolCallOutcome
from perdura.abi.tool.gist import cut, digest_outcome
from perdura.abi.tool.handle import (
    BaseHandle,
    HandleTool,
    ResultCapability,
    mark_result,
)
from perdura.abi.tool.handle_status import ResultState
from perdura.abi.tool.registration import builtin_handle
from perdura.abi.tool.released_call import (
    ReleasedCall,
    released_names_scope,
    released_result_read,
)
from perdura.abi.tool.reply_anchor import reply_anchor_message_id
from perdura.abi.tool.shape_documentation import ShapeDoc, shape_doc_from_model
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodExecutorKind,
    HandleMethodSpec,
    HandleSpec,
    InteractionEndpointProtocol,
    MessageEndpointProtocol,
    ReplyAnchorProtocol,
    ToolGist,
    ToolReturnKind,
    handle_method_contract,
)
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

_COMMUNICATION_MESSAGE_FIELDS = ("message_id",)
# A send to an IM or email account is delivered after the call returns; its
# outcome arrives later whatever it is, so silence never stands for success.
_EXTERNAL_SEND_OUTCOME = (
    "A message bound for an IM or email account leaves after this call returns; "
    "how its service answered arrives later as communication.delivery_succeeded "
    "or communication.delivery_abandoned naming the returned message_id. "
)
# The message row is one name: every channel-bearing Handle's messages()/thread() names
# "ChannelMessageRow", "MessagesPage" or "ThreadPage" instead of retyping the literal.
_MESSAGE_ATTACHMENT_SHAPE = shape_doc_from_model(
    ProjectedAttachment,
    name="MessageAttachmentDict",
    summary="One attachment on a communication Message, readable at its own path.",
    descriptions={
        "name": "Original attachment filename.",
        "path": "Absolute capability path the attachment is readable at.",
    },
    type_text={"name": "str", "path": "str"},
)
_CHANNEL_MESSAGE_ROW_SHAPE = shape_doc_from_model(
    AgentChannelMessageView,
    name="ChannelMessageDict",
    summary="One persisted communication Message projected for the Agent.",
    descriptions={
        "message_id": "Stable canonical Message identifier.",
        "channel": "Owning channel id.",
        "meta": "Structured message metadata (sender, reply parent, reply summary).",
        "data": "Discriminated message content: text, media, or interaction data.",
        "attachments": (
            "Attached files, each readable at its absolute capability path."
        ),
        "created_at": "Canonical creation timestamp.",
    },
    type_text={
        "message_id": "str",
        "channel": "str",
        "meta": "dict[str, object]",
        "data": "dict[str, object]",
        "attachments": "list[MessageAttachmentDict]",
        "created_at": "float",
    },
)
_MESSAGES_PAGE_SHAPE = shape_doc_from_model(
    AgentChannelMessagePage,
    name="MessagesPageDict",
    summary="One newest-first bounded page returned by handle.messages().",
    descriptions={
        "messages": "Messages in this page, newest first.",
        "has_more": "Whether an older page remains.",
        "next_cursor": "Opaque cursor for the next older page, when has_more is true.",
    },
    type_text={
        "messages": "list[ChannelMessageDict]",
        "has_more": "bool",
        "next_cursor": "str | None",
    },
)
_THREAD_PAGE_SHAPE = shape_doc_from_model(
    AgentChannelReplyThreadPage,
    name="ThreadPageDict",
    summary="One rooted reply thread page returned by handle.thread().",
    descriptions={
        "root": "The Message this thread is rooted at.",
        "replies": "Replies to the root, oldest first, in this bounded page.",
        "has_more": "Whether older replies remain.",
        "next_cursor": "Opaque cursor for the next older page, when has_more is true.",
    },
    type_text={
        "root": "ChannelMessageDict",
        "replies": "list[ChannelMessageDict]",
        "has_more": "bool",
        "next_cursor": "str | None",
    },
)


def channel_message_shape_docs() -> tuple[ShapeDoc, ...]:
    """Shared message/page Shapes named once and reused by every channel-bearing Handle."""

    return (
        _MESSAGE_ATTACHMENT_SHAPE,
        _CHANNEL_MESSAGE_ROW_SHAPE,
        _MESSAGES_PAGE_SHAPE,
        _THREAD_PAGE_SHAPE,
    )


class InteractionInputField(TypedDict):
    """Python-side field shape for request_input payloads.

    This helper exists only for Python editor/runtime typing. Agent-facing
    public signatures must still inline this structure directly instead of
    requiring the agent to learn ``InteractionInputField`` first.
    """

    key: NotRequired[str]
    label: NotRequired[str]
    description: NotRequired[str]
    required: NotRequired[bool]
    multiline: NotRequired[bool]
    default: NotRequired[str]


class InteractionSecretField(TypedDict):
    """Python-side field shape for request_secret payloads.

    Public signatures inline this structure directly; this local helper name
    is not part of the first-call contract.
    """

    key: NotRequired[str]
    name: NotRequired[str]
    label: NotRequired[str]
    description: NotRequired[str]
    required: NotRequired[bool]


class InteractionChoiceOption(TypedDict):
    """Python-side option shape for request_choice / request_choices payloads.

    Public signatures inline the option row directly so the agent can call the
    interaction surface without a second lookup.
    """

    value: str
    label: str
    description: NotRequired[str]


class InteractionDecisionResult(BaseModel):
    """Python-side result shape for approval requests.

    This is an internal typing helper only; the public handle contract expands
    the result structure inline.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: str
    message_id: str | None = None
    decision: str | None = None
    comment: str | None = None


class InteractionConfirmationResult(BaseModel):
    """Python-side result shape for confirmation requests."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: str
    message_id: str | None = None
    confirmed: bool | None = None
    comment: str | None = None


class InteractionInputResult(BaseModel):
    """Python-side answer to `request_input`.

    This is an internal typing helper only; the public handle contract expands
    the result structure inline.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: str
    message_id: str | None = None
    values: dict[str, JsonValue] | None = None
    comment: str | None = None


class InteractionSecretResult(BaseModel):
    """Python-side answer to `request_secret`.

    This is an internal typing helper only; the public handle contract expands
    the result structure inline.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: str
    message_id: str | None = None
    scope: Literal[OwnerScopeKind.CONTEXT] | None = None
    secret_refs: dict[str, OpaqueSecretRef] | None = None
    comment: str | None = None


class InteractionRequestState(BaseModel):
    """Canonical delivery/response state for one interaction request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: str
    message_id: str
    delivery_id: str = ""
    provider_message_id: str = ""
    error: JsonValue | None = None
    comment: str | None = None


class InteractionChooseOneResult(BaseModel):
    """Python-side answer to `request_choice`.

    This is an internal typing helper only; the public handle contract expands
    the result structure inline.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: str
    message_id: str | None = None
    value: str | None = None
    other_text: str | None = None


class InteractionChooseManyResult(BaseModel):
    """Python-side answer to `request_choices`.

    This is an internal typing helper only; the public handle contract expands
    the result structure inline.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: str
    message_id: str | None = None
    values: list[str] | None = None
    other_text: str | None = None


_APPROVAL_RESULT_SHAPE = shape_doc_from_model(
    InteractionDecisionResult,
    name="ApprovalResultDict",
    summary="Terminal answer to request_approval, returned by awaiting the ApprovalRequestHandle.",
    descriptions={
        "status": "Terminal interaction status.",
        "message_id": "The answering Message's identifier, once answered.",
        "decision": "The approval decision, once answered.",
        "comment": "Optional free-text comment the responder attached.",
    },
    type_text={
        "status": "str",
        "message_id": "str | None",
        "decision": "str | None",
        "comment": "str | None",
    },
)
_CONFIRMATION_RESULT_SHAPE = shape_doc_from_model(
    InteractionConfirmationResult,
    name="ConfirmationResultDict",
    summary="Terminal answer to request_confirmation, returned by awaiting the ConfirmationRequestHandle.",
    descriptions={
        "status": "'answered' when the responder said yes; 'declined' when they said no.",
        "message_id": "The answering Message's identifier, once answered.",
        "confirmed": "Whether the responder confirmed, once answered.",
        "comment": "Optional free-text comment the responder attached.",
    },
    type_text={
        "status": "str",
        "message_id": "str | None",
        "confirmed": "bool | None",
        "comment": "str | None",
    },
)
_INPUT_RESULT_SHAPE = shape_doc_from_model(
    InteractionInputResult,
    name="InputResultDict",
    summary="Terminal answer to request_input, returned by awaiting the InputRequestHandle.",
    descriptions={
        "status": "'answered' when the responder submitted the form; 'declined' when they declined it.",
        "message_id": "The answering Message's identifier, once answered.",
        "values": "The submitted field values keyed by field key; None when declined, so a field's default was not accepted.",
        "comment": "Optional free-text comment the responder attached.",
    },
    type_text={
        "status": "str",
        "message_id": "str | None",
        "values": "dict[str, object] | None",
        "comment": "str | None",
    },
)
_SECRET_RESULT_SHAPE = shape_doc_from_model(
    InteractionSecretResult,
    name="SecretResultDict",
    summary="Terminal answer to request_secret, returned by awaiting the SecretRequestHandle.",
    descriptions={
        "status": "'answered' when the responder submitted the secrets; 'declined' when they declined.",
        "message_id": "The answering Message's identifier, once answered.",
        "scope": "Where the submitted secrets were placed; None when declined.",
        "secret_refs": "Opaque secret references keyed by field key; None when declined.",  # pragma: allowlist secret
        "comment": "Optional free-text comment the responder attached.",
    },
    type_text={
        "status": "str",
        "message_id": "str | None",
        "scope": "Literal['context'] | None",
        "secret_refs": "dict[str, object] | None",  # pragma: allowlist secret
        "comment": "str | None",
    },
)
_CHOOSE_ONE_RESULT_SHAPE = shape_doc_from_model(
    InteractionChooseOneResult,
    name="ChooseOneResultDict",
    summary="Terminal answer to request_choice, returned by awaiting the ChooseOneRequestHandle.",
    descriptions={
        "status": "Terminal interaction status.",
        "message_id": "The answering Message's identifier, once answered.",
        "value": "The chosen option's value, or None when the responder typed an answer instead of choosing.",
        "other_text": "What the responder typed, instead of or beside an option; empty when nothing was typed.",
    },
    type_text={
        "status": "str",
        "message_id": "str | None",
        "value": "str | None",
        "other_text": "str | None",
    },
)
_CHOOSE_MANY_RESULT_SHAPE = shape_doc_from_model(
    InteractionChooseManyResult,
    name="ChooseManyResultDict",
    summary="Terminal answer to request_choices, returned by awaiting the ChooseManyRequestHandle.",
    descriptions={
        "status": "Terminal interaction status.",
        "message_id": "The answering Message's identifier, once answered.",
        "values": "The chosen options' values; empty when the responder typed an answer instead of choosing.",
        "other_text": "What the responder typed, instead of or beside the options; empty when nothing was typed.",
    },
    type_text={
        "status": "str",
        "message_id": "str | None",
        "values": "list[str] | None",
        "other_text": "str | None",
    },
)


def interaction_result_shape_docs() -> tuple[ShapeDoc, ...]:
    """The six named terminal-answer Shapes, one per interaction intent.

    Awaiting a per-intent request Handle yields exactly one of them.
    """

    return (
        _APPROVAL_RESULT_SHAPE,
        _CONFIRMATION_RESULT_SHAPE,
        _INPUT_RESULT_SHAPE,
        _SECRET_RESULT_SHAPE,
        _CHOOSE_ONE_RESULT_SHAPE,
        _CHOOSE_MANY_RESULT_SHAPE,
    )


def interaction_request_state_shape_doc() -> ShapeDoc:
    """The Shape ``interaction_request.state()`` returns.

    Derived from ``InteractionRequestState`` (declared below), the exact model
    ``interaction_request.state()`` validates its result into. The literal it
    replaces omitted ``comment`` entirely and rendered ``delivery_id`` /
    ``provider_message_id`` as always-present, though both default to ``""``
    on the model and so are optional -- both are corrected here, since the
    model is authoritative once the Shape is derived from it rather than
    hand-copied.
    """

    return shape_doc_from_model(
        InteractionRequestState,
        name="InteractionRequestStateDict",
        summary="Delivery/response lifecycle state, returned by interaction_request.state().",
        descriptions={
            "state": "Canonical delivery/response lifecycle state.",
            "message_id": "This interaction request's own Message identifier.",
            "delivery_id": "Provider delivery attempt identifier, once delivery starts.",
            "provider_message_id": "Provider-native message identifier, once delivered.",
            "error": "Structured delivery error detail, present only after delivery_failed; its possibly_delivered is true when the request may have arrived all the same.",
            "comment": "Optional free-text comment the responder attached, once answered.",
        },
        type_text={
            "state": (
                "Literal['delivery_pending', 'awaiting_response', 'answered', "
                "'delivery_failed', 'invalid', 'unanswerable', 'policy_refused']"
            ),
            "message_id": "str",
            "delivery_id": "str",
            "provider_message_id": "str",
            "error": "object | None",
            "comment": "str | None",
        },
    )


def _require_channel_handle(handle: BaseHandle) -> ChannelHandle:
    if not isinstance(handle, ChannelHandle):
        raise RuntimeError(
            "channel handle tool bound to an unsupported communication Handle; "
            f"handle_type={type(handle).__qualname__!r}"
        )
    return handle


def _require_reply_anchor(handle: BaseHandle) -> ChannelHandle:
    """The Handle, when it carries the received message a reply answers."""

    channel = _require_channel_handle(handle)
    if not channel.reply_to_message_id:
        raise PermissionError(
            "ChannelHandle.reply needs a received message to answer; this Handle "
            "carries no reply_to_message_id. Use send() for a new message, or the "
            "Handle of the message you answer (me.get(message_id))."
        )
    return channel


def _require_person_present(handle: BaseHandle, method_name: str) -> ChannelHandle:
    """The Handle, when a person is present on its channel to answer a card."""

    channel = _require_channel_handle(handle)
    if not channel.person_present:
        raise PermissionError(
            f"ChannelHandle.{method_name} needs a person on this channel; this "
            "Handle's person_present is False. Ask on me.dashboard or on the "
            "Handle of a message a person sent."
        )
    return channel


def _require_interaction_request_handle(
    handle: BaseHandle,
) -> _InteractionRequestHandle:
    if not isinstance(handle, _InteractionRequestHandle):
        raise RuntimeError(
            "interaction request tool bound to a non-interaction-request Handle; "
            f"handle_type={type(handle).__qualname__!r}"
        )
    return handle


def _interaction_query_result(result: object, *, operation: str) -> JsonObject:
    if not isinstance(result, dict):
        raise RuntimeError(
            f"{operation}: expected object result; actual_type={type(result).__name__!r}"
        )
    projected = {str(key): value for key, value in result.items()}
    request_message_id = projected.pop("request_message_id", None)
    if request_message_id is not None:
        projected["message_id"] = request_message_id
    state = projected.get("state")
    if state not in {
        "delivery_pending",
        "awaiting_response",
        "answered",
        "delivery_failed",
        "invalid",
        "unanswerable",
        "policy_refused",
    }:
        raise RuntimeError(
            f"{operation}: expected canonical interaction state; state={state!r}"
        )
    return TypeAdapter(JsonObject).validate_python(projected)


def _result_dict(model: BaseModel) -> dict[str, object]:
    """One validated result as the plain dict the Agent reads by key.

    Every declared field is present, ``None`` included, exactly as
    ``model_dump`` would emit it; a field value keeps its own type, so the
    opaque secret references of a collected secret stay opaque values
    the Agent passes on and never read into.
    """

    return {name: getattr(model, name) for name in type(model).model_fields}


def _interaction_terminal_result(
    result: object,
    *,
    intent: InteractionIntent,
) -> dict[str, object]:
    if intent is InteractionIntent.APPROVAL:
        return _result_dict(
            TypeAdapter(InteractionDecisionResult).validate_python(result)
        )
    if intent is InteractionIntent.CONFIRMATION:
        return _result_dict(
            TypeAdapter(InteractionConfirmationResult).validate_python(result)
        )
    if intent is InteractionIntent.COLLECT_INPUT:
        return _result_dict(TypeAdapter(InteractionInputResult).validate_python(result))
    if intent is InteractionIntent.COLLECT_SECRET:
        return _result_dict(
            TypeAdapter(InteractionSecretResult).validate_python(result)
        )
    if intent is InteractionIntent.CHOOSE_ONE:
        return _result_dict(
            TypeAdapter(InteractionChooseOneResult).validate_python(result)
        )
    if intent is InteractionIntent.CHOOSE_MANY:
        return _result_dict(
            TypeAdapter(InteractionChooseManyResult).validate_python(result)
        )
    raise ValueError(
        "_interaction_terminal_result: unsupported interaction intent; "
        f"intent={intent.value!r}"
    )


async def _create_interaction_request[RequestHandleT: _InteractionRequestHandle](
    *,
    channel_id: str,
    op_name: str,
    data: JsonObject,
    handle_class: type[RequestHandleT],
) -> RequestHandleT:
    """Commit one interaction request and return its Message-native descriptor."""
    ctx = get_sandbox_ctx()
    raw_result = await ctx.sys_call(
        op_name,
        {"channel_id": channel_id, **data},
    )
    if not isinstance(raw_result, dict):
        raise RuntimeError(
            f"{op_name}: expected object result; actual_type={type(raw_result).__name__!r}"
        )
    request_message_id = raw_result.get("request_message_id")
    returned_intent = raw_result.get("interaction_intent")
    if not isinstance(request_message_id, str) or request_message_id.strip() == "":
        raise RuntimeError(
            f"{op_name}: missing committed request Message identity; "
            f"request_message_id={request_message_id!r}"
        )
    expected_intent = handle_class.interaction_intent
    if returned_intent != expected_intent.value:
        raise RuntimeError(
            f"{op_name}: committed request intent mismatch; "
            f"expected={expected_intent.value!r} actual={returned_intent!r}"
        )
    return handle_class(message_id=request_message_id)


def _encode_input_field(field: InteractionInputField | str) -> JsonValue:
    if isinstance(field, str):
        return {"key": field, "label": field}
    encoded: dict[str, JsonValue] = {}
    for key in ("key", "label", "description", "required", "multiline", "default"):
        value = field.get(key)
        if value is not None:
            encoded[key] = value
    return encoded


def _encode_secret_field(field: InteractionSecretField | str) -> JsonValue:
    if isinstance(field, str):
        return field
    encoded: dict[str, JsonValue] = {}
    for key in ("key", "name", "label", "description", "required"):
        value = field.get(key)
        if value is not None:
            encoded[key] = value
    return encoded


def _encode_choice_option(option: InteractionChoiceOption | str) -> JsonValue:
    if isinstance(option, str):
        return {"value": option, "label": option}
    encoded: dict[str, JsonValue] = {"value": option["value"], "label": option["label"]}
    description = option.get("description")
    if description is not None:
        encoded["description"] = description
    return encoded


_REQUESTED_PERMISSIONS = TypeAdapter(tuple[PermissionRequest, ...])


class _ChannelSendProjectionOwnerBase:
    """Shared notice-classification owner for channel `send` tool methods.

    Extracted as a module-level base so every concrete `send` tool (the base
    channel handle and IM session override) shares one authoritative reduce /
    guide policy without re-subclassing a metaclass-descriptor nested class.
    """


_MESSAGE_TEXT_CHARS = 120


def _message_brief(message: object) -> dict[str, object] | None:
    """Who sent one message and how its text starts."""

    if not isinstance(message, Mapping):
        return None
    meta = message.get("meta")
    data = message.get("data")
    brief: dict[str, object] = {
        "sender_name": meta.get("sender_name") if isinstance(meta, Mapping) else None
    }
    if isinstance(data, Mapping):
        text = data.get("text")
        if isinstance(text, str):
            brief["text"] = cut(text, _MESSAGE_TEXT_CHARS)
        else:
            brief["kind"] = data.get("kind")
    return brief


def _page_digest(page: JsonObject, *, listed: str) -> dict[str, object]:
    messages = page.get(listed)
    rows = messages if isinstance(messages, list) else []
    digest: dict[str, object] = {
        "items": len(rows),
        "has_more": page.get("has_more"),
    }
    last = _message_brief(rows[-1]) if rows else None
    if last is not None:
        digest["last"] = last
    return digest


def _messages_page_digest(page: JsonObject) -> object:
    """``{items, has_more, last}`` of one page of a channel's messages."""

    return _page_digest(page, listed="messages")


def _thread_page_digest(page: JsonObject) -> object:
    """``{items, has_more, root, last}`` of one page of a reply thread."""

    digest = _page_digest(page, listed="replies")
    root = _message_brief(page.get("root"))
    if root is not None:
        digest["root"] = root
    return digest


class _ChannelMessagesTool(HandleTool):
    async def __call__(
        self,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> ToolCallOutcome[JsonObject]:
        handle = _require_channel_handle(self._handle)
        channel_id = await handle._addressed_channel_id(method_name="messages")
        return digest_outcome(
            await read_channel_messages(channel_id, limit=limit, cursor=cursor),
            _messages_page_digest,
        )


class _ChannelThreadTool(HandleTool):
    async def __call__(
        self,
        *,
        reply_to: object = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> ToolCallOutcome[JsonObject]:
        handle = _require_channel_handle(self._handle)
        channel_id = await handle._addressed_channel_id(method_name="thread")
        explicit_reply_to = (
            reply_anchor_message_id(reply_to) if reply_to is not None else ""
        )
        resolved_reply_to = explicit_reply_to or handle.reply_to_message_id
        if not resolved_reply_to:
            raise ValueError(
                "ChannelHandle.thread: missing reply anchor; provide a "
                "ReplyAnchorProtocol Handle or use a Handle carrying the "
                "trusted inbound message anchor."
            )
        return digest_outcome(
            await read_channel_reply_thread(
                channel_id,
                reply_to_message_id=resolved_reply_to,
                limit=limit,
                cursor=cursor,
            ),
            _thread_page_digest,
        )


class _ChannelReplyTool(_ChannelSendProjectionOwnerBase, HandleTool):
    async def __call__(
        self,
        text: str | OpaqueSecretRef,
        *,
        files: list[str] | None = None,
    ) -> CommunicationMessageHandle:
        handle = _require_reply_anchor(self._handle)
        channel_id = await handle._addressed_channel_id(method_name="reply")
        return await send_to_channel(
            channel_id,
            text,
            implicit_reply_to_message_id=handle.reply_to_message_id,
            files=files,
        )


# HandleTool resolves its declaration by the concrete nested method name. These
# shared implementations are assigned to the `messages`, `thread` and `reply`
# slots of the channel Handles, so their runtime names must remain those
# public method names rather than their private implementation class names.
_ChannelMessagesTool.__name__ = "messages"
_ChannelThreadTool.__name__ = "thread"
_ChannelReplyTool.__name__ = "reply"


def channel_handle_method_contracts(receiver: str) -> tuple[HandleMethodSpec, ...]:
    """Build exact channel method declarations for one concrete Handle family.

    ``receiver`` no longer appears in a rendered signature (CAP-008: a Handle
    method is a method declaration inside its Handle's class block, carrying
    no receiver); it is kept as the caller's identity for the one description
    branch below that differs for a channel a person reads.
    """

    if not receiver.isidentifier():
        raise ValueError(
            "channel_handle_method_contracts: receiver must be an identifier; "
            f"receiver={receiver!r}"
        )
    is_user_channel = receiver in {"channel", "handle"}
    # Only a channel a person reads says this. An IM session carries text to a
    # transport that displays Markdown as the characters it is made of, where the
    # same advice would make a message harder to read rather than easier.
    send_rendering = (
        "Dashboard Markdown formats headings, lists, tables, fenced code and links; "
        "relative links such as [notes](notes.md) open files in me.workspace. "
        if is_user_channel
        else ""
    )
    send_alert = (
        "alert=True notifies the person and stays on Home until seen. "
        if is_user_channel
        else ""
    )
    send_alert_parameter = ", alert: bool = False" if is_user_channel else ""
    return (
        handle_method_contract(
            "send",
            description=(
                "Send one message to this conversation; files= attaches files. "
                "What one code sends here arrives in the order of its calls, "
                "also when they run together. "
                f"{_EXTERNAL_SEND_OUTCOME}{send_rendering}{send_alert}"
            ),
            signature=(
                "async def send(text: str | OpaqueSecretRef, *, "
                "reply_to: object | None = None, "
                f"files: list[str] | None = None{send_alert_parameter}) -> "
                f"{COMMUNICATION_MESSAGE_HANDLE_TYPE}"
            ),
            executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
            return_kind=ToolReturnKind.HANDLE,
            gist=ToolGist.VALUE,
            return_handle_type=COMMUNICATION_MESSAGE_HANDLE_TYPE,
            kernel_ops=frozenset({ChannelOperation.SEND.value}),
            result_authority=MessageAuthority.RUNTIME,
            # An IM session's sends act on that session, whichever Channel
            # carries them; other receivers address a Channel the runtime owns.
        ),
        handle_method_contract(
            "messages",
            description=("Return recent messages of this channel."),
            signature=(
                "async def messages(*, limit: int = 50, "
                "cursor: str | None = None) -> MessagesPageDict"
            ),
            executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
            return_kind=ToolReturnKind.VALUE,
            gist=ToolGist.DIGEST,
            kernel_ops=frozenset({ChannelOperation.MESSAGES.value}),
            result_authority=MessageAuthority.EXTERNAL,
        ),
        handle_method_contract(
            "thread",
            description=(
                "Read one rooted reply thread of this channel: reply_to names a "
                "message of that thread, as a send's returned Handle or a "
                "message id, and defaults to the received message this "
                "Handle answers; it is required on a Handle without one."
            ),
            signature=(
                "async def thread(*, reply_to: object | None = None, "
                "limit: int = 50, cursor: str | None = None) -> ThreadPageDict"
            ),
            executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
            return_kind=ToolReturnKind.VALUE,
            gist=ToolGist.DIGEST,
            kernel_ops=frozenset({ChannelOperation.THREAD.value}),
            result_authority=MessageAuthority.EXTERNAL,
        ),
    )


def channel_reply_method_contract() -> HandleMethodSpec:
    """The ``reply`` declaration a channel Handle carrying a received message admits."""

    return handle_method_contract(
        "reply",
        description=(
            "Reply to the received message this Handle carries "
            "(reply_to_message_id): the destination and reply anchor are fixed. "
            "Refuses on a Handle without a received message; use send() for a "
            "new message. Attach files with files=. For a Work delivery, pass the "
            "completed result's attachments list to files=. "
            f"{_EXTERNAL_SEND_OUTCOME}"
            "A Dashboard reader can follow file links as send describes."
        ),
        signature=(
            "async def reply(text: str | OpaqueSecretRef, *, "
            "files: list[str] | None = None) "
            f"-> {COMMUNICATION_MESSAGE_HANDLE_TYPE}"
        ),
        executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
        return_kind=ToolReturnKind.HANDLE,
        gist=ToolGist.VALUE,
        return_handle_type=COMMUNICATION_MESSAGE_HANDLE_TYPE,
        kernel_ops=frozenset({ChannelOperation.SEND.value}),
        result_authority=MessageAuthority.RUNTIME,
    )


# Which channel a reference addresses is not the whole of what it addresses.
# Restore rebuilds a Handle from its declared identity alone, so an endpoint, a
# reply anchor or a capability flag left out of it comes back empty and a
# threaded reply silently becomes a bare channel post. All four are set once at
# construction and never reassigned, which is what lets them be identity.
_CHANNEL_ENDPOINT_IDENTITY_FIELDS: tuple[str, ...] = (
    "channel_id",
    "owner_context_id",
    "reply_to_message_id",
    "person_present",
)


def channel_endpoint_protocol(
    receiver: str,
    *,
    required_identity_fields: tuple[str, ...] = ("channel_id",),
) -> MessageEndpointProtocol:
    """Bind the MessageEndpoint Protocol to one concrete public receiver."""

    send_method, messages_method, thread_method = channel_handle_method_contracts(
        receiver
    )
    return MessageEndpointProtocol(
        required_identity_fields=required_identity_fields,
        send_operation=ChannelOperation.SEND.value,
        messages_operation=ChannelOperation.MESSAGES.value,
        send_method=send_method,
        messages_method=messages_method,
        thread_operation=ChannelOperation.THREAD.value,
        thread_method=thread_method,
    )


def _released_channel_calls() -> dict[str, tuple[ReleasedCall, ...]]:
    """The calls of the four Handle types v0.1.4 had in place of this one.

    Which of them a Handle stands for follows from its two capability flags.
    """

    def call(prefix: str, method: str, **when: bool) -> ReleasedCall:
        return ReleasedCall(
            name=f"{prefix}.{method}",
            when=when,
            present_name_was_another_call=method in {"send", "messages", "thread"},
        )

    calls: dict[str, tuple[ReleasedCall, ...]] = {
        method: (
            call(
                "user_channel_reply",
                method,
                person_present=True,
                reply_to_message_id=True,
            ),
            call(
                "user_channel", method, person_present=True, reply_to_message_id=False
            ),
            call(
                "channel_reply", method, person_present=False, reply_to_message_id=True
            ),
        )
        for method in ("messages", "thread")
    }
    calls["send"] = (call("user_channel", "send", person_present=True),)
    calls["reply"] = (
        call("user_channel_reply", "reply", person_present=True),
        call("channel_reply", "reply", person_present=False),
    )
    for method in (request.name for request in InteractionEndpointProtocol().methods()):
        calls[method] = (
            call("user_channel_reply", method, reply_to_message_id=True),
            call("user_channel", method, reply_to_message_id=False),
        )
    return calls


_SIGNED_USER_REQUEST_METHODS = ("request_confirmation", *sorted(PERSON_PRESENT_METHODS))


@builtin_handle
class ChannelHandle(BaseHandle):
    """One channel this Context belongs to; its flags say what else it admits.

    Domain model: an Endpoint joins Channels through ChannelMember(channel_id,
    endpoint_id), a many-to-many relation. One ChannelHandle is bound to
    exactly ONE channel; send() always targets it, so there is no channel
    argument. Two capability flags, both identity, decide the rest:

    - ``reply_to_message_id`` names the received message the Handle answers;
      ``reply`` is admitted only when it is set, and ``thread`` defaults to it.
    - ``person_present`` says a person reads the channel; ``alert`` and the
      ``request_*`` cards are admitted only then.

    A method the flags do not admit raises PermissionError naming the flag.
    The request methods accept nested fragments such as input fields or choice
    options; the Agent-facing signatures expand them inline.
    """

    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="ChannelHandle",
        tier=HandleDisclosureTier.RESIDENT,
        catalog_signed_methods=("send", "reply", *_SIGNED_USER_REQUEST_METHODS),
        description=(
            "Send and read messages on one channel. reply answers the received "
            "message the Handle carries (reply_to_message_id); alert and the "
            "request_* cards need a person on the channel (person_present). A "
            "method the Handle's flags do not admit raises PermissionError."
        ),
        visible_prefix="channel",
        resource_type="communication",
        identity_fields=_CHANNEL_ENDPOINT_IDENTITY_FIELDS,
        custom_methods=(channel_reply_method_contract(),),
        protocols=(
            channel_endpoint_protocol("channel"),
            InteractionEndpointProtocol(receiver="channel"),
        ),
        released_as=_released_channel_calls(),
    )

    channel_id: str = Field(frozen=True)
    owner_context_id: ContextId = Field(frozen=True)
    reply_to_message_id: str = Field(default="", frozen=True)
    person_present: bool = Field(default=False, frozen=True)

    async def _addressed_channel_id(self, *, method_name: str) -> str:
        """Return the channel every method of this handle addresses.

        This is the one place a subclass states the precondition its backing
        channel must satisfy before any message or interaction is committed, so
        a readiness rule is declared once instead of per method.
        """

        del method_name
        return self.channel_id

    class send(_ChannelSendProjectionOwnerBase, HandleTool):
        async def __call__(
            self,
            text: str | OpaqueSecretRef,
            *,
            reply_to: object = None,
            files: list[str] | None = None,
            alert: bool = False,
        ) -> CommunicationMessageHandle:
            handle = (
                _require_person_present(self._handle, "send(alert=True)")
                if alert
                else _require_channel_handle(self._handle)
            )
            channel_id = await handle._addressed_channel_id(method_name="send")
            return await send_to_channel(
                channel_id,
                text,
                reply_to=reply_to,
                implicit_reply_to_message_id=handle.reply_to_message_id,
                files=files,
                alert=alert,
            )

    reply: ClassVar[type[HandleTool]] = _ChannelReplyTool
    messages: ClassVar[type[HandleTool]] = _ChannelMessagesTool
    thread: ClassVar[type[HandleTool]] = _ChannelThreadTool

    class request_approval(HandleTool):
        async def __call__(
            self,
            permissions: list[dict[str, object]],
        ) -> ApprovalRequestHandle:
            handle = _require_person_present(self._handle, "request_approval")
            requested = _REQUESTED_PERMISSIONS.validate_python(permissions)
            channel_id = await handle._addressed_channel_id(
                method_name="request_approval"
            )
            return await _create_interaction_request(
                channel_id=channel_id,
                op_name="communication.request_approval",
                data={
                    "permissions": [
                        permission.model_dump(mode="json") for permission in requested
                    ],
                },
                handle_class=ApprovalRequestHandle,
            )

    class request_confirmation(HandleTool):
        async def __call__(
            self,
            question: str,
            *,
            body: str = "",
            comment_placeholder: str = "",
        ) -> ConfirmationRequestHandle:
            handle = _require_person_present(self._handle, "request_confirmation")
            channel_id = await handle._addressed_channel_id(
                method_name="request_confirmation"
            )
            return await _create_interaction_request(
                channel_id=channel_id,
                op_name="communication.request_confirmation",
                data={
                    "title": question,
                    "body": body,
                    "comment_placeholder": comment_placeholder,
                },
                handle_class=ConfirmationRequestHandle,
            )

    class request_input(HandleTool):
        async def __call__(
            self,
            question: str,
            fields: list[InteractionInputField | str],
            *,
            body: str = "",
        ) -> InputRequestHandle:
            handle = _require_person_present(self._handle, "request_input")
            channel_id = await handle._addressed_channel_id(method_name="request_input")
            encoded_fields: list[JsonValue] = [
                _encode_input_field(field) for field in fields
            ]
            return await _create_interaction_request(
                channel_id=channel_id,
                op_name=InteractionOperation.COLLECT_INPUT.value,
                data={"title": question, "body": body, "fields": encoded_fields},
                handle_class=InputRequestHandle,
            )

    class request_secret(HandleTool):
        async def __call__(
            self,
            question: str,
            fields: list[InteractionSecretField | str],
            *,
            body: str = "",
        ) -> SecretRequestHandle:
            handle = _require_person_present(self._handle, "request_secret")
            channel_id = await handle._addressed_channel_id(
                method_name="request_secret"
            )
            encoded_fields: list[JsonValue] = [
                _encode_secret_field(field) for field in fields
            ]
            return await _create_interaction_request(
                channel_id=channel_id,
                op_name=InteractionOperation.COLLECT_SECRET.value,
                data={
                    "title": question,
                    "body": body,
                    "fields": encoded_fields,
                    # A secret the Agent asks for is always its own Context's.
                    "scope": "context",
                },
                handle_class=SecretRequestHandle,
            )

    class request_choice(HandleTool):
        async def __call__(
            self,
            question: str,
            options: list[InteractionChoiceOption | str],
            *,
            body: str = "",
        ) -> ChooseOneRequestHandle:
            handle = _require_person_present(self._handle, "request_choice")
            channel_id = await handle._addressed_channel_id(
                method_name="request_choice"
            )
            encoded_options: list[JsonValue] = [
                _encode_choice_option(option) for option in options
            ]
            return await _create_interaction_request(
                channel_id=channel_id,
                op_name=InteractionOperation.CHOOSE_ONE.value,
                data={
                    "title": question,
                    "body": body,
                    "question": question,
                    "options": encoded_options,
                },
                handle_class=ChooseOneRequestHandle,
            )

    class request_choices(HandleTool):
        async def __call__(
            self,
            question: str,
            options: list[InteractionChoiceOption | str],
            *,
            body: str = "",
        ) -> ChooseManyRequestHandle:
            handle = _require_person_present(self._handle, "request_choices")
            channel_id = await handle._addressed_channel_id(
                method_name="request_choices"
            )
            encoded_options: list[JsonValue] = [
                _encode_choice_option(option) for option in options
            ]
            return await _create_interaction_request(
                channel_id=channel_id,
                op_name=InteractionOperation.CHOOSE_MANY.value,
                data={
                    "title": question,
                    "body": body,
                    "question": question,
                    "options": encoded_options,
                },
                handle_class=ChooseManyRequestHandle,
            )


RETIRED_CHANNEL_HANDLE_TYPES: Mapping[str, Mapping[str, JsonValue]] = MappingProxyType(
    {
        "ChannelReplyHandle": MappingProxyType({}),
        "UserChannelHandle": MappingProxyType({"person_present": True}),
        "UserChannelReplyHandle": MappingProxyType({"person_present": True}),
    }
)
"""Earlier channel Handle type names stored data may still carry.

Each decodes as a ``ChannelHandle`` with the capability flags its old type
stood for; the reply anchor was already part of the stored identity.
"""


class _InteractionRequestHandle(ResultCapability, BaseHandle):
    """Recoverable capability for one canonical interaction request Message.

    Not itself a Handle type: each interaction intent registers its own
    subclass, so the type an Agent holds says which answer ``await`` returns.
    Awaiting it waits for that typed answer, which is the result capability
    whether or not the answer travels as an operation result. The wait is its
    own read: cancelling the waiter leaves the request open.
    """

    interaction_intent: ClassVar[InteractionIntent]

    message_id: str = Field(frozen=True)

    def __await__(self) -> Generator[object, None, dict[str, object]]:
        return self._await_answer().__await__()

    async def _await_answer(self) -> dict[str, object]:
        handle = _require_interaction_request_handle(self)
        with released_names_scope(
            (released_result_read(type(handle).contract.visible_prefix),)
        ):
            result = await get_sandbox_ctx().sys_call(
                "communication.interaction_get",
                {
                    "request_message_id": handle.message_id,
                    "interaction_intent": handle.interaction_intent.value,
                    "settle_seconds": None,
                },
            )
        if isinstance(result, dict):
            state = result.get("state")
            if state == "policy_refused":
                raise InteractionHandleError(
                    "host policy refused this request before an operator "
                    f"decision; request_message_id={handle.message_id!r}"
                )
            if state == "delivery_failed":
                error = result.get("error")
                unconfirmed = isinstance(error, dict) and error.get(
                    "possibly_delivered"
                )
                raise InteractionDeliveryFailed(
                    (
                        "the interaction request may or may not have arrived, "
                        "because its provider did not confirm it; "
                        if unconfirmed
                        else "interaction provider delivery failed; "
                    )
                    + f"request_message_id={handle.message_id!r} "
                    f"delivery_id={result.get('delivery_id')!r} "
                    f"error={error!r}"
                )
        terminal = _interaction_terminal_result(
            result,
            intent=handle.interaction_intent,
        )
        mark_result(handle, ResultState.COMPLETED)
        return terminal

    class state(HandleTool):
        async def __call__(self) -> dict[str, object]:
            handle = _require_interaction_request_handle(self._handle)
            result = await get_sandbox_ctx().sys_call(
                "communication.interaction_state",
                {
                    "request_message_id": handle.message_id,
                    "interaction_intent": handle.interaction_intent.value,
                },
            )
            return _result_dict(
                InteractionRequestState.model_validate(
                    _interaction_query_result(
                        result,
                        operation="communication.interaction_state",
                    )
                )
            )


def _interaction_request_contract(
    intent: InteractionIntent,
    *,
    visible_prefix: str,
    result_shape: ShapeDoc,
) -> HandleSpec:
    """One intent's request Handle: awaiting it yields only that intent's answer."""

    return HandleSpec(
        handle_type=INTERACTION_REQUEST_HANDLE_TYPES[intent],
        tier=HandleDisclosureTier.CHAIN,
        description=(
            "Await and inspect one typed human interaction response. "
            f"await handle returns {result_shape.name} once answered and raises "
            "InteractionDeliveryFailed after terminal delivery failure, or when "
            "the provider never confirmed the request."
        ),
        visible_prefix=visible_prefix,
        resource_type="interaction",
        identity_fields=("message_id",),
        protocols=(ReplyAnchorProtocol(),),
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        custom_methods=(
            handle_method_contract(
                "state",
                description=(
                    "Return delivery_pending, awaiting_response, answered, "
                    "delivery_failed, invalid, unanswerable, or policy_refused "
                    "with canonical delivery evidence."
                ),
                signature="async def state() -> InteractionRequestStateDict",
                executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                result_authority=MessageAuthority.RUNTIME,
            ),
        ),
    )


@builtin_handle
class ApprovalRequestHandle(_InteractionRequestHandle):
    """One request_approval() interaction."""

    interaction_intent: ClassVar[InteractionIntent] = InteractionIntent.APPROVAL
    contract: ClassVar[HandleSpec] = _interaction_request_contract(
        InteractionIntent.APPROVAL,
        visible_prefix="comms.approval_request",
        result_shape=_APPROVAL_RESULT_SHAPE,
    )


@builtin_handle
class ConfirmationRequestHandle(_InteractionRequestHandle):
    """One request_confirmation() interaction."""

    interaction_intent: ClassVar[InteractionIntent] = InteractionIntent.CONFIRMATION
    contract: ClassVar[HandleSpec] = _interaction_request_contract(
        InteractionIntent.CONFIRMATION,
        visible_prefix="comms.confirmation_request",
        result_shape=_CONFIRMATION_RESULT_SHAPE,
    )


@builtin_handle
class InputRequestHandle(_InteractionRequestHandle):
    """One request_input() interaction."""

    interaction_intent: ClassVar[InteractionIntent] = InteractionIntent.COLLECT_INPUT
    contract: ClassVar[HandleSpec] = _interaction_request_contract(
        InteractionIntent.COLLECT_INPUT,
        visible_prefix="comms.input_request",
        result_shape=_INPUT_RESULT_SHAPE,
    )


@builtin_handle
class SecretRequestHandle(_InteractionRequestHandle):
    """One request_secret() interaction."""

    interaction_intent: ClassVar[InteractionIntent] = InteractionIntent.COLLECT_SECRET
    contract: ClassVar[HandleSpec] = _interaction_request_contract(
        InteractionIntent.COLLECT_SECRET,
        visible_prefix="comms.secret_request",
        result_shape=_SECRET_RESULT_SHAPE,
    )


@builtin_handle
class ChooseOneRequestHandle(_InteractionRequestHandle):
    """One request_choice() interaction."""

    interaction_intent: ClassVar[InteractionIntent] = InteractionIntent.CHOOSE_ONE
    contract: ClassVar[HandleSpec] = _interaction_request_contract(
        InteractionIntent.CHOOSE_ONE,
        visible_prefix="comms.choose_one_request",
        result_shape=_CHOOSE_ONE_RESULT_SHAPE,
    )


@builtin_handle
class ChooseManyRequestHandle(_InteractionRequestHandle):
    """One request_choices() interaction."""

    interaction_intent: ClassVar[InteractionIntent] = InteractionIntent.CHOOSE_MANY
    contract: ClassVar[HandleSpec] = _interaction_request_contract(
        InteractionIntent.CHOOSE_MANY,
        visible_prefix="comms.choose_many_request",
        result_shape=_CHOOSE_MANY_RESULT_SHAPE,
    )


def interaction_request_handle_classes() -> tuple[type[_InteractionRequestHandle], ...]:
    """Every per-intent interaction request Handle class, in intent order."""

    return (
        ApprovalRequestHandle,
        ConfirmationRequestHandle,
        InputRequestHandle,
        SecretRequestHandle,
        ChooseOneRequestHandle,
        ChooseManyRequestHandle,
    )


__all__ = [
    "RETIRED_CHANNEL_HANDLE_TYPES",
    "ApprovalRequestHandle",
    "ChannelHandle",
    "ChooseManyRequestHandle",
    "ChooseOneRequestHandle",
    "ConfirmationRequestHandle",
    "InputRequestHandle",
    "InteractionRequestState",
    "SecretRequestHandle",
    "channel_endpoint_protocol",
    "channel_handle_method_contracts",
    "channel_message_shape_docs",
    "channel_reply_method_contract",
    "interaction_request_handle_classes",
    "interaction_request_state_shape_doc",
    "interaction_result_shape_docs",
]
