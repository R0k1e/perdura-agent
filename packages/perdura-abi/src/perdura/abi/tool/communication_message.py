"""Shared communication Handle send/read operations."""

from __future__ import annotations

from collections.abc import Generator
from typing import ClassVar

from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.json import JsonObject, JsonValue, project_boundary_model
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.channel import (
    AgentChannelMessagePage,
    AgentChannelReplyThreadPage,
    ChannelOperation,
)
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.abi.tool.based_on import based_on_scope, source_references
from perdura.abi.tool.handle import BaseHandle, HandleTool
from perdura.abi.tool.registration import builtin_handle
from perdura.abi.tool.reply_anchor import reply_anchor_message_id
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodExecutorKind,
    HandleProjectionSelect,
    HandleProjectionSpec,
    HandleScalarProjection,
    HandleSpec,
    HandleStateSpec,
    ReplyAnchorProtocol,
    ToolEffect,
    ToolGist,
    ToolReturnKind,
    handle_method_contract,
)
from pydantic import Field, TypeAdapter

COMMUNICATION_MESSAGE_HANDLE_TYPE = "CommunicationMessageHandle"
AWAIT_MESSAGE_REPLY = "communication.await_reply"
_JSON_OBJECT = TypeAdapter(JsonObject)
_CHANNEL_MESSAGE_PAGE_ADAPTER = TypeAdapter(AgentChannelMessagePage)
_CHANNEL_REPLY_THREAD_PAGE_ADAPTER = TypeAdapter(AgentChannelReplyThreadPage)


@builtin_handle
class CommunicationMessageHandle(BaseHandle):
    """Logical view of one committed canonical communication Message."""

    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type=COMMUNICATION_MESSAGE_HANDLE_TYPE,
        tier=HandleDisclosureTier.RESIDENT,
        description=(
            "One message you sent; awaiting it returns at once, since it ended "
            "when it was sent. await message.response() waits for the first "
            "reply to it."
        ),
        visible_prefix="message",
        resource_type="communication_message",
        identity_fields=("message_id",),
        state=HandleStateSpec(
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT, display_key="text"
                    ),
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT,
                        display_key="replies",
                        type_text="int",
                    ),
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT, display_key="delivery"
                    ),
                )
            )
        ),
        protocols=(ReplyAnchorProtocol(),),
        lifecycle_kind=HandleLifecycleKind.LOGICAL_VIEW,
        custom_methods=(
            handle_method_contract(
                "response",
                description=(
                    "Wait for the first reply to this message and return it. "
                    "Cancelling the wait leaves the message and its thread as "
                    "they are."
                ),
                signature="async def response() -> dict[str, object]",
                executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                effect=ToolEffect.OBSERVE,
                result_authority=MessageAuthority.EXTERNAL,
            ),
        ),
    )

    message_id: str = Field(frozen=True)
    text: str = ""
    replies: int = 0
    delivery: str = "committed"

    def __repr__(self) -> str:
        shown = f" {self.delivery}" if self.delivery.startswith("failed") else ""
        return f"<{type(self).__name__} handle{shown}>"

    def __await__(self) -> Generator[object, None, CommunicationMessageHandle]:
        return self._sent().__await__()

    async def _sent(self) -> CommunicationMessageHandle:
        return self

    class response(HandleTool):
        async def __call__(self) -> JsonObject:
            handle = self._handle
            if not isinstance(handle, CommunicationMessageHandle):
                raise TypeError("message.response called on another Handle type")
            return _JSON_OBJECT.validate_python(
                await get_sandbox_ctx().sys_call(
                    AWAIT_MESSAGE_REPLY, {"message_id": handle.message_id}
                )
            )


def communication_message_handle(result: object) -> CommunicationMessageHandle:
    """Validate a channel send result into its sole public Message identity."""

    if not isinstance(result, dict):
        raise RuntimeError(
            "communication_message_handle: expected channel operation object; "
            f"actual_type={type(result).__qualname__!r}"
        )
    message_id = result.get("message_id")
    if not isinstance(message_id, str) or not message_id:
        raise RuntimeError(
            "communication_message_handle: channel operation returned no canonical "
            f"message_id; actual={message_id!r}"
        )
    error = result.get("delivery_error")
    return (
        CommunicationMessageHandle(message_id=message_id, delivery=f"failed: {error}")
        if error
        else CommunicationMessageHandle(message_id=message_id)
    )


def _pack_channel_text(text: str | OpaqueSecretRef) -> JsonValue:
    if isinstance(text, OpaqueSecretRef):
        return project_boundary_model(text)
    return text


async def send_to_channel(
    channel_id: str,
    text: str | OpaqueSecretRef,
    *,
    reply_to: object | None = None,
    implicit_reply_to_message_id: str = "",
    files: list[str] | None = None,
    alert: bool = False,
    based_on: object | None = None,
) -> CommunicationMessageHandle:
    """Commit one communication Message and return its canonical identity Handle.

    ``based_on`` names the sources the text rests on; the Message is not sent
    when one of them changed since it was read.
    ``alert`` marks the Message as news its Dashboard reader is notified of.
    """

    explicit_reply_to = (
        reply_anchor_message_id(reply_to) if reply_to is not None else ""
    )
    resolved_reply_to = explicit_reply_to or implicit_reply_to_message_id
    payload: JsonObject = {
        "channel_id": channel_id,
        "text": _pack_channel_text(text),
        "reply_to_message_id": resolved_reply_to,
        "files": list(files or ()),
        "alert": alert,
    }
    with based_on_scope(source_references(based_on)):
        result = await get_sandbox_ctx().sys_call(ChannelOperation.SEND.value, payload)
    return communication_message_handle(result)


def channel_message_page(result: object) -> AgentChannelMessagePage:
    """Validate the page ``communication.channel.messages`` answers with.

    The one reader of that reply shape, for the Agent's history call and for a
    Host provider that reads the same operation.
    """

    return _CHANNEL_MESSAGE_PAGE_ADAPTER.validate_python(result)


async def read_channel_messages(
    channel_id: str,
    *,
    limit: int = 50,
    cursor: str | None = None,
) -> JsonObject:
    """Read recent persisted messages for a concrete channel Handle."""

    result = await get_sandbox_ctx().sys_call(
        ChannelOperation.MESSAGES.value,
        {"channel_id": channel_id, "limit": limit, "cursor": cursor or ""},
    )
    return channel_message_page(result).model_dump(
        mode="json",
        exclude={
            "messages": {
                "__all__": {
                    "channel": True,
                    "meta": {"sender_endpoint_id", "sender_identity", "origin"},
                }
            }
        },
    )


async def read_channel_reply_thread(
    channel_id: str,
    *,
    reply_to_message_id: str,
    limit: int = 50,
    cursor: str | None = None,
) -> JsonObject:
    """Read one rooted reply thread through the bound Channel operation."""

    if not reply_to_message_id:
        raise ValueError("read_channel_reply_thread: reply_to_message_id is required.")
    payload: JsonObject = {
        "channel_id": channel_id,
        "reply_to_message_id": reply_to_message_id,
        "limit": limit,
        "cursor": cursor or "",
    }
    result = await get_sandbox_ctx().sys_call(ChannelOperation.THREAD.value, payload)
    page = _CHANNEL_REPLY_THREAD_PAGE_ADAPTER.validate_python(result)
    return page.model_dump(
        mode="json",
        exclude={
            "root": {
                "channel": True,
                "meta": {"sender_endpoint_id", "sender_identity", "origin"},
            },
            "replies": {
                "__all__": {
                    "channel": True,
                    "meta": {"sender_endpoint_id", "sender_identity", "origin"},
                }
            },
        },
    )


__all__ = [
    "COMMUNICATION_MESSAGE_HANDLE_TYPE",
    "CommunicationMessageHandle",
    "channel_message_page",
    "communication_message_handle",
    "read_channel_messages",
    "read_channel_reply_thread",
    "send_to_channel",
]
