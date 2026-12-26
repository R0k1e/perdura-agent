"""Injectable Email syscall provider over canonical gateway session state."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Protocol, runtime_checkable

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.handle_work import handle_token
from perdura.abi.execution.run_owned_operations import require_run_owned_operations
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.execution.workdir import (
    PRIVATE_DOWNLOADS_ROOT_RELATIVE,
    FileAccess,
    attachment_basename,
)
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailAttachmentFile,
    EmailBinding,
    EmailBindingId,
    EmailConnection,
    EmailConnectionLifecyclePort,
    EmailConnectResult,
    EmailDeliveryRoute,
    EmailExecutionOwner,
    EmailMessageDetail,
    EmailOperationContext,
    EmailOperationPort,
    EmailOutboundIntent,
)
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    KernelPreparationBinding,
    PermissionTargetEvidence,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.im_profile import resolve_im_profile_owner
from perdura.abi.plugin.messaging_identity import resolve_email_account
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.runtime_settings import ScopedToolRuntimeConfigServicePort
from perdura.plugins.builtin.email.tool import EMAIL_TOOL_MODULE
from perdura.plugins.tool.download_files import (
    DownloadDestination,
    StepWriteAuthority,
)
from perdura.primitive.email_identity import canonical_email_mailbox
from perdura.primitive.identities import EmailConnectionId
from pydantic import BaseModel, ConfigDict


class EmailOperation(StrEnum):
    DISCONNECT = "email.disconnect"
    ATTACH = "email.attach"
    DETACH = "email.detach"
    LIST_FOLDERS = "email.list_folders"
    LIST_MESSAGES = "email.list_messages"
    GET_MESSAGE = "email.get_message"
    MARK_READ = "email.mark_read"
    MOVE = "email.move"
    SEND = "email.send"
    REPLY = "email.reply"
    DOWNLOAD_ATTACHMENT = "email.download_attachment"


class PreparedEmailCommand(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    operation: EmailOperation
    account: MessagingAccountPermissionObject
    connection: EmailConnection
    folder: str = "INBOX"
    imap_uid: str = ""
    target_folder: str = ""
    limit: int = 20
    unread_only: bool = False


class PreparedEmailDownload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    account: MessagingAccountPermissionObject
    connection: EmailConnection
    folder: str
    imap_uid: str
    index: int
    filename: str | None
    max_bytes: int | None


class EmailSendDraft(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    subject: str
    to: tuple[EmailAddress, ...]
    cc: tuple[EmailAddress, ...] = ()
    bcc: tuple[EmailAddress, ...] = ()
    reply_to: tuple[EmailAddress, ...] = ()
    text: str = ""
    html: str = ""
    in_reply_to: str = ""
    references: tuple[str, ...] = ()
    files: tuple[str, ...] = ()


class PreparedEmailSend(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    account: MessagingAccountPermissionObject
    connection: EmailConnection
    intent: EmailOutboundIntent


class EmailExecutionProvider:
    """Prepare exact account/counterpart targets before any transport effect."""

    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            kernel_op(
                operation.value,
                cls._execute_command,
                prepare=KernelPreparationBinding(cls._prepare, owner_type=cls),
                module=EMAIL_TOOL_MODULE,
                ceiling=SyscallCeiling.LOCAL
                if operation
                in {
                    EmailOperation.SEND,
                    EmailOperation.ATTACH,
                    EmailOperation.DETACH,
                }
                else SyscallCeiling.EXTERNAL,
            )
            for operation in EmailOperation
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def shutdown(self) -> None:
        return None

    async def _prepare(
        self,
        arguments: JsonObject,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort:
        operation = EmailOperation(str(ctx.request.name))
        name = _required_name(arguments, operation=operation.value)
        connection = await require_email_connection(
            email_access(ctx).email_connections,
            name=name,
            operation=operation.value,
            ctx=ctx,
            connection_id=_required_connection_id(arguments),
        )
        context = await email_operation_context(ctx, name=name)
        account = resolve_email_account(
            instance_id=ctx.instance_id,
            context=context,
            name=connection.name,
            email_address=connection.email_address,
        )
        if operation in {EmailOperation.SEND, EmailOperation.REPLY}:
            return await self._prepare_send(
                operation, arguments, ctx, connection, context, account
            )
        if operation is EmailOperation.DOWNLOAD_ATTACHMENT:
            return await self._prepare_download(arguments, ctx, connection, account)
        read = operation in {
            EmailOperation.LIST_FOLDERS,
            EmailOperation.LIST_MESSAGES,
            EmailOperation.GET_MESSAGE,
        }
        requirement = PermissionRequirement(
            object=account,
            level=PermissionLevel.READ if read else PermissionLevel.READ_WRITE,
        )
        # Releasing an actually held connection is an ownership default, with
        # explicit none still evaluated by the same resolver at dispatch.
        ownership = (
            (requirement,)
            if operation is EmailOperation.DISCONNECT
            and email_access(ctx).email_operations.holds_connection(connection, context)
            else ()
        )
        prepared = PreparedEmailCommand(
            operation=operation,
            account=account,
            connection=connection,
            folder=str(arguments.get("folder") or "INBOX"),
            imap_uid=str(arguments.get("imap_uid") or ""),
            target_folder=str(arguments.get("target_folder") or ""),
            limit=int(str(arguments.get("limit", 20))),
            unread_only=bool(arguments.get("unread_only", False)),
        )
        if (
            operation
            in {
                EmailOperation.GET_MESSAGE,
                EmailOperation.MARK_READ,
                EmailOperation.MOVE,
            }
            and not prepared.imap_uid
        ):
            raise ValueError(f"{operation.value} requires a canonical IMAP UID")
        if operation is EmailOperation.MOVE and not prepared.target_folder:
            raise ValueError("email.move requires a target folder")
        return PreparedEffect(
            provider_input=prepared,
            _execute=self._execute_command,
            requirements=(requirement,),
            ownership=ownership,
        )

    async def _prepare_send(
        self,
        operation: EmailOperation,
        arguments: JsonObject,
        ctx: StepKernelCtx,
        connection: EmailConnection,
        context: EmailOperationContext,
        account: MessagingAccountPermissionObject,
    ) -> PreparedEffectPort:
        files = _attachment_paths(arguments.get("files"), operation=operation.value)
        if operation is EmailOperation.REPLY:
            await ctx.require_permissions(
                (PermissionRequirement(object=account, level=PermissionLevel.READ),),
                reason="Read the original email before deriving its reply recipient",
            )
            original_value = await email_access(ctx).email_operations.invoke(
                "email.get_message",
                {
                    "name": connection.name,
                    "folder": str(arguments.get("folder") or "INBOX"),
                    "imap_uid": _required_text(
                        arguments, "imap_uid", operation=operation.value
                    ),
                },
                context,
                connection=connection,
            )
            original = EmailMessageDetail.model_validate(original_value)
            parent = original.rfc_message_id.strip()
            if not parent:
                raise ValueError(
                    "email.reply requires the canonical RFC parent Message-ID"
                )
            if original.sender is None:
                raise ValueError(
                    "email.reply: the sender of this message cannot be read: "
                    + "; ".join(original.unreadable)
                )
            draft = EmailSendDraft(
                subject=original.subject
                if original.subject.lower().startswith("re:")
                else f"Re: {original.subject}",
                to=(_canonical_address(original.sender),),
                text=str(arguments.get("text") or ""),
                html=str(arguments.get("html") or ""),
                in_reply_to=parent,
                references=tuple(dict.fromkeys((*original.references, parent))),
                files=files,
            )
        else:
            draft = EmailSendDraft(
                subject=_required_text(arguments, "subject", operation=operation.value),
                to=_addresses(arguments.get("to"), field="to", required=True),
                cc=_addresses(arguments.get("cc"), field="cc", required=False),
                bcc=_addresses(arguments.get("bcc"), field="bcc", required=False),
                reply_to=_addresses(
                    arguments.get("reply_to"), field="reply_to", required=False
                ),
                text=str(arguments.get("text") or ""),
                html=str(arguments.get("html") or ""),
                files=files,
            )
        requirements = tuple(
            dict.fromkeys(
                PermissionRequirement(
                    object=MessagingCounterpartPermissionObject(
                        instance_id=ctx.instance_id,
                        account=account,
                        counterpart_kind=MessagingCounterpartKind.EMAIL,
                        counterpart_id=address.address,
                    ),
                    level=PermissionLevel.READ_WRITE,
                )
                for address in (*draft.to, *draft.cc, *draft.bcc)
            )
        )
        recipient_reason = "\n".join(
            (
                "Send email to the exact recipients",
                *(
                    f"{role}: {', '.join(address.address for address in addresses)}"
                    for role, addresses in (
                        ("To", draft.to),
                        ("Cc", draft.cc),
                        ("Bcc", draft.bcc),
                    )
                    if addresses
                ),
            )
        )
        # Nothing is registered or uploaded until every outbound target passes.
        await ctx.require_permissions(requirements, reason=recipient_reason)
        attachments = (
            await require_run_owned_operations(ctx).stage_attachments(draft.files)
            if draft.files
            else ()
        )
        intent = EmailOutboundIntent(
            account=account,
            credential_selection=connection.credential_selection,
            route=EmailDeliveryRoute(
                owner=connection.owner,
                name=connection.name,
                certificate_selection=connection.certificate_selection,
                execution=EmailExecutionOwner(
                    context_id=ctx.context_id, run_id=ctx.run_id
                ),
            ),
            sender=_canonical_address(EmailAddress(address=connection.email_address)),
            subject=draft.subject,
            to=draft.to,
            cc=draft.cc,
            bcc=draft.bcc,
            reply_to=draft.reply_to,
            text=draft.text,
            html=draft.html,
            in_reply_to=draft.in_reply_to,
            references=draft.references,
            attachments=attachments,
        )
        return PreparedEffect(
            provider_input=PreparedEmailSend(
                account=account, connection=connection, intent=intent
            ),
            _execute=self._execute_send,
            requirements=requirements,
            target_evidence=tuple(
                PermissionTargetEvidence(
                    object=requirement.object, reason=recipient_reason
                )
                for requirement in requirements
            ),
        )

    async def _prepare_download(
        self,
        arguments: JsonObject,
        ctx: StepKernelCtx,
        connection: EmailConnection,
        account: MessagingAccountPermissionObject,
    ) -> PreparedEffectPort:
        operation = EmailOperation.DOWNLOAD_ATTACHMENT.value
        prepared = PreparedEmailDownload(
            account=account,
            connection=connection,
            folder=str(arguments.get("folder") or "INBOX"),
            imap_uid=_required_text(arguments, "imap_uid", operation=operation),
            index=_attachment_index(arguments.get("index")),
            filename=_optional_filename(arguments.get("filename")),
            max_bytes=_optional_max_bytes(arguments.get("max_bytes")),
        )
        destination = await DownloadDestination.prepare(
            str(ctx.private_root / PRIVATE_DOWNLOADS_ROOT_RELATIVE), ctx
        )
        aliases = destination.refusal_aliases()

        async def execute(
            command: PreparedEmailDownload, current: StepKernelCtx
        ) -> JsonValue:
            return await self._execute_download(command, destination, current)

        # The account read and the destination directory are resolved together
        # before the provider runs, so a refusal of either fetches nothing.
        return PreparedEffect(
            provider_input=prepared,
            _execute=execute,
            requirements=(
                PermissionRequirement(object=account, level=PermissionLevel.READ),
                destination.requirement,
            ),
            # The Context's own private directory is an owned default; an
            # explicit none on it still refuses through the same resolver.
            ownership=ctx.filesystem_ownership,
            refusal_aliases=aliases,
            _close=destination.close,
        )

    async def _execute_download(
        self,
        prepared: PreparedEmailDownload,
        destination: DownloadDestination,
        ctx: StepKernelCtx,
    ) -> JsonValue:
        connection = prepared.connection
        context = await email_operation_context(ctx, name=connection.name)
        if (
            resolve_email_account(
                instance_id=ctx.instance_id,
                context=context,
                name=connection.name,
                email_address=connection.email_address,
            )
            != prepared.account
        ):
            raise PermissionError("Email account changed after preparation")
        part = await email_access(ctx).email_operations.fetch_attachment(
            context,
            connection=connection,
            folder=prepared.folder,
            imap_uid=prepared.imap_uid,
            index=prepared.index,
            max_bytes=prepared.max_bytes,
        )
        authority = StepWriteAuthority(ctx)
        directory = await destination.acquire(ctx)
        try:
            stage = await directory.stage(
                attachment_basename(prepared.filename or part.name),
                handle_token(ctx.operation_id),
                authority,
            )
            try:
                async with authority.admit_filesystem_route(
                    stage.target, required_access=FileAccess.READ_WRITE
                ):
                    stage.stream.write(part.content)
                saved = await stage.commit(authority)
            finally:
                stage.close()
        finally:
            directory.close()
        return EmailAttachmentFile(
            path=str(saved),
            name=part.name,
            content_type=part.content_type,
            size_bytes=len(part.content),
            index=part.index,
        ).model_dump(mode="json")

    async def _execute_send(
        self, prepared: PreparedEmailSend, ctx: StepKernelCtx
    ) -> JsonObject:
        context = await email_operation_context(ctx, name=prepared.connection.name)
        if (
            resolve_email_account(
                instance_id=ctx.instance_id,
                context=context,
                name=prepared.connection.name,
                email_address=prepared.connection.email_address,
            )
            != prepared.account
        ):
            raise PermissionError("Email account changed after preparation")
        if not email_access(ctx).email_operations.holds_connection(
            prepared.connection, context
        ):
            raise PermissionError(
                "Email connection no longer holds its prepared account"
            )
        return await _queue_email(ctx, prepared.intent)

    async def _execute_command(
        self, prepared: PreparedEmailCommand, ctx: StepKernelCtx
    ) -> JsonValue:
        access = email_access(ctx)
        connection = prepared.connection
        context = await email_operation_context(ctx, name=connection.name)
        if (
            resolve_email_account(
                instance_id=ctx.instance_id,
                context=context,
                name=connection.name,
                email_address=connection.email_address,
            )
            != prepared.account
        ):
            raise PermissionError("Email account changed after preparation")
        operation = prepared.operation
        if operation is EmailOperation.DISCONNECT:
            result = await access.email_operations.disconnect(connection, context)
            await access.email_connections.remove(
                connection.connection_id, operation_id=ctx.operation_id
            )
            return result
        if operation is EmailOperation.ATTACH:
            binding = _binding(connection, ctx)
            await access.email_connections.set_binding(
                binding, operation_id=ctx.operation_id
            )
            await access.email_operations.binding_changed(connection)
            return {"status": "attached", "binding_id": str(binding.binding_id)}
        if operation is EmailOperation.DETACH:
            matches = tuple(
                item
                for item in access.email_connections.bindings(
                    connection_id=connection.connection_id
                )
                if item.owner_context_id == ctx.context_id
            )
            for binding in matches:
                await access.email_connections.remove_binding(
                    binding.binding_id, operation_id=ctx.operation_id
                )
            return {"status": "detached", "removed": len(matches)}
        return await access.email_operations.invoke(
            operation.value,
            {
                "name": connection.name,
                "folder": prepared.folder,
                "imap_uid": prepared.imap_uid,
                "target_folder": prepared.target_folder,
                "limit": prepared.limit,
                "unread_only": prepared.unread_only,
            },
            context,
            connection=connection,
        )


def _canonical_address(address: EmailAddress) -> EmailAddress:
    return EmailAddress(
        address=canonical_email_mailbox(address.address), name=address.name
    )


def _attachment_paths(raw: object, *, operation: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(
        isinstance(item, str) and item.strip() for item in raw
    ):
        raise ValueError(
            f"{operation}: files must be non-empty absolute capability paths"
        )
    return tuple(dict.fromkeys(item for item in raw if isinstance(item, str)))


async def email_operation_context(
    ctx: StepKernelCtx, *, name: str
) -> EmailOperationContext:
    config = await ctx.resolve_runtime_config("email")
    if not isinstance(config, ScopedToolRuntimeConfigServicePort):
        raise TypeError("Email operations require exact configuration provenance")
    return EmailOperationContext(
        config=config,
        execution=EmailExecutionOwner(context_id=ctx.context_id, run_id=ctx.run_id),
        owner=resolve_im_profile_owner(
            config.read_plugin_config_value_sources(), name=name
        ),
        allow_reconnect=False,
    )


@runtime_checkable
class EmailExecutionContext(Protocol):
    @property
    def email_connections(self) -> EmailConnectionLifecyclePort: ...

    @property
    def email_operations(self) -> EmailOperationPort: ...


def email_access(ctx: StepKernelCtx) -> EmailExecutionContext:
    if isinstance(ctx, EmailExecutionContext):
        return ctx
    raise RuntimeError(
        "EmailExecutionProvider requires email_connections and "
        "email_operations Step capabilities"
    )


def _required_connection_id(arguments: Mapping[str, object]) -> EmailConnectionId:
    value = arguments.get("connection_id")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Email Handle requires its canonical connection identity")
    return EmailConnectionId(value)


def _required_name(arguments: Mapping[str, object], *, operation: str) -> str:
    name = str(arguments.get("name") or "").strip()
    if name:
        return name
    raise ValueError(f"{operation}: name must be a non-empty string")


async def require_email_connection(
    connections: EmailConnectionLifecyclePort,
    *,
    name: str,
    connection_id: EmailConnectionId,
    operation: str,
    ctx: StepKernelCtx,
) -> EmailConnection:
    context = await email_operation_context(ctx, name=name)
    matches = tuple(
        item
        for item in connections.connections(name=name, owner=context.owner)
        if item.execution.context_id == context.execution.context_id
        and item.connection_id == connection_id
    )
    if len(matches) == 1:
        return matches[0]
    raise ValueError(
        f"{operation} requires exactly one canonical connection; "
        f"name={name!r} matches={len(matches)}"
    )


def _binding(connection: EmailConnection, ctx: StepKernelCtx) -> EmailBinding:
    folder = "INBOX"
    identity = EmailBindingId(
        f"email:{ctx.context_id}:{connection.connection_id}:{folder}"
    )
    return EmailBinding(
        binding_id=identity,
        connection_id=connection.connection_id,
        channel=str(identity),
        folder=folder,
        owner_context_id=ctx.context_id,
    )


async def _queue_email(
    ctx: StepKernelCtx,
    intent: EmailOutboundIntent,
) -> JsonObject:
    receipt = await ctx.submit_outbound_email(intent)
    return receipt.model_dump(mode="json")


def _attachment_index(raw: object) -> int:
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < 0:
        raise ValueError(
            "email.download_attachment: index must be the zero-based integer "
            f"index from get()['attachments']; actual={raw!r}"
        )
    return raw


def _optional_filename(raw: object) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(
            f"email.download_attachment: filename must be a non-empty string; actual={raw!r}"
        )
    return raw


def _optional_max_bytes(raw: object) -> int | None:
    if raw is None:
        return None
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < 1:
        raise ValueError(
            f"email.download_attachment: max_bytes must be a positive integer; actual={raw!r}"
        )
    return raw


def _required_text(
    arguments: Mapping[str, object], field: str, *, operation: str
) -> str:
    value = arguments.get(field)
    normalized = value.strip() if isinstance(value, str) else ""
    if normalized:
        return normalized
    raise ValueError(f"{operation}: {field} must be a non-empty string")


def _addresses(raw: object, *, field: str, required: bool) -> tuple[EmailAddress, ...]:
    if raw is None and not required:
        return ()
    values = (raw,) if isinstance(raw, str | dict) else raw
    if not isinstance(values, list | tuple):
        raise TypeError(f"email.send: {field} must be an address or address list")
    addresses = tuple(
        EmailAddress(address=item)
        if isinstance(item, str)
        else EmailAddress.model_validate(item)
        for item in values
    )
    if required and not addresses:
        raise ValueError(f"email.send: {field} must contain at least one address")
    return tuple(_canonical_address(address) for address in addresses)


__all__ = [
    "EmailConnectResult",
    "EmailExecutionContext",
    "EmailExecutionProvider",
    "EmailOperationContext",
    "EmailOperationPort",
    "email_access",
    "email_operation_context",
]
