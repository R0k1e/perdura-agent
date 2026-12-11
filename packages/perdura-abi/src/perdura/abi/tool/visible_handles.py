from __future__ import annotations

from collections.abc import Mapping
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
    HandleNotReady,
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
    comment: str | None = None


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
    comment: str | None = None


_APPROVAL_RESULT_SHAPE = shape_doc_from_model(
    InteractionDecisionResult,
    name="ApprovalResultDict",
    summary="Terminal answer to request_approval, returned by the ApprovalRequestHandle.get method.",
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
    summary="Terminal answer to request_confirmation, returned by the ConfirmationRequestHandle.get method.",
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
    summary="Terminal answer to request_input, returned by the InputRequestHandle.get method.",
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
    summary="Terminal answer to request_secret, returned by the SecretRequestHandle.get method.",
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
    summary="Terminal answer to request_choice, returned by the ChooseOneRequestHandle.get method.",
    descriptions={
        "status": "Terminal interaction status.",
        "message_id": "The answering Message's identifier, once answered.",
        "value": "The chosen option's value, or None when the responder typed an answer instead of choosing.",
        "other_text": "What the responder typed, instead of or beside an option; empty when nothing was typed.",
        "comment": "Optional free-text comment the responder attached.",
    },
    type_text={
        "status": "str",
        "message_id": "str | None",
        "value": "str | None",
        "other_text": "str | None",
        "comment": "str | None",
    },
)
_CHOOSE_MANY_RESULT_SHAPE = shape_doc_from_model(
    InteractionChooseManyResult,
    name="ChooseManyResultDict",
    summary="Terminal answer to request_choices, returned by the ChooseManyRequestHandle.get method.",
    descriptions={
        "status": "Terminal interaction status.",
        "message_id": "The answering Message's identifier, once answered.",
        "values": "The chosen options' values; empty when the responder typed an answer instead of choosing.",
        "other_text": "What the responder typed, instead of or beside the options; empty when nothing was typed.",
        "comment": "Optional free-text comment the responder attached.",
    },
    type_text={
        "status": "str",
        "message_id": "str | None",
        "values": "list[str] | None",
        "other_text": "str | None",
        "comment": "str | None",
    },
)


def interaction_result_shape_docs() -> tuple[ShapeDoc, ...]:
    """The six named terminal-answer Shapes, one per interaction intent.

    Each per-intent request Handle's ``get()`` names exactly one of them.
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
            "error": "Structured delivery error detail, present only after delivery_failed.",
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


def _require_channel_handle(handle: BaseHandle) -> ChannelHandle | ChannelReplyHandle:
    if not isinstance(handle, (ChannelHandle, ChannelReplyHandle)):
        raise RuntimeError(
            "channel handle tool bound to an unsupported communication Handle; "
            f"handle_type={type(handle).__qualname__!r}"
        )
    return handle


def _require_mailbox_reply_handle(handle: BaseHandle) -> ChannelReplyHandle:
    if not isinstance(handle, ChannelReplyHandle):
        raise RuntimeError(
            "mailbox reply tool bound to a non-mailbox reply Handle; "
            f"handle_type={type(handle).__qualname__!r}"
        )
    return handle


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


def _encode_input_field(field: InteractionInputField) -> JsonValue:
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


def _encode_choice_option(option: InteractionChoiceOption) -> JsonValue:
    encoded: dict[str, JsonValue] = {"value": option["value"], "label": option["label"]}
    description = option.get("description")
    if description is not None:
        encoded["description"] = description
    return encoded


_REQUESTED_PERMISSIONS = TypeAdapter(tuple[PermissionRequest, ...])


class _InteractionProjectionOwnerBase:
    _interaction_fields: ClassVar[tuple[str, ...]] = (
        "message_id",
        "interaction_intent",
        "error",
        "error_type",
    )
    _interaction_method_name: ClassVar[str] = ""


class _ChannelSendProjectionOwnerBase:
    """Shared notice-classification owner for channel `send` tool methods.

    Extracted as a module-level base so every concrete `send` tool (the base
    channel handle and IM session override) shares one authoritative reduce /
    guide policy without re-subclassing a metaclass-descriptor nested class.
    """


class _ChannelMessagesProjectionOwnerBase:
    """Shared notice-classification owner for channel `messages` tool methods."""


class _ChannelThreadProjectionOwnerBase(_ChannelMessagesProjectionOwnerBase):
    """Shared notice projection owner for bounded reply-thread reads."""


class _MailboxReplyProjectionOwnerBase(_ChannelSendProjectionOwnerBase):
    """Shared notice owner for anchored mailbox replies."""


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


class _ChannelMessagesTool(_ChannelMessagesProjectionOwnerBase, HandleTool):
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


class _ChannelThreadTool(_ChannelThreadProjectionOwnerBase, HandleTool):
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


class _MailboxReplyTool(_MailboxReplyProjectionOwnerBase, HandleTool):
    async def __call__(
        self,
        text: str | OpaqueSecretRef,
        *,
        files: list[str] | None = None,
    ) -> CommunicationMessageHandle:
        handle = _require_mailbox_reply_handle(self._handle)
        channel_id = await handle._addressed_channel_id(method_name="reply")
        return await send_to_channel(
            channel_id,
            text,
            implicit_reply_to_message_id=handle.reply_to_message_id,
            files=files,
        )


class _MailboxReplyThreadTool(_ChannelThreadProjectionOwnerBase, HandleTool):
    async def __call__(
        self,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> ToolCallOutcome[JsonObject]:
        handle = _require_mailbox_reply_handle(self._handle)
        channel_id = await handle._addressed_channel_id(method_name="thread")
        return digest_outcome(
            await read_channel_reply_thread(
                channel_id,
                reply_to_message_id=handle.reply_to_message_id,
                limit=limit,
                cursor=cursor,
            ),
            _thread_page_digest,
        )


# HandleTool resolves its declaration by the concrete nested method name. These
# shared implementations are assigned to `messages`, `thread`, and `reply`
# slots on several Handle classes, so their runtime names must remain those
# public method names rather than their private implementation class names.
_ChannelMessagesTool.__name__ = "messages"
_ChannelThreadTool.__name__ = "thread"
_MailboxReplyTool.__name__ = "reply"
_MailboxReplyThreadTool.__name__ = "thread"


def channel_handle_method_contracts(receiver: str) -> tuple[HandleMethodSpec, ...]:
    """Build exact channel method declarations for one concrete Handle family.

    ``receiver`` no longer appears in a rendered signature (CAP-008: a Handle
    method is a method declaration inside its Handle's class block, carrying
    no receiver); it is kept as the caller's identity for the one description
    branch below that differs for the user-facing channel.
    """

    if not receiver.isidentifier():
        raise ValueError(
            "channel_handle_method_contracts: receiver must be an identifier; "
            f"receiver={receiver!r}"
        )
    is_user_channel = receiver in {"user_channel", "handle"}
    # Only the user channel says this. Every other receiver carries text to an IM
    # transport that displays Markdown as the characters it is made of, where the
    # same advice would make a message harder to read rather than easier.
    send_rendering = (
        "Dashboard Markdown formats headings, lists, tables, fenced code and links; "
        "relative links such as [notes](notes.md) open files in me.workspace. "
        if is_user_channel
        else ""
    )
    send_alert = (
        "Use alert=True for news needing attention without an answer "
        "(a met condition, problem or conclusion): it notifies the user and stays "
        "on Home until seen; progress needs no alert, and decisions use interaction requests."
        if is_user_channel
        else ""
    )
    send_alert_parameter = ", alert: bool = False" if is_user_channel else ""
    return (
        handle_method_contract(
            "send",
            description=(
                "Send one message to this conversation. Attach files with files=. For a Work delivery, pass the completed result's attachments list to files=. "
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
            description=(
                "Return recent persisted messages for this communication channel"
                + (
                    "; a reply you have not read yet still counts: check here before concluding the person has not answered."
                    if is_user_channel
                    else "."
                )
            ),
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
                "mailbox item, and is required on a Handle that carries no "
                "inbound message."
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


def mailbox_reply_handle_method_contracts(
    receiver: str,
) -> tuple[HandleMethodSpec, ...]:
    """Build the anchored, reply-only mailbox Handle's method declarations.

    ``receiver`` is retained only for the identifier validation every caller
    already relies on; CAP-008 removes it from the rendered signature.
    """

    if not receiver.isidentifier():
        raise ValueError(
            "mailbox_reply_handle_method_contracts: receiver must be an identifier; "
            f"receiver={receiver!r}"
        )
    return (
        handle_method_contract(
            "reply",
            description=(
                "Reply to the exact inbound communication Message that produced "
                "this Handle: the destination and reply anchor are fixed, and a "
                "new communication needs an explicit destination Handle. "
                "Attach files with files=. For a Work delivery, pass the completed result's attachments list to files=. "
                f"{_EXTERNAL_SEND_OUTCOME}"
                "A Dashboard reader can follow file links as "
                "UserChannelHandle.send describes."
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
        ),
        handle_method_contract(
            "messages",
            description=(
                "Return recent persisted messages from the originating communication "
                "channel."
            ),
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
                "Read the rooted reply thread for the exact inbound communication "
                "Message that produced this Handle."
            ),
            signature=(
                "async def thread(*, limit: int = 50, cursor: str | None = None) "
                "-> ThreadPageDict"
            ),
            executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
            return_kind=ToolReturnKind.VALUE,
            gist=ToolGist.DIGEST,
            kernel_ops=frozenset({ChannelOperation.THREAD.value}),
            result_authority=MessageAuthority.EXTERNAL,
        ),
    )


# Which channel a reference addresses is not the whole of what it addresses.
# Restore rebuilds a Handle from its declared identity alone, so an endpoint
# and a reply anchor left out of it come back empty and a threaded reply
# silently becomes a bare channel post. All three are set once at construction
# and never reassigned, which is what lets them be identity.
_CHANNEL_ENDPOINT_IDENTITY_FIELDS: tuple[str, ...] = (
    "channel_id",
    "owner_context_id",
    "reply_to_message_id",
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


@builtin_handle
class ChannelHandle(BaseHandle):
    """Endpoint capability — "I, an endpoint, send/receive on ONE channel".

    Domain model: an Endpoint (with its own id) joins
    Channels through ChannelMember(channel_id, endpoint_id), a many-to-many
    relation. One ChannelHandle is bound to exactly ONE channel: an endpoint
    attached to multiple channels holds multiple ChannelHandles, one per channel.
    send() always targets this handle's bound channel — there is intentionally no
    channel argument.

    This class is a composable capability base: any handle subclassing it IS an
    endpoint and therefore carries its own endpoint identity (owner_context_id).
    Context Handles compose this capability for an explicitly admitted Channel,
    reusing send()/messages() rather than reimplementing them.
    """

    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="ChannelHandle",
        tier=HandleDisclosureTier.RESIDENT,
        catalog_signed_methods=("send",),
        description="Send and inspect persisted messages on one channel.",
        visible_prefix="channel",
        resource_type="communication",
        identity_fields=_CHANNEL_ENDPOINT_IDENTITY_FIELDS,
        protocols=(channel_endpoint_protocol("channel_handle"),),
    )

    channel_id: str = Field(frozen=True)
    owner_context_id: ContextId = Field(frozen=True)
    reply_to_message_id: str = Field(default="", frozen=True)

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
        ) -> CommunicationMessageHandle:
            handle = _require_channel_handle(self._handle)
            channel_id = await handle._addressed_channel_id(method_name="send")
            return await send_to_channel(
                channel_id,
                text,
                reply_to=reply_to,
                implicit_reply_to_message_id=handle.reply_to_message_id,
                files=files,
            )

    messages: ClassVar[type[HandleTool]] = _ChannelMessagesTool
    thread: ClassVar[type[HandleTool]] = _ChannelThreadTool


@builtin_handle
class ChannelReplyHandle(BaseHandle):
    """Reply-only capability reconstructed from one inbound mailbox Message."""

    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="ChannelReplyHandle",
        tier=HandleDisclosureTier.RESIDENT,
        catalog_signed_methods=("reply",),
        description=(
            "Reply to and inspect the exact communication Message that produced "
            "this mailbox Handle."
        ),
        visible_prefix="channel_reply",
        resource_type="communication_reply",
        identity_fields=_CHANNEL_ENDPOINT_IDENTITY_FIELDS,
        custom_methods=mailbox_reply_handle_method_contracts("channel_reply"),
        contract_shared_with="ChannelHandle",
    )

    channel_id: str = Field(frozen=True)
    owner_context_id: ContextId = Field(frozen=True)
    reply_to_message_id: str = Field(frozen=True)

    async def _addressed_channel_id(self, *, method_name: str) -> str:
        del method_name
        return self.channel_id

    reply: ClassVar[type[HandleTool]] = _MailboxReplyTool
    messages: ClassVar[type[HandleTool]] = _ChannelMessagesTool
    thread: ClassVar[type[HandleTool]] = _MailboxReplyThreadTool


class _RequestApprovalProjectionOwnerBase(_InteractionProjectionOwnerBase):
    _interaction_method_name: ClassVar[str] = "request_approval"


class _RequestConfirmationProjectionOwnerBase(_InteractionProjectionOwnerBase):
    _interaction_method_name: ClassVar[str] = "request_confirmation"


class _RequestInputProjectionOwnerBase(_InteractionProjectionOwnerBase):
    _interaction_method_name: ClassVar[str] = "request_input"


class _RequestSecretProjectionOwnerBase(_InteractionProjectionOwnerBase):
    _interaction_method_name: ClassVar[str] = "request_secret"


class _RequestChoiceProjectionOwnerBase(_InteractionProjectionOwnerBase):
    _interaction_method_name: ClassVar[str] = "request_choice"


class _RequestChoicesProjectionOwnerBase(_InteractionProjectionOwnerBase):
    _interaction_method_name: ClassVar[str] = "request_choices"


_SIGNED_USER_REQUEST_METHODS = ("request_confirmation", *sorted(PERSON_PRESENT_METHODS))


@builtin_handle
class UserChannelHandle(ChannelHandle):
    """Concrete user-reply channel with explicit human-interaction methods.

    These methods accept nested request fragments such as text-input fields,
    secret-field entries, or choice options. Agent-facing public signatures for
    this family expand those fragments inline instead of requiring a prior
    lookup of local helper names such as ``InteractionInputField`` or
    ``InteractionChoiceOption``.
    """

    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="UserChannelHandle",
        tier=HandleDisclosureTier.RESIDENT,
        catalog_signed_methods=("send", *_SIGNED_USER_REQUEST_METHODS),
        description=(
            "Send messages and request typed human interaction on one user channel."
        ),
        visible_prefix="user_channel",
        resource_type="communication",
        identity_fields=_CHANNEL_ENDPOINT_IDENTITY_FIELDS,
        contract_shared_with="ChannelHandle",
        protocols=(
            channel_endpoint_protocol("handle"),
            InteractionEndpointProtocol(receiver="handle"),
        ),
    )

    class send(_ChannelSendProjectionOwnerBase, HandleTool):
        async def __call__(
            self,
            text: str | OpaqueSecretRef,
            *,
            reply_to: object = None,
            files: list[str] | None = None,
            alert: bool = False,
        ) -> CommunicationMessageHandle:
            handle = _require_channel_handle(self._handle)
            channel_id = await handle._addressed_channel_id(method_name="send")
            return await send_to_channel(
                channel_id,
                text,
                reply_to=reply_to,
                implicit_reply_to_message_id=handle.reply_to_message_id,
                files=files,
                alert=alert,
            )

    class request_approval(_RequestApprovalProjectionOwnerBase, HandleTool):
        async def __call__(
            self,
            permissions: list[dict[str, object]],
        ) -> ApprovalRequestHandle:
            handle = _require_channel_handle(self._handle)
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

    class request_confirmation(_RequestConfirmationProjectionOwnerBase, HandleTool):
        async def __call__(
            self,
            title: str,
            body: str,
            *,
            comment_placeholder: str = "",
        ) -> ConfirmationRequestHandle:
            handle = _require_channel_handle(self._handle)
            channel_id = await handle._addressed_channel_id(
                method_name="request_confirmation"
            )
            return await _create_interaction_request(
                channel_id=channel_id,
                op_name="communication.request_confirmation",
                data={
                    "title": title,
                    "body": body,
                    "comment_placeholder": comment_placeholder,
                },
                handle_class=ConfirmationRequestHandle,
            )

    class request_input(_RequestInputProjectionOwnerBase, HandleTool):
        async def __call__(
            self,
            title: str,
            body: str,
            fields: list[InteractionInputField],
        ) -> InputRequestHandle:
            handle = _require_channel_handle(self._handle)
            channel_id = await handle._addressed_channel_id(method_name="request_input")
            encoded_fields: list[JsonValue] = [
                _encode_input_field(field) for field in fields
            ]
            return await _create_interaction_request(
                channel_id=channel_id,
                op_name=InteractionOperation.COLLECT_INPUT.value,
                data={"title": title, "body": body, "fields": encoded_fields},
                handle_class=InputRequestHandle,
            )

    class request_secret(_RequestSecretProjectionOwnerBase, HandleTool):
        async def __call__(
            self,
            title: str,
            body: str,
            fields: list[InteractionSecretField | str],
            *,
            scope: str,
        ) -> SecretRequestHandle:
            handle = _require_channel_handle(self._handle)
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
                    "title": title,
                    "body": body,
                    "fields": encoded_fields,
                    "scope": scope,
                },
                handle_class=SecretRequestHandle,
            )

    class request_choice(_RequestChoiceProjectionOwnerBase, HandleTool):
        async def __call__(
            self,
            title: str,
            body: str,
            question: str,
            options: list[InteractionChoiceOption],
        ) -> ChooseOneRequestHandle:
            handle = _require_channel_handle(self._handle)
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
                    "title": title,
                    "body": body,
                    "question": question,
                    "options": encoded_options,
                },
                handle_class=ChooseOneRequestHandle,
            )

    class request_choices(_RequestChoicesProjectionOwnerBase, HandleTool):
        async def __call__(
            self,
            title: str,
            body: str,
            question: str,
            options: list[InteractionChoiceOption],
        ) -> ChooseManyRequestHandle:
            handle = _require_channel_handle(self._handle)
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
                    "title": title,
                    "body": body,
                    "question": question,
                    "options": encoded_options,
                },
                handle_class=ChooseManyRequestHandle,
            )


@builtin_handle
class UserChannelReplyHandle(ChannelReplyHandle):
    """Reply-only user capability with the existing typed interactions."""

    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="UserChannelReplyHandle",
        tier=HandleDisclosureTier.RESIDENT,
        catalog_signed_methods=("reply", *_SIGNED_USER_REQUEST_METHODS),
        description=(
            "Reply to one inbound user communication and request typed interaction "
            "on its originating channel."
        ),
        visible_prefix="user_channel_reply",
        resource_type="communication_reply",
        identity_fields=_CHANNEL_ENDPOINT_IDENTITY_FIELDS,
        protocols=(InteractionEndpointProtocol(receiver="user_channel_reply"),),
        custom_methods=(*mailbox_reply_handle_method_contracts("user_channel_reply"),),
        # The catalog lists this Handle inside UserChannelHandle's entry,
        # naming only the methods it lacks and adds.
        contract_shared_with="UserChannelHandle",
    )

    request_approval: ClassVar[type[HandleTool]] = UserChannelHandle.request_approval
    request_confirmation: ClassVar[type[HandleTool]] = (
        UserChannelHandle.request_confirmation
    )
    request_input: ClassVar[type[HandleTool]] = UserChannelHandle.request_input
    request_secret: ClassVar[type[HandleTool]] = UserChannelHandle.request_secret
    request_choice: ClassVar[type[HandleTool]] = UserChannelHandle.request_choice
    request_choices: ClassVar[type[HandleTool]] = UserChannelHandle.request_choices


class _InteractionRequestHandle(ResultCapability, BaseHandle):
    """Recoverable capability for one canonical interaction request Message.

    Not itself a Handle type: each interaction intent registers its own
    subclass, so the type an Agent holds says which answer ``get`` returns.
    ``get`` reads that typed answer, which is the result capability whether or
    not the answer travels as an operation result.
    """

    interaction_intent: ClassVar[InteractionIntent]

    message_id: str = Field(frozen=True)

    class get(HandleTool):
        async def __call__(self) -> dict[str, object]:
            handle = _require_interaction_request_handle(self._handle)
            result = await get_sandbox_ctx().sys_call(
                "communication.interaction_get",
                {
                    "request_message_id": handle.message_id,
                    "interaction_intent": handle.interaction_intent.value,
                },
            )
            if isinstance(result, dict):
                state = result.get("state")
                if state in {"delivery_pending", "awaiting_response"}:
                    raise HandleNotReady(
                        "interaction request is not answered; "
                        f"request_message_id={handle.message_id!r} "
                        f"state={state!r}"
                    )
                if state == "policy_refused":
                    raise InteractionHandleError(
                        "host policy refused this request before an operator "
                        f"decision; request_message_id={handle.message_id!r}"
                    )
                if state == "delivery_failed":
                    raise InteractionDeliveryFailed(
                        "interaction provider delivery failed; "
                        f"request_message_id={handle.message_id!r} "
                        f"delivery_id={result.get('delivery_id')!r} "
                        f"error={result.get('error')!r}"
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
    """One intent's request Handle: its get() names only that intent's answer."""

    return HandleSpec(
        handle_type=INTERACTION_REQUEST_HANDLE_TYPES[intent],
        tier=HandleDisclosureTier.CHAIN,
        description="Await and inspect one typed human interaction response.",
        visible_prefix=visible_prefix,
        resource_type="interaction",
        identity_fields=("message_id",),
        protocols=(ReplyAnchorProtocol(),),
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        custom_methods=(
            handle_method_contract(
                "get",
                description=(
                    "Return this interaction's typed answer; raises HandleNotReady "
                    "while delivery or response is pending and "
                    "InteractionDeliveryFailed after terminal delivery failure."
                ),
                signature=f"async def get() -> {result_shape.name}",
                executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                result_authority=MessageAuthority.RUNTIME,
            ),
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
    "ApprovalRequestHandle",
    "ChannelHandle",
    "ChannelReplyHandle",
    "ChooseManyRequestHandle",
    "ChooseOneRequestHandle",
    "ConfirmationRequestHandle",
    "InputRequestHandle",
    "InteractionRequestState",
    "SecretRequestHandle",
    "UserChannelHandle",
    "UserChannelReplyHandle",
    "channel_endpoint_protocol",
    "channel_handle_method_contracts",
    "channel_message_shape_docs",
    "interaction_request_handle_classes",
    "interaction_request_state_shape_doc",
    "interaction_result_shape_docs",
    "mailbox_reply_handle_method_contracts",
]
