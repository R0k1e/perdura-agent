"""Behavior contracts for the agent-visible email mailbox and message handles.

The agent-side subject is ``EmailHandle`` / ``EmailMessageHandle`` driven through
the real sandbox handle-method machinery. The kernel-side subject is
``EmailExecutionProvider``, whose reply, attach and detach operations run for
real over a provider-boundary mailbox double.
"""

from __future__ import annotations

import inspect
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from helpers.actor_deadline import actor_test_deadline
from helpers.code_call_operations import CodeCallContext
from helpers.context_view import ContextView
from helpers.direct_tool_invoker import direct_tool_invoker
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from helpers.instance_rows import instance_rows
from helpers.instance_state import build_empty_instance_state
from helpers.interaction_support import AcceptingInteractionSupport
from helpers.lived_context import open_lived_context
from helpers.native_im_run import _NoWorkspaceMessages
from helpers.native_publication import ProjectedSubmissionFiles
from helpers.plugin_acquisition_context import (
    CurrentLineage,
    CurrentPermissionOperations,
)
from perdura.abi.context import ContextRevision
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.syscall import (
    OperationPhase,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailBinding,
    EmailConnection,
    EmailDeliveryRoute,
    EmailExecutionOwner,
    EmailMessageDetail,
    EmailMessageSummary,
    EmailOutboundIntent,
    EmailOutboundQueuedReceipt,
    EmailOutboundStatus,
    EmailSendConfirmation,
    email_connection_identity,
)
from perdura.abi.plugin.endpoint import email_endpoint_id
from perdura.abi.plugin.gateway import ResolvedMessageAttachment
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.handle_status import ReferenceState
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.email_connection_use_cases import EmailConnectionUseCases
from perdura.app.provider_request import (
    ProviderSendRequest,
    ResolvedEmailDeliveryEnvelope,
    SendAttempt,
)
from perdura.infra.persistence.context.layout import context_resources_root
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.context_resources import ContextResourceServices
from perdura.infra.runtime.execution.run_owned_operations import RunOwnedOperations
from perdura.infra.runtime.provider_delivery import (
    ProductionProviderDeliveryPortResolver,
)
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    EmailDeliveryTarget,
)
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.context.command_table import context_commands
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.rows import RESOURCE
from perdura.kernel.delivery.models import ProviderReceipt
from perdura.kernel.instance.gateways import InstanceGatewayState, SetEmailBinding
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID, InstanceRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.plugins.builtin.email.execution_provider import (
    EmailExecutionProvider,
    EmailOperationContext,
)
from perdura.plugins.builtin.email.tool import EmailHandle, EmailMessageHandle
from perdura.primitive.identities import (
    ContextId,
    DeliveryId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)

_EMAIL_EXECUTION_OWNER = EmailExecutionOwner(
    context_id=ContextId("long-context"), run_id=None
)

_ACCOUNT = "main"
_ADDRESS = "bot@example.com"
_CONTEXT_ID = ContextId("long-context")
_OWNER = IMProfileOwner.context(_CONTEXT_ID)
_CONNECTION_ID = email_connection_identity(
    _OWNER,
    _ACCOUNT,
    _EMAIL_EXECUTION_OWNER,
    acquisition_id=OperationId("email-acquire"),
)
_PARENT_MESSAGE_ID = "<nightly-101@example.com>"


def _summary() -> EmailMessageSummary:
    return EmailMessageSummary(
        imap_uid="101",
        rfc_message_id=_PARENT_MESSAGE_ID,
        folder="INBOX",
        subject="Nightly build",
        sender=EmailAddress(address="ops@example.com", name="Ops"),
        to=(EmailAddress(address=_ADDRESS, name="Bot"),),
        received_at="2026-05-10T00:00:00+00:00",
        unread=True,
        has_attachments=False,
    )


def _detail() -> EmailMessageDetail:
    return EmailMessageDetail(
        imap_uid="101",
        rfc_message_id=_PARENT_MESSAGE_ID,
        folder="INBOX",
        subject="Nightly build",
        sender=EmailAddress(address="ops@example.com", name="Ops"),
        to=(EmailAddress(address=_ADDRESS, name="Bot"),),
        text="Build succeeded on all shards.",
        references=("<root@example.com>",),
        unread=True,
    )


class _MailboxSandboxCtx:
    """Sandbox context answering the email kernel operations from a fixture."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.rows = [_summary()]

    async def sys_call(self, name: str, arguments: dict[str, object]) -> object:
        self.calls.append((name, dict(arguments)))
        if name == "email.list_messages":
            return {"messages": [row.model_dump(mode="json") for row in self.rows]}
        if name == "email.get_message":
            return _detail().model_dump(mode="json")
        if name == "email.mark_read":
            return {"status": "read"}
        if name == "email.move":
            return {"status": "moved", "folder": str(arguments["target_folder"])}
        if name == "email.disconnect":
            return {"name": _ACCOUNT, "status": "disconnected"}
        raise AssertionError(f"unexpected email kernel operation: {name!r}")


def _mailbox_handle() -> EmailHandle:
    return EmailHandle(
        connection_id=_connection().connection_id,
        name=_ACCOUNT,
        email_address=_ADDRESS,
        owner_context_id=_CONTEXT_ID,
    )


def _message_handle() -> EmailMessageHandle:
    summary = _summary()
    return EmailMessageHandle(
        connection_id=_connection().connection_id,
        account_name=_ACCOUNT,
        email_address=_ADDRESS,
        owner_context_id=_CONTEXT_ID,
        folder=summary.folder,
        imap_uid=summary.imap_uid,
        rfc_message_id=summary.rfc_message_id,
        subject=summary.subject,
        unread=True,
    )


async def _in_sandbox(ctx: _MailboxSandboxCtx, call: Callable[[], object]) -> object:
    set_sandbox_ctx(ctx)
    set_tool_invoker(direct_tool_invoker())
    try:
        result = call()
        if inspect.isawaitable(result):
            return await result
        return result
    finally:
        set_sandbox_ctx(None)
        set_tool_invoker(None)


async def test_message_list_exposes_summaries_without_message_bodies() -> None:
    ctx = _MailboxSandboxCtx()
    handle = _mailbox_handle()

    messages = await _in_sandbox(ctx, lambda: handle.list(folder="INBOX"))

    assert isinstance(messages, list)
    assert [item.subject for item in messages] == ["Nightly build"]
    assert messages[0].unread is True
    assert messages[0].has_attachments is False
    assert not hasattr(messages[0], "text")
    assert not hasattr(messages[0], "html")
    assert not hasattr(messages[0], "attachments")


async def test_a_listed_message_says_who_sent_it_and_what_cannot_be_read() -> None:
    ctx = _MailboxSandboxCtx()
    unread = ("its From header names what is no address: MAILER-DAEMON",)
    ctx.rows.append(
        _summary().model_copy(
            update={"imap_uid": "102", "sender": None, "unreadable": unread}
        )
    )

    good, bad = await _in_sandbox(ctx, _mailbox_handle().list)

    assert (good.sender, good.unreadable) == (
        {"address": "ops@example.com", "name": "Ops"},
        (),
    )
    assert (bad.imap_uid, bad.subject) == ("102", "Nightly build")
    assert (bad.sender, bad.unreadable) == (None, unread)


async def test_opening_a_message_returns_its_detail() -> None:
    ctx = _MailboxSandboxCtx()
    handle = _message_handle()

    detail = await _in_sandbox(ctx, handle.read)

    # da7e8adbf "fix(tools): return plain dict from every pure-data
    # agent-visible tool" made every pure-data Handle method dump its
    # pydantic model to a plain dict at the agent boundary -- including
    # EmailMessageHandle.read() -- so a signature's inline `-> {"field":
    # type}` notation cannot be ambiguous between `result["field"]` and
    # `result.field`. This test predates that decision and asserted the
    # superseded model-instance contract.
    assert isinstance(detail, dict)
    assert detail["text"] == "Build succeeded on all shards."
    assert detail["rfc_message_id"] == _PARENT_MESSAGE_ID
    assert ctx.calls[0][0] == "email.get_message"


async def test_opening_a_message_preserves_the_returned_unread_state() -> None:
    ctx = _MailboxSandboxCtx()
    handle = _message_handle()

    await _in_sandbox(ctx, handle.read)

    assert handle.unread is True


async def test_message_handle_exposes_its_updated_read_state() -> None:
    ctx = _MailboxSandboxCtx()
    handle = _message_handle()

    returned = await _in_sandbox(ctx, handle.mark_read)
    state = await _in_sandbox(ctx, handle.state)

    assert isinstance(state, dict)
    assert isinstance(returned, dict)
    assert returned == {key: state[key] for key in returned}
    assert returned["unread"] is False
    assert returned["account_name"] == _ACCOUNT
    assert returned["folder"] == "INBOX"
    assert returned["subject"] == "Nightly build"
    assert handle.unread is False
    operation, arguments = ctx.calls[0]
    assert operation == "email.mark_read"
    assert arguments["name"] == handle.account_name
    assert arguments["connection_id"] == str(handle.connection_id)
    assert arguments["imap_uid"] == handle.imap_uid
    assert arguments["folder"] == handle.folder


async def test_message_handle_exposes_its_updated_folder_state() -> None:
    ctx = _MailboxSandboxCtx()
    handle = _message_handle()

    returned = await _in_sandbox(ctx, lambda: handle.move("Archive"))

    assert returned == {"from_folder": "INBOX", "to_folder": "Archive"}
    assert handle.folder == "Archive"
    assert ctx.calls[0][1]["target_folder"] == "Archive"


async def test_disconnect_releases_the_mailbox() -> None:
    ctx = _MailboxSandboxCtx()
    handle = _mailbox_handle()

    returned = await _in_sandbox(ctx, handle.disconnect)

    assert returned == {"status": "disconnected"}
    # disconnect issues a syscall and leaves every method callable, so the
    # reference it names is still there.
    assert handle.reference is ReferenceState.PRESENT
    assert ctx.calls[0][0] == "email.disconnect"


# ── Kernel-side operations ────────────────────────────────────────────────────


class _ConnectionRuntime:
    def __init__(self, state: InstanceRows) -> None:
        self.state = state
        self.submitted: list[Command] = []

    def command_time(self) -> OccurredAt:
        return OccurredAt(10.0)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.submitted.append(command)
        position = LogPosition(len(self.submitted))
        return AppendReceipt(
            first_position=position,
            last_position=position,
            message_ids=(MessageId(f"message-{position}"),),
        )


class _MailboxOperations:
    def holds_connection(self, connection, context):
        return (
            connection == _connection()
            and context.owner == connection.owner
            and context.execution.context_id == connection.execution.context_id
        )

    async def binding_changed(self, connection: EmailConnection) -> None:
        del connection

    """Provider-boundary mailbox exposing exactly one readable message."""

    async def invoke(
        self,
        operation: str,
        arguments: dict[str, object],
        context: EmailOperationContext,
        *,
        connection: EmailConnection,
    ) -> object:
        del context
        assert connection == _connection()
        if operation != "email.get_message":
            raise AssertionError(f"unexpected mailbox operation: {operation!r}")
        if str(arguments.get("imap_uid")) != "101":
            raise KeyError(arguments.get("imap_uid"))
        return _detail().model_dump(mode="json")


class _EmailConfig:
    def read_plugin_config_payload(self, name: str) -> dict[str, object]:
        if name != "email":
            raise AssertionError(f"unexpected plugin config: {name!r}")
        return {
            "profiles": [
                {
                    "name": _ACCOUNT,
                    "enabled": True,
                    "fields": {
                        "email_address": _ADDRESS,
                        "smtp_host": "smtp.example.test",
                        "smtp_port": "587",
                        "smtp_security": "starttls",
                        "imap_host": "imap.example.test",
                        "imap_port": "993",
                        "imap_security": "tls",
                        "username": "email-user",
                        "password": "email-password",
                    },
                }
            ]
        }

    def read_secret_values(self) -> dict[str, str]:
        return {}

    def read_plugin_config_value_sources(self) -> tuple[PluginConfigValueSource, ...]:
        return (
            PluginConfigValueSource(
                field_name="profiles",
                entry_key=_ACCOUNT,
                owner_kind=OwnerScopeKind.CONTEXT,
                context_origin=ContextRevision(context_id=_CONTEXT_ID, revision=0),
            ),
        )


@dataclass
class _EmailStepCtx:
    request: SyscallRequest
    email_connections: EmailConnectionUseCases
    email_operations: _MailboxOperations = field(default_factory=_MailboxOperations)
    operation_id: OperationId = field(default_factory=lambda: OperationId("op-email"))
    context_id: ContextId = _CONTEXT_ID
    run_id: RunId | None = None
    outbound: list[EmailOutboundIntent] = field(default_factory=list)
    run_owned_operations: RunOwnedOperations | None = None
    workdir: Path | None = None

    instance_id = LOCAL_INSTANCE_ID
    code: CodeCallContext | None = None

    def __post_init__(self):
        account = _connection().credential_selection.account
        peer = MessagingCounterpartPermissionObject(
            instance_id=self.instance_id,
            account=account,
            counterpart_kind=MessagingCounterpartKind.EMAIL,
            counterpart_id="ops@example.com",
        )
        source = CurrentLineage(
            ContextRecord(
                context_id=self.context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                instructions="Email unit boundary",
            )
        )
        source.grant(
            *(
                PermissionRequirement(object=target, level=PermissionLevel.READ_WRITE)
                for target in (account, peer)
            )
        )
        self.live_permissions = ContextLivePermissions(self.context_id, source)
        self.permission_operations = CurrentPermissionOperations(self.live_permissions)

    async def require_permissions(
        self, requirements, *, reason="", ownership=(), **kwargs
    ):
        await self.permission_operations.require_permissions(
            requirements, reason=reason, ownership=ownership
        )

    async def resolve_runtime_config(self, plugin_name: str) -> _EmailConfig:
        if plugin_name != "email":
            raise AssertionError(f"unexpected plugin: {plugin_name!r}")
        return _EmailConfig()

    async def submit_outbound_email(
        self, intent: EmailOutboundIntent
    ) -> EmailOutboundQueuedReceipt:
        self.outbound.append(intent)
        if self.run_owned_operations is not None:
            return await self.run_owned_operations.submit_outbound_email(intent)
        return EmailOutboundQueuedReceipt(
            status=EmailOutboundStatus.QUEUED,
            message_id=MessageId("queued-message"),
            delivery_id=DeliveryId("queued-delivery"),
        )


def _connection() -> EmailConnection:
    return EmailConnection(
        execution=_EMAIL_EXECUTION_OWNER,
        connection_id=_CONNECTION_ID,
        name=_ACCOUNT,
        email_address=_ADDRESS,
        owner=_OWNER,
        acquisition_id=OperationId("email-acquire"),
        credential_selection=email_delivery_credentials(
            email_delivery_account(_ADDRESS, owner=_OWNER)
        ),
    )


def _connected_runtime(
    *, bindings: tuple[EmailBinding, ...] = ()
) -> _ConnectionRuntime:
    return _ConnectionRuntime(
        instance_rows(
            settings=build_empty_instance_state().settings,
            gateways=InstanceGatewayState(
                email_connections=(_connection(),), email_bindings=bindings
            ),
        )
    )


class _ResourceCommands:
    """The stored Context as a registration of its bytes reaches it."""

    def __init__(self, root: Path, held) -> None:
        def stored(context_id, record):
            return ContentAddressedResourceStore(
                context_resources_root(root, context_id)
            ).verify(record)

        self.held = held
        self.commands = context_commands(
            skill_is_effective=lambda *_: False, bytes_match=stored
        )

    async def read(self, context_id, question):
        return await self.held.read(context_id, question)

    async def now(self, context_id):
        return await self.held.now(context_id)

    async def submit(self, context_id, command, *, deadline):
        del context_id, deadline
        committed = await self.held.store.run(
            self.commands,
            command.name,
            command.data,
            command_id=str(command.command_id),
        )
        return committed.receipt


@asynccontextmanager
async def _running_code(root: Path) -> AsyncIterator[CodeCallContext]:
    """A stored Context of this connection's owner, in which code is running."""

    held = await open_lived_context(root / "domain.db", context_id=_CONTEXT_ID)
    try:
        inference = await held.answers(await held.hears("Do it"))
        claim = await held.runs("code", inference)
        yield CodeCallContext(root, held, inference, claim)
    finally:
        await held.close()


async def _executor(
    context: _EmailStepCtx, arguments, **collaborators: object
) -> RunOwnedOperations:
    """The product's executor of the recorded mail call."""

    code = context.code
    assert code is not None
    call = await code.records_call(
        str(context.request.name), arguments, phase=OperationPhase.EXECUTING
    )
    return code.executor(
        call,
        services={
            "live_permissions": context.live_permissions,
            "context_messages": _NoWorkspaceMessages(),
            "interaction_support": AcceptingInteractionSupport(),
            "filesystem_projection": _projection(code.root),
            **collaborators,
        },
    )


def _projection(root: Path) -> ContextFilesystemProjection:
    return ContextFilesystemProjection(
        context_id=_CONTEXT_ID,
        run_id=None,
        workdir=root,
        workspace_access=FileAccess.READ_WRITE,
        shared_root=root / "shared",
        user_root=root,
        workspace_namespace=FilesystemNamespace.HOST,
        user_namespace=FilesystemNamespace.HOST,
    )


def _step_ctx(
    runtime: _ConnectionRuntime,
    operation: str,
    *,
    code: CodeCallContext | None = None,
) -> _EmailStepCtx:
    return _EmailStepCtx(
        request=SyscallRequest(
            name=SyscallName(operation),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"name": _ACCOUNT},
        ),
        email_connections=EmailConnectionUseCases(runtime),
        code=code,
    )


async def _invoke_email(provider, arguments, context):
    if context.run_owned_operations is None:
        context.run_owned_operations = await _executor(context, arguments)
    registration = next(
        item for item in provider.ops() if item.name == context.request.name
    )
    assert registration.prepare is not None
    prepared = await registration.prepare(arguments, context)
    try:
        await context.require_permissions(
            prepared.requirements, ownership=prepared.ownership
        )
        return await prepared.invoke(context)
    finally:
        prepared.close()


async def test_reply_preserves_the_original_reply_relationship(tmp_path: Path) -> None:
    runtime = _connected_runtime()
    async with _running_code(tmp_path) as code:
        ctx = _step_ctx(runtime, "email.reply", code=code)

        receipt = await _invoke_email(
            EmailExecutionProvider(),
            {
                "name": _ACCOUNT,
                "folder": "INBOX",
                "imap_uid": "101",
                "text": "Thanks, looks good.",
                "connection_id": _connection().connection_id,
            },
            ctx,
        )

    intent = ctx.outbound[0]
    assert receipt["status"] == "queued"
    assert intent.in_reply_to == _PARENT_MESSAGE_ID
    assert intent.references == ("<root@example.com>", _PARENT_MESSAGE_ID)
    assert intent.subject == "Re: Nightly build"
    assert intent.to == (EmailAddress(address="ops@example.com", name="Ops"),)


async def test_outbound_attachment_is_named_by_the_path_the_agent_supplied(
    tmp_path: Path,
) -> None:
    """The recipient sees report.pdf, not the Resource identity behind it.

    Unreachable before the write side took paths: the intent's Resources were
    fed from an always-empty SyscallRequest field, so the attachment loop never
    ran and no envelope ever carried a file.
    """

    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "report.pdf").write_bytes(b"%PDF-1.4 quarterly")
    arguments = {
        "name": _ACCOUNT,
        "subject": "Quarterly numbers",
        "to": ["ops@example.com"],
        "text": "Attached.",
        "files": [str(reports / "report.pdf")],
        "connection_id": _connection().connection_id,
    }
    async with _running_code(tmp_path) as code:
        context = _step_ctx(_connected_runtime(), "email.send", code=code)
        context.run_owned_operations = await _executor(
            context,
            arguments,
            submission_files=ProjectedSubmissionFiles(_projection(tmp_path)),
            resources=ContextResourceServices(
                tmp_path,
                _ResourceCommands(tmp_path, code.held),
                actor_test_deadline,
            )(_CONTEXT_ID),
        )

        receipt = await _invoke_email(EmailExecutionProvider(), arguments, context)

        view = await code.rows(ContextView.of)
        posted = view.message(MessageId(receipt["message_id"]))
        (attachment,) = posted.attachments
        assert view.results == ()
        assert attachment.name == "report.pdf"
        resource = view.ask(
            lambda rows: rows.get(RESOURCE, str(attachment.resource_id))
        )
        store = ContentAddressedResourceStore(
            context_resources_root(tmp_path, _CONTEXT_ID)
        )
        assert store.read(resource) == (reports / "report.pdf").read_bytes()


async def test_attachment_ownership_is_explicit_in_the_public_result(
    tmp_path: Path,
) -> None:
    runtime = _connected_runtime()

    async with _running_code(tmp_path) as code:
        attached = await _invoke_email(
            EmailExecutionProvider(),
            {"name": _ACCOUNT, "connection_id": _connection().connection_id},
            _step_ctx(runtime, "email.attach", code=code),
        )
        binding = SetEmailBinding.model_validate(runtime.submitted[0].data).binding
        detached = await _invoke_email(
            EmailExecutionProvider(),
            {"name": _ACCOUNT, "connection_id": _connection().connection_id},
            _step_ctx(
                _connected_runtime(bindings=(binding,)), "email.detach", code=code
            ),
        )

    assert attached == {"status": "attached", "binding_id": str(binding.binding_id)}
    assert binding.owner_context_id == _CONTEXT_ID
    assert binding.connection_id == _CONNECTION_ID
    assert detached == {"status": "detached", "removed": 1}


class _PartialDeliveryMailbox:
    """SMTP boundary accepting one recipient and refusing another."""

    def __init__(self) -> None:
        self.native_references: list[SendAttempt] = []

    async def send_delivery(
        self,
        *,
        route: EmailDeliveryRoute,
        account: object,
        credential_selection: object,
        message: object,
        attachments: tuple[ResolvedMessageAttachment, ...],
        native_delivery: SendAttempt | None = None,
    ) -> EmailSendConfirmation:
        assert native_delivery is not None
        self.native_references.append(native_delivery)
        del route, message, attachments
        return EmailSendConfirmation(
            rfc_message_id="<sent-1@example.com>",
            accepted_recipients=("ok@example.com",),
            refused_recipients=("refused@example.com",),
            smtp_response={"refused@example.com": "550 mailbox unavailable"},
            subject="Status",
            to=(
                EmailAddress(address="ok@example.com"),
                EmailAddress(address="refused@example.com"),
            ),
        )


def _delivery_request() -> ProviderSendRequest:
    return ProviderSendRequest(
        context_id=_CONTEXT_ID,
        operation_id=OperationId("delivery-1"),
        message_id=MessageId("message-1"),
        attempt=1,
        endpoint_id=email_endpoint_id(_ADDRESS),
        provider_target=EmailDeliveryTarget(
            account=email_delivery_account(_ADDRESS),
            credential_selection=email_delivery_credentials(
                email_delivery_account(_ADDRESS)
            ),
            kind=DeliveryTargetKind.EMAIL,
            route=EmailDeliveryRoute(
                owner=IMProfileOwner.instance(),
                name="main",
                execution=_EMAIL_EXECUTION_OWNER,
            ),
            subject="Status",
            to_endpoint_ids=(
                email_endpoint_id("ok@example.com"),
                email_endpoint_id("refused@example.com"),
            ),
        ),
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="status"),
        attachments=(),
        email_envelope=ResolvedEmailDeliveryEnvelope(
            account=email_delivery_account(_ADDRESS),
            credential_selection=email_delivery_credentials(
                email_delivery_account(_ADDRESS)
            ),
            route=EmailDeliveryRoute(
                owner=IMProfileOwner.instance(),
                name="main",
                execution=_EMAIL_EXECUTION_OWNER,
            ),
            subject="Status",
            to=(
                EmailAddress(address="ok@example.com"),
                EmailAddress(address="refused@example.com"),
            ),
            cc=(),
            bcc=(),
            reply_to=(),
            html="",
            in_reply_to="",
            references=(),
        ),
    )


async def test_partial_delivery_is_reported_to_the_agent() -> None:
    mailbox = _PartialDeliveryMailbox()
    resolver = ProductionProviderDeliveryPortResolver(
        im=_UnusedIM(),
        email=mailbox,
        gateway_specs=(),
    )
    request = _delivery_request()

    outcome = await resolver(request.provider_target).send(
        request, idempotency_key="delivery-1:1"
    )

    assert mailbox.native_references == [request.reference]
    assert isinstance(outcome, ProviderReceipt)
    assert "refused@example.com" in outcome.model_dump_json()


class _UnusedIM:
    async def send_delivery(
        self,
        request: object,
        *,
        context_id: ContextId,
        expected_account: object,
        profile_id: object,
        profile_owner: object,
        endpoint_id: str,
        interaction: object,
        request_message_id: str,
    ) -> object:
        del request, endpoint_id, interaction, request_message_id
        raise AssertionError("IM delivery is not part of the email lifecycle")
