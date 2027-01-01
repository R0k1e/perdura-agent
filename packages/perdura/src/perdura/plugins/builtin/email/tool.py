"""Sandbox-side email tools."""

from __future__ import annotations

from typing import ClassVar

from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.json import JsonObject, is_string_object_dict
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.email import (
    EmailAttachmentFile,
    EmailMessageDetail,
    EmailMessageSummary,
    EmailOutboundQueuedReceipt,
)
from perdura.abi.plugin.gateway_setup_calls import gateway_module
from perdura.abi.tool.control_status import ControlState, control_status
from perdura.abi.tool.definition import ToolCallOutcome, ToolReturnKind
from perdura.abi.tool.gist import digest_outcome, first_items
from perdura.abi.tool.handle import BaseHandle, HandleTool, project_local_handle_state
from perdura.abi.tool.projection_shape import handle_state_shape_name
from perdura.abi.tool.registration import builtin_handle
from perdura.abi.tool.released_call import ReleasedCall
from perdura.abi.tool.specification import (
    HandleBoolProjection,
    HandleDisclosureTier,
    HandleMethodExecutorKind,
    HandleProjectionSpec,
    HandleScalarProjection,
    HandleSpec,
    HandleStateSpec,
    ToolEffect,
    ToolGist,
    handle_method_contract,
    handle_python_contract,
)
from perdura.plugins.builtin.email.after_state import (
    EMAIL_MESSAGE_ALWAYS_PRESENT,
    EMAIL_MESSAGE_STATE_FIELD_DESCRIPTIONS,
    email_account_binding,
    email_message_moved,
)
from perdura.primitive.identities import ContextId, EmailConnectionId
from pydantic import Field, TypeAdapter

EMAIL_PLATFORM = "email"
EMAIL_TOOL_MODULE = gateway_module(EMAIL_PLATFORM)

_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)
_EMAIL_ADDRESS_OBJECT_TYPE = "{address: str, name: NotRequired[str]}"
_EMAIL_ADDRESS_INPUT_TYPE = f"str | {_EMAIL_ADDRESS_OBJECT_TYPE}"
# Sending returns at the queue; the server answers later. Both send and reply
# state that the answer arrives whatever it is, so silence is never success.
_SEND_OUTCOME = (
    "How the server answers arrives later as a new input naming the "
    "receipt's message_id, whatever it is: communication.delivery_succeeded "
    "when it accepted the message, listing in refused_recipients each "
    "recipient it refused with its reply, or communication.delivery_abandoned "
    "when the send failed."
)
# Every return this module used to spell as an inline dict literal or a
# Handle-constructor field list (CAP-007/CAP-008) now names a builtin type, a
# Handle type, or one of the Shapes declared in email/docs.py's
# get_module_shape_docs(): EmailMessageDetail, EmailOutboundQueuedReceipt.
# `_EMAIL_ADDRESS_OBJECT_TYPE`/`_EMAIL_ADDRESS_INPUT_TYPE` remain inline
# because they describe parameter structure, which keeps its authored PEP 484
# form unchanged by this migration.


def _json_object(value: object, *, context: str) -> JsonObject:
    try:
        return _JSON_OBJECT_ADAPTER.validate_python(value)
    except Exception as exc:
        raise RuntimeError(
            f"{context}: expected JSON object data, got {type(value).__name__}"
        ) from exc


async def _invoke_email_handle_kernel_method(
    tool: HandleTool,
    *,
    kernel_op: str,
    parsed_args: dict[str, object],
    context: str,
) -> object:
    method_cls = type(tool)
    payload_builder = getattr(method_cls, "build_handle_method_data", None)
    if not callable(payload_builder):
        raise RuntimeError(f"{context}: missing build_handle_method_data()")
    data = payload_builder(tool._handle, parsed_args)
    payload_map = _json_object(data, context=f"{context}.data")
    result = await get_sandbox_ctx().sys_call(kernel_op, payload_map)
    result_validator = getattr(method_cls, "validate_handle_method_result", None)
    validated_result = (
        result_validator(result) if callable(result_validator) else result
    )
    result_finalizer = getattr(method_cls, "finalize_handle_method_result", None)
    if callable(result_finalizer):
        return result_finalizer(tool._handle, validated_result)
    return validated_result


@builtin_handle
class EmailMessageHandle(BaseHandle):
    """Handle for one message discovered through an EmailHandle.

    imap_uid is diagnostic state and provider identity; follow-up actions are
    exposed as methods on this handle so agents do not copy the uid manually.
    """

    account_name: str = Field(frozen=True)
    email_address: str = ""
    owner_context_id: ContextId = Field(frozen=True)
    connection_id: EmailConnectionId = Field(frozen=True, min_length=1)
    folder: str = ""
    imap_uid: str = Field(frozen=True)
    rfc_message_id: str = ""
    subject: str = ""
    sender: object = None
    received_at: str = ""
    unread: bool | None = False
    has_attachments: bool | None = False
    unreadable: tuple[str, ...] = ()
    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="EmailMessageHandle",
        released_as={"read": (ReleasedCall(name="comms.email.message.get"),)},
        tier=HandleDisclosureTier.CHAIN,
        description="Read and act on one persisted email message.",
        visible_prefix=f"{EMAIL_TOOL_MODULE}.message",
        resource_type="email",
        identity_fields=(
            "account_name",
            "imap_uid",
            "owner_context_id",
            "connection_id",
        ),
        custom_methods=(
            handle_method_contract(
                "read",
                description=(
                    "Read this email's headers and text/HTML body without changing "
                    "its flags; attachments are listed, not transferred."
                ),
                signature="async def read() -> EmailMessageDetailDict",
                executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                kernel_ops=frozenset({"email.get_message"}),
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                effect=ToolEffect.OBSERVE,
                result_authority=MessageAuthority.EXTERNAL,
            ),
            handle_method_contract(
                "mark_read",
                description=("Mark this email message as read."),
                signature=(
                    "async def mark_read() -> "
                    f"{handle_state_shape_name('EmailMessageHandle')}"
                ),
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({"email.mark_read"}),
                effect=ToolEffect.MUTATE,
                result_authority=MessageAuthority.RUNTIME,
            ),
            handle_method_contract(
                "move",
                description=("Move this email message to another folder."),
                signature="async def move(to_folder: str) -> EmailMessageMovedDict",
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({"email.move"}),
                effect=ToolEffect.MUTATE,
                result_authority=MessageAuthority.RUNTIME,
            ),
            handle_method_contract(
                "reply",
                description="Reply to this email message. " + _SEND_OUTCOME,
                signature=(
                    "async def reply(*, body: str = '', html: str = '', "
                    "files: list[str] | None = None) -> EmailOutboundQueuedReceiptDict"
                ),
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({"email.reply"}),
                effect=ToolEffect.MUTATE,
                result_authority=MessageAuthority.RUNTIME,
            ),
            handle_method_contract(
                "download_attachment",
                description=(
                    "Save one attachment, chosen by its get() index, as a file "
                    "under me.agentdir/downloads/."
                ),
                signature=(
                    "async def download_attachment(index: int, *, "
                    "filename: str | None = None, max_bytes: int | None = None) "
                    "-> EmailAttachmentFileDict"
                ),
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({"email.download_attachment"}),
                effect=ToolEffect.MUTATE,
                result_authority=MessageAuthority.RUNTIME,
            ),
        ),
        state=HandleStateSpec(
            field_descriptions=EMAIL_MESSAGE_STATE_FIELD_DESCRIPTIONS,
            always_present=EMAIL_MESSAGE_ALWAYS_PRESENT,
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(display_key="account_name", clip=120),
                    HandleScalarProjection(display_key="folder", clip=120),
                    HandleScalarProjection(display_key="subject", clip=120),
                    HandleScalarProjection(display_key="received_at", clip=120),
                    HandleBoolProjection(display_key="unread"),
                )
            ),
        ),
    )

    def _message_args(self) -> dict[str, object]:
        return {
            "name": self.account_name,
            "connection_id": str(self.connection_id),
            "folder": self.folder,
            "imap_uid": self.imap_uid,
        }

    class read(HandleTool):
        async def __call__(self) -> dict[str, object]:
            handle = _require_email_message_handle(self._handle)
            raw_result = await get_sandbox_ctx().sys_call(
                "email.get_message",
                _json_object(
                    handle._message_args(),
                    context="EmailMessageHandle.read.__call__",
                ),
            )
            detail = EmailMessageDetail.model_validate(raw_result)
            handle.unread = detail.unread
            return detail.model_dump(mode="json")

    class reply(HandleTool):
        async def __call__(
            self,
            *,
            body: str = "",
            html: str = "",
            files: list[str] | None = None,
        ) -> dict[str, object]:
            result = await _invoke_email_handle_kernel_method(
                self,
                kernel_op="email.reply",
                parsed_args={
                    "body": body,
                    "html": html,
                    "files": files,
                },
                context="EmailMessageHandle.reply.__call__",
            )
            return EmailOutboundQueuedReceipt.model_validate(result).model_dump(
                mode="json"
            )

        @classmethod
        def build_handle_method_data(
            cls,
            handle: BaseHandle,
            parsed_args: JsonObject,
        ) -> JsonObject:
            email_handle = _require_email_message_handle(handle)
            return _json_object(
                {
                    **email_handle._message_args(),
                    "text": parsed_args.get("body", ""),
                    "html": parsed_args.get("html", ""),
                    "files": parsed_args.get("files"),
                },
                context="EmailMessageHandle.reply.build_handle_method_data",
            )

        @classmethod
        def validate_handle_method_result(cls, result: object) -> JsonObject:
            return EmailOutboundQueuedReceipt.model_validate(result).model_dump(
                mode="json"
            )

    class download_attachment(HandleTool):
        async def __call__(
            self,
            index: int,
            *,
            filename: str | None = None,
            max_bytes: int | None = None,
        ) -> dict[str, object]:
            result = await _invoke_email_handle_kernel_method(
                self,
                kernel_op="email.download_attachment",
                parsed_args={
                    "index": index,
                    "filename": filename,
                    "max_bytes": max_bytes,
                },
                context="EmailMessageHandle.download_attachment.__call__",
            )
            return EmailAttachmentFile.model_validate(result).model_dump(mode="json")

        @classmethod
        def build_handle_method_data(
            cls,
            handle: BaseHandle,
            parsed_args: JsonObject,
        ) -> JsonObject:
            email_handle = _require_email_message_handle(handle)
            return _json_object(
                {
                    **email_handle._message_args(),
                    "index": parsed_args.get("index"),
                    "filename": parsed_args.get("filename"),
                    "max_bytes": parsed_args.get("max_bytes"),
                },
                context="EmailMessageHandle.download_attachment.build_handle_method_data",
            )

        @classmethod
        def validate_handle_method_result(cls, result: object) -> JsonObject:
            return EmailAttachmentFile.model_validate(result).model_dump(mode="json")

    class mark_read(HandleTool):
        async def __call__(self) -> JsonObject:
            return _json_object(
                await _invoke_email_handle_kernel_method(
                    self,
                    kernel_op="email.mark_read",
                    parsed_args={},
                    context="EmailMessageHandle.mark_read.__call__",
                ),
                context="EmailMessageHandle.mark_read.__call__.result",
            )

        @classmethod
        def build_handle_method_data(
            cls,
            handle: BaseHandle,
            _parsed_args: JsonObject,
        ) -> JsonObject:
            email_handle = _require_email_message_handle(handle)
            return _json_object(
                email_handle._message_args(),
                context="EmailMessageHandle.mark_read.build_handle_method_data",
            )

        @classmethod
        def validate_handle_method_result(cls, result: object) -> dict[str, object]:
            if not isinstance(result, dict):
                raise RuntimeError(
                    "EmailMessageHandle.mark_read: expected dict result from email.mark_read"
                )
            return {str(key): value for key, value in result.items()}

        @classmethod
        def finalize_handle_method_result(
            cls, handle: BaseHandle, result: object
        ) -> JsonObject:
            del result
            email_handle = _require_email_message_handle(handle)
            email_handle.unread = False
            return project_local_handle_state(email_handle).details

    class move(HandleTool):
        async def __call__(self, to_folder: str) -> JsonObject:
            return _json_object(
                await _invoke_email_handle_kernel_method(
                    self,
                    kernel_op="email.move",
                    parsed_args={"to_folder": to_folder},
                    context="EmailMessageHandle.move.__call__",
                ),
                context="EmailMessageHandle.move.__call__.result",
            )

        @classmethod
        def build_handle_method_data(
            cls,
            handle: BaseHandle,
            parsed_args: JsonObject,
        ) -> JsonObject:
            email_handle = _require_email_message_handle(handle)
            return _json_object(
                {
                    **email_handle._message_args(),
                    "target_folder": parsed_args.get("to_folder", ""),
                },
                context="EmailMessageHandle.move.build_handle_method_data",
            )

        @classmethod
        def validate_handle_method_result(cls, result: object) -> dict[str, object]:
            if not isinstance(result, dict):
                raise RuntimeError(
                    "EmailMessageHandle.move: expected dict result from email.move"
                )
            return {str(key): value for key, value in result.items()}

        @classmethod
        def finalize_handle_method_result(
            cls, handle: BaseHandle, result: object
        ) -> JsonObject:
            email_handle = _require_email_message_handle(handle)
            result_map = _json_object(
                result,
                context="EmailMessageHandle.move.finalize_handle_method_result",
            )
            from_folder = email_handle.folder
            email_handle.folder = str(
                result_map.get("folder")
                or result_map.get("to_folder")
                or email_handle.folder
            )
            return email_message_moved(
                from_folder=from_folder, to_folder=email_handle.folder
            )


@builtin_handle
class EmailHandle(BaseHandle):
    name: str = Field(frozen=True)
    email_address: str = ""
    owner_context_id: ContextId = Field(frozen=True)
    connection_id: EmailConnectionId = Field(frozen=True, min_length=1)
    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="EmailHandle",
        tier=HandleDisclosureTier.RESIDENT,
        description="Send and inspect mail through one connected email account.",
        visible_prefix=EMAIL_TOOL_MODULE,
        resource_type="email",
        identity_fields=("name", "owner_context_id", "connection_id"),
        custom_methods=(
            handle_method_contract(
                "disconnect",
                description=(
                    "Stop this account's runtime connection, keeping the saved "
                    "account so a later comms.email.connect(name) reuses it."
                ),
                signature="async def disconnect() -> ControlStatusDict",
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({"email.disconnect"}),
                effect=ToolEffect.MUTATE,
                result_authority=MessageAuthority.RUNTIME,
            ),
            handle_method_contract(
                "attach",
                description="Attach this account to the current Agent so a new inbound email wakes it; "
                "connecting alone does not attach, and this is off by default. "
                "Call detach() to stop. (Same "
                "per-task delivery binding as im_session.attach().)",
                signature="async def attach() -> EmailAccountBindingDict",
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({"email.attach"}),
                effect=ToolEffect.MUTATE,
                result_authority=MessageAuthority.RUNTIME,
            ),
            handle_method_contract(
                "detach",
                description=(
                    "Detach this account from the current Agent so new mail no longer "
                    "wakes it."
                ),
                signature="async def detach() -> EmailAccountBindingDict",
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({"email.detach"}),
                effect=ToolEffect.MUTATE,
                result_authority=MessageAuthority.RUNTIME,
            ),
            handle_method_contract(
                "list",
                description="List recent EmailMessageHandles with folder, imap_uid, subject and unread state. A message that cannot be read in full is listed too, and its unreadable says what is unknown. Read each message with get() for its headers, bodies and attachment metadata; listing does not mark it read. The digest's messages_not_listed counts matches that limit left out.",
                signature=(
                    "async def list(folder: str = 'INBOX', limit: int = 20, "
                    "unread_only: bool = False) -> list[EmailMessageHandle]"
                ),
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.HANDLE_COLLECTION,
                gist=ToolGist.DIGEST,
                return_handle_type="EmailMessageHandle",
                kernel_ops=frozenset({"email.list_messages"}),
                effect=ToolEffect.OBSERVE,
                result_authority=MessageAuthority.EXTERNAL,
            ),
            handle_method_contract(
                "list_folders",
                description=(
                    "List folders available in this external email account. Returns "
                    "list[str] folder names."
                ),
                signature="async def list_folders() -> list[str]",
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({"email.list_folders"}),
                effect=ToolEffect.OBSERVE,
                result_authority=MessageAuthority.EXTERNAL,
            ),
            handle_python_contract(
                "open",
                description="Open one message-handle row from a known folder and IMAP uid locator; "
                "this does not read the message body -- await message.read() on the returned message Handle "
                "to read it (flags unchanged); await message.mark_read() marks it read.",
                signature=(
                    "async def open(folder: str, imap_uid: str, *, subject: str = '', "
                    "rfc_message_id: str = '') -> EmailMessageHandle"
                ),
                return_kind=ToolReturnKind.HANDLE,
                gist=ToolGist.VALUE,
                return_handle_type="EmailMessageHandle",
                effect=ToolEffect.OBSERVE,
                result_authority=MessageAuthority.EXTERNAL,
            ),
            handle_method_contract(
                "send",
                description="Queue one durable outbound envelope from this email account: "
                "success confirms that the message is queued for delivery. "
                + _SEND_OUTCOME,
                signature=(
                    "async def send("
                    f"subject: str, to: {_EMAIL_ADDRESS_INPUT_TYPE} | list[{_EMAIL_ADDRESS_INPUT_TYPE}], "
                    "*, body: str = '', html: str = '', "
                    f"cc: {_EMAIL_ADDRESS_INPUT_TYPE} | list[{_EMAIL_ADDRESS_INPUT_TYPE}] | None = None, "
                    f"bcc: {_EMAIL_ADDRESS_INPUT_TYPE} | list[{_EMAIL_ADDRESS_INPUT_TYPE}] | None = None, "
                    f"reply_to: {_EMAIL_ADDRESS_INPUT_TYPE} | list[{_EMAIL_ADDRESS_INPUT_TYPE}] | None = None, "
                    "files: list[str] | None = None) -> EmailOutboundQueuedReceiptDict"
                ),
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({"email.send"}),
                effect=ToolEffect.MUTATE,
                result_authority=MessageAuthority.RUNTIME,
            ),
        ),
        state=HandleStateSpec(
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(display_key="name"),
                    HandleScalarProjection(display_key="email_address"),
                )
            ),
        ),
    )

    def _account_args(self) -> dict[str, object]:
        return {"name": self.name, "connection_id": str(self.connection_id)}

    class list_folders(HandleTool):
        async def __call__(self) -> list[str]:
            return []

        @classmethod
        def build_handle_method_data(
            cls,
            handle: BaseHandle,
            _parsed_args: JsonObject,
        ) -> JsonObject:
            email_handle = _require_email_handle(handle)
            return _json_object(
                email_handle._account_args(),
                context="EmailHandle.list_folders.build_handle_method_data",
            )

        @classmethod
        def validate_handle_method_result(cls, result: object) -> list[str]:
            if not isinstance(result, list):
                raise RuntimeError(
                    "EmailHandle.list_folders: expected list result from email.list_folders"
                )
            return [item for item in result if isinstance(item, str)]

        @classmethod
        def finalize_handle_method_result(
            cls, handle: BaseHandle, result: object
        ) -> list[str]:
            del handle
            return (
                [item for item in result if isinstance(item, str)]
                if isinstance(result, list)
                else []
            )

    class list(HandleTool):
        async def __call__(
            self,
            folder: str = "INBOX",
            limit: int = 20,
            unread_only: bool = False,
        ) -> ToolCallOutcome[list[EmailMessageHandle]]:
            result = await _invoke_email_handle_kernel_method(
                self,
                kernel_op="email.list_messages",
                parsed_args={
                    "folder": folder,
                    "limit": limit,
                    "unread_only": unread_only,
                },
                context="EmailHandle.list.__call__",
            )
            if not isinstance(result, ToolCallOutcome):
                raise RuntimeError(
                    "EmailHandle.list: expected listed-messages outcome after kernel dispatch"
                )
            handles = result.return_value
            if not isinstance(handles, list):
                raise RuntimeError(
                    "EmailHandle.list: expected listed-messages outcome after kernel dispatch"
                )
            listed: list[EmailMessageHandle] = []
            for item in handles:
                if not isinstance(item, EmailMessageHandle):
                    raise RuntimeError(
                        "EmailHandle.list: expected listed-messages outcome after kernel dispatch"
                    )
                listed.append(item)
            return ToolCallOutcome(
                return_value=listed,
                gist=result.gist,
            )

        @classmethod
        def build_handle_method_data(
            cls,
            handle: BaseHandle,
            parsed_args: JsonObject,
        ) -> JsonObject:
            email_handle = _require_email_handle(handle)
            return _json_object(
                {
                    **email_handle._account_args(),
                    "folder": parsed_args.get("folder", "INBOX"),
                    "limit": parsed_args.get("limit", 20),
                    "unread_only": parsed_args.get("unread_only", False),
                },
                context="EmailHandle.list.build_handle_method_data",
            )

        @classmethod
        def validate_handle_method_result(cls, result: object) -> dict[str, object]:
            messages, not_listed = _listed_messages_window(
                result, location="EmailHandle.list"
            )
            payload: dict[str, object] = {
                "messages": [
                    {str(key): value for key, value in item.items()}
                    for item in messages
                    if isinstance(item, dict)
                ]
            }
            if not_listed:
                payload["messages_not_listed"] = not_listed
            return payload

        @classmethod
        def finalize_handle_method_result(
            cls, handle: BaseHandle, result: object
        ) -> ToolCallOutcome[list[EmailMessageHandle]]:
            email_handle = _require_email_handle(handle)
            rows, not_listed = _listed_messages_window(
                result, location="EmailHandle.list"
            )
            messages: list[EmailMessageHandle] = []
            for item in rows:
                message = EmailMessageSummary.model_validate(item)
                messages.append(
                    EmailMessageHandle(
                        account_name=email_handle.name,
                        email_address=email_handle.email_address,
                        owner_context_id=email_handle.owner_context_id,
                        connection_id=email_handle.connection_id,
                        folder=message.folder,
                        imap_uid=message.imap_uid,
                        rfc_message_id=message.rfc_message_id,
                        subject=message.subject,
                        sender=(
                            None
                            if message.sender is None
                            else message.sender.model_dump(mode="json")
                        ),
                        received_at=message.received_at,
                        unread=message.unread,
                        has_attachments=message.has_attachments,
                        unreadable=message.unreadable,
                    )
                )
            return digest_outcome(
                messages,
                lambda listed: _listed_messages_digest(
                    listed, messages_not_listed=not_listed
                ),
            )

    class open(HandleTool):
        async def __call__(
            self,
            folder: str,
            imap_uid: str,
            *,
            subject: str = "",
            rfc_message_id: str = "",
        ) -> EmailMessageHandle:
            handle = _require_email_handle(self._handle)
            normalized_uid = imap_uid.strip()
            if not normalized_uid:
                raise ValueError("EmailHandle.open: imap_uid is required")
            normalized_folder = folder.strip() or "INBOX"
            return EmailMessageHandle(
                account_name=handle.name,
                email_address=handle.email_address,
                owner_context_id=handle.owner_context_id,
                connection_id=handle.connection_id,
                folder=normalized_folder,
                imap_uid=normalized_uid,
                rfc_message_id=rfc_message_id,
                subject=subject,
                unread=True,
            )

    class send(HandleTool):
        async def __call__(
            self,
            subject: str,
            to: str | list[str | dict[str, object]],
            *,
            body: str = "",
            html: str = "",
            cc: str | list[str | dict[str, object]] | None = None,
            bcc: str | list[str | dict[str, object]] | None = None,
            reply_to: str | list[str | dict[str, object]] | None = None,
            files: list[str] | None = None,
        ) -> dict[str, object]:
            result = await _invoke_email_handle_kernel_method(
                self,
                kernel_op="email.send",
                parsed_args={
                    "subject": subject,
                    "to": to,
                    "body": body,
                    "html": html,
                    "cc": cc,
                    "bcc": bcc,
                    "reply_to": reply_to,
                    "files": files,
                },
                context="EmailHandle.send.__call__",
            )
            return EmailOutboundQueuedReceipt.model_validate(result).model_dump(
                mode="json"
            )

        @classmethod
        def build_handle_method_data(
            cls,
            handle: BaseHandle,
            parsed_args: JsonObject,
        ) -> JsonObject:
            email_handle = _require_email_handle(handle)
            return _json_object(
                {
                    **email_handle._account_args(),
                    "subject": parsed_args.get("subject", ""),
                    "to": parsed_args.get("to"),
                    "text": parsed_args.get("body", ""),
                    "html": parsed_args.get("html", ""),
                    "cc": parsed_args.get("cc"),
                    "bcc": parsed_args.get("bcc"),
                    "reply_to": parsed_args.get("reply_to"),
                    "files": parsed_args.get("files"),
                },
                context="EmailHandle.send.build_handle_method_data",
            )

        @classmethod
        def validate_handle_method_result(cls, result: object) -> JsonObject:
            return EmailOutboundQueuedReceipt.model_validate(result).model_dump(
                mode="json"
            )

    class disconnect(HandleTool):
        async def __call__(self) -> JsonObject:
            return _json_object(
                await _invoke_email_handle_kernel_method(
                    self,
                    kernel_op="email.disconnect",
                    parsed_args={},
                    context="EmailHandle.disconnect.__call__",
                ),
                context="EmailHandle.disconnect.__call__.result",
            )

        @classmethod
        def build_handle_method_data(
            cls,
            handle: BaseHandle,
            _parsed_args: JsonObject,
        ) -> JsonObject:
            email_handle = _require_email_handle(handle)
            return _json_object(
                email_handle._account_args(),
                context="EmailHandle.disconnect.build_handle_method_data",
            )

        @classmethod
        def validate_handle_method_result(cls, result: object) -> dict[str, object]:
            if not isinstance(result, dict):
                raise RuntimeError(
                    "EmailHandle.disconnect: expected dict result from email.disconnect"
                )
            return {str(key): value for key, value in result.items()}

        @classmethod
        def finalize_handle_method_result(
            cls, handle: BaseHandle, result: object
        ) -> JsonObject:
            _require_email_handle(handle)
            _json_object(
                result,
                context="EmailHandle.disconnect.finalize_handle_method_result",
            )
            return control_status(ControlState.DISCONNECTED)

    class attach(HandleTool):
        async def __call__(self) -> JsonObject:
            return _json_object(
                await _invoke_email_handle_kernel_method(
                    self,
                    kernel_op="email.attach",
                    parsed_args={},
                    context="EmailHandle.attach.__call__",
                ),
                context="EmailHandle.attach.__call__.result",
            )

        @classmethod
        def build_handle_method_data(
            cls,
            handle: BaseHandle,
            _parsed_args: JsonObject,
        ) -> JsonObject:
            email_handle = _require_email_handle(handle)
            return _json_object(
                email_handle._account_args(),
                context="EmailHandle.attach.build_handle_method_data",
            )

        @classmethod
        def validate_handle_method_result(cls, result: object) -> dict[str, object]:
            if not isinstance(result, dict):
                raise RuntimeError(
                    "EmailHandle.attach: expected dict result from email.attach"
                )
            return {str(key): value for key, value in result.items()}

        @classmethod
        def finalize_handle_method_result(
            cls, handle: BaseHandle, result: object
        ) -> JsonObject:
            del result
            return email_account_binding(
                account=_require_email_handle(handle).name, attached=True
            )

    class detach(HandleTool):
        async def __call__(self) -> JsonObject:
            return _json_object(
                await _invoke_email_handle_kernel_method(
                    self,
                    kernel_op="email.detach",
                    parsed_args={},
                    context="EmailHandle.detach.__call__",
                ),
                context="EmailHandle.detach.__call__.result",
            )

        @classmethod
        def build_handle_method_data(
            cls,
            handle: BaseHandle,
            _parsed_args: JsonObject,
        ) -> JsonObject:
            email_handle = _require_email_handle(handle)
            return _json_object(
                email_handle._account_args(),
                context="EmailHandle.detach.build_handle_method_data",
            )

        @classmethod
        def validate_handle_method_result(cls, result: object) -> dict[str, object]:
            if not isinstance(result, dict):
                raise RuntimeError(
                    "EmailHandle.detach: expected dict result from email.detach"
                )
            return {str(key): value for key, value in result.items()}

        @classmethod
        def finalize_handle_method_result(
            cls, handle: BaseHandle, result: object
        ) -> JsonObject:
            del result
            return email_account_binding(
                account=_require_email_handle(handle).name, attached=False
            )


def _listed_messages_digest(
    messages: list[EmailMessageHandle], *, messages_not_listed: int = 0
) -> object:
    """``{items, first}``: how many messages a folder listed and the first of them."""

    digest: dict[str, object] = {
        "items": len(messages),
        "first": [
            {
                "sender": message.sender,
                "subject": message.subject,
                "received_at": message.received_at,
                "unread": message.unread,
                **({"unreadable": message.unreadable} if message.unreadable else {}),
            }
            for message in first_items(messages)
        ],
    }
    if messages_not_listed:
        digest["messages_not_listed"] = messages_not_listed
    return digest


def _listed_messages_window(
    result: object, *, location: str
) -> tuple[list[object], int]:
    if not is_string_object_dict(result) or "messages" not in result:
        raise RuntimeError(
            f"{location}: expected a listed-messages window; "
            f"value_type={type(result).__name__!r}"
        )
    messages = result["messages"]
    if not isinstance(messages, list):
        raise RuntimeError(
            f"{location}: expected a list of messages; "
            f"messages_type={type(messages).__name__!r}"
        )
    raw = result.get("messages_not_listed", 0)
    if not isinstance(raw, int) or raw < 0:
        raise RuntimeError(
            f"{location}: messages_not_listed must be a non-negative int; "
            f"actual={raw!r}"
        )
    return list(messages), raw


def _require_email_handle(handle: BaseHandle) -> EmailHandle:
    if not isinstance(handle, EmailHandle):
        raise RuntimeError("email handle tool bound to non-EmailHandle")
    return handle


def _require_email_message_handle(handle: BaseHandle) -> EmailMessageHandle:
    if not isinstance(handle, EmailMessageHandle):
        raise RuntimeError("email message handle tool bound to non-EmailMessageHandle")
    return handle


__all__ = ["EMAIL_TOOL_MODULE", "EmailHandle", "EmailMessageHandle"]
