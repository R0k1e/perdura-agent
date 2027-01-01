from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest
from helpers.instance_rows import instance_rows
from helpers.instance_state import build_empty_instance_state
from perdura.abi.context import ContextRevision
from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.execution.syscall import SyscallName, SyscallRequest
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.execution.verified_route import FilesystemAdmission, RouteObservation
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailBinding,
    EmailBindingId,
    EmailExecutionOwner,
    EmailMessageDetail,
    EmailOutboundIntent,
    EmailOutboundQueuedReceipt,
    EmailOutboundStatus,
    email_connection_identity,
)
from perdura.abi.plugin.messaging_identity import EmailServiceIdentity
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    MessagingAccountPermissionObject,
    MessagingCounterpartPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.app.email_connection_use_cases import EmailConnectionUseCases
from perdura.kernel.instance.gateways import (
    EmailConnection,
    InstanceGatewayState,
    SetEmailBinding,
)
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.plugins.builtin.email.execution_provider import (
    EmailConnectResult,
    EmailExecutionProvider,
    EmailOperationContext,
)
from perdura.primitive.identities import (
    ContextId,
    DeliveryId,
    InstanceId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RunId,
)

_EMAIL_EXECUTION_OWNER = EmailExecutionOwner(
    context_id=ContextId("context-1"), run_id=RunId("run-1")
)


class _Config:
    def read_plugin_config_payload(self, name: str) -> dict[str, object]:
        assert name == "email"
        return {
            "profiles": [
                {
                    "name": "main",
                    "fields": {
                        "email_address": "ops@example.com",
                        "smtp_host": "smtp.example.test",
                        "smtp_port": "587",
                        "smtp_security": "starttls",
                        "imap_host": "imap.example.test",
                        "imap_port": "993",
                        "imap_security": "tls",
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
                entry_key="main",
                owner_kind=OwnerScopeKind.CONTEXT,
                context_origin=ContextRevision(
                    context_id=ContextId("context-1"), revision=0
                ),
            ),
        )


@dataclass
class _RunOwnedOperations:
    staged: list[tuple[str, ...]] = field(default_factory=list)

    async def stage_attachments(
        self, files: tuple[str, ...]
    ) -> tuple[ResourceAttachment, ...]:
        self.staged.append(files)
        return tuple(
            ResourceAttachment(
                resource_id=ResourceId(f"resource:{item}"), name=Path(item).name
            )
            for item in files
        )


@dataclass
class _Ctx:
    request: SyscallRequest
    email_connections: EmailConnectionUseCases = field(
        default_factory=lambda: EmailConnectionUseCases(_Runtime())
    )
    email_operations: _Operations = field(default_factory=lambda: _Operations())
    operation_id: OperationId = field(default_factory=lambda: OperationId("op-email"))
    context_id: ContextId = field(default_factory=lambda: ContextId("context-1"))
    run_id: RunId = field(default_factory=lambda: RunId("run-1"))
    workdir: Path | None = None
    input_resource_ids: tuple[ResourceId, ...] = ()
    outbound_intents: list[EmailOutboundIntent] = field(default_factory=list)
    run_owned_operations: _RunOwnedOperations = field(
        default_factory=_RunOwnedOperations
    )

    instance_id: InstanceId = field(default_factory=lambda: InstanceId("local"))
    authorized: list[tuple[PermissionRequirement, ...]] = field(default_factory=list)
    blocked: str | None = None

    async def require_permissions(
        self, requirements, *, reason="", ownership=()
    ) -> None:
        self.authorized.append(requirements)
        if any(
            isinstance(item.object, MessagingCounterpartPermissionObject)
            and item.object.counterpart_id == self.blocked
            for item in requirements
        ):
            raise PermissionError("Required counterpart authority is unavailable")

    async def resolve_runtime_config(self, plugin_name: str) -> _Config:
        assert plugin_name == "email"
        return _Config()

    async def submit_outbound_email(
        self, intent: EmailOutboundIntent
    ) -> EmailOutboundQueuedReceipt:
        self.outbound_intents.append(intent)
        self.email_operations.timeline.append("commit")
        return EmailOutboundQueuedReceipt(
            status=EmailOutboundStatus.QUEUED,
            message_id=MessageId("queued-message"),
            delivery_id=DeliveryId("queued-delivery"),
        )


@dataclass
class _Runtime:
    state: InstanceRows = field(default_factory=build_empty_instance_state)
    submitted: list[Command] = field(default_factory=list)
    timeline: list[str] = field(default_factory=list)

    def command_time(self) -> OccurredAt:
        return OccurredAt(10.0)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.submitted.append(command)
        self.timeline.append("fact")
        position = LogPosition(len(self.submitted))
        return AppendReceipt(
            first_position=position,
            last_position=position,
            message_ids=(MessageId(f"message-{position}"),),
        )


@dataclass
class _Operations:
    def holds_connection(self, connection, context):
        return connection.owner == context.owner

    async def binding_changed(self, connection: EmailConnection) -> None:
        del connection

    calls: list[tuple[str, str]] = field(default_factory=list)
    timeline: list[str] = field(default_factory=list)
    fail_disconnect: bool = False
    invoke_result: object = field(default_factory=lambda: {"status": "ok"})

    async def connect(
        self,
        name: str,
        context: EmailOperationContext,
        *,
        acquisition_id,
        retained=None,
    ) -> EmailConnectResult:
        self.calls.append(("connect", name))
        self.timeline.append("transport")
        return EmailConnectResult(
            connection=EmailConnection(
                credential_selection=_credential_selection(),
                execution=_EMAIL_EXECUTION_OWNER,
                connection_id=email_connection_identity(
                    IMProfileOwner.context(ContextId("context-1")),
                    "main",
                    _EMAIL_EXECUTION_OWNER,
                    acquisition_id=OperationId("email-acquire"),
                ),
                owner=IMProfileOwner.context(ContextId("context-1")),
                name=name,
                email_address="ops@example.com",
                acquisition_id=OperationId("email-acquire"),
            ),
            acquired=True,
            output={"email_address": "ops@example.com"},
        )

    async def disconnect(
        self, connection: EmailConnection, context: EmailOperationContext
    ) -> dict[str, object]:
        self.calls.append(("disconnect", connection.name))
        if self.fail_disconnect:
            raise RuntimeError("transport disconnect failed")
        return {"status": "disconnected"}

    async def invoke(
        self,
        operation: str,
        arguments: dict[str, object],
        context: EmailOperationContext,
        *,
        connection: EmailConnection,
    ) -> object:
        self.calls.append((operation, str(arguments["name"])))
        self.timeline.append(f"read:{operation}")
        return self.invoke_result


def _request(name: str, arguments: dict[str, object]) -> SyscallRequest:
    return SyscallRequest(
        name=SyscallName(name),
        result_authority=MessageAuthority.RUNTIME,
        arguments=arguments,
    )


def _credential_selection() -> SecretMaterializationRequest:
    return SecretMaterializationRequest(
        bindings=(),
        account=MessagingAccountPermissionObject(
            instance_id=InstanceId("local"),
            owner=IMProfileOwner.context(ContextId("context-1")),
            platform="email",
            profile_name="main",
            account_identity="ops@example.com",
            service_identity=EmailServiceIdentity(
                smtp_host="smtp.example.test",
                smtp_port=587,
                smtp_security="starttls",
                imap_host="imap.example.test",
                imap_port=993,
                imap_security="tls",
            ).model_dump_json(),
        ),
    )


def _connection() -> EmailConnection:
    return EmailConnection(
        credential_selection=_credential_selection(),
        execution=_EMAIL_EXECUTION_OWNER,
        connection_id=email_connection_identity(
            IMProfileOwner.context(ContextId("context-1")),
            "main",
            _EMAIL_EXECUTION_OWNER,
            acquisition_id=OperationId("email-acquire"),
        ),
        owner=IMProfileOwner.context(ContextId("context-1")),
        name="main",
        email_address="ops@example.com",
        acquisition_id=OperationId("email-acquire"),
    )


def _runtime_with_connection(*, bindings: tuple[EmailBinding, ...] = ()) -> _Runtime:
    return _Runtime(
        state=instance_rows(
            settings=build_empty_instance_state().settings,
            gateways=InstanceGatewayState(
                email_connections=(_connection(),), email_bindings=bindings
            ),
        )
    )


@pytest.mark.anyio
async def test_email_disconnect_failure_does_not_remove_actor_connection() -> None:
    runtime = _runtime_with_connection()
    operations = _Operations(fail_disconnect=True)
    provider = EmailExecutionProvider()

    with pytest.raises(RuntimeError, match="transport disconnect failed"):
        await _run(
            provider,
            {"name": "main", "connection_id": _connection().connection_id},
            _Ctx(
                _request(
                    "email.disconnect",
                    {"name": "main", "connection_id": _connection().connection_id},
                ),
                email_connections=EmailConnectionUseCases(runtime),
                email_operations=operations,
            ),
        )

    assert runtime.submitted == []


@pytest.mark.anyio
async def test_email_attach_continues_the_context_lease_in_a_fresh_execution() -> None:
    runtime = _runtime_with_connection()
    provider = EmailExecutionProvider()
    await _run(
        provider,
        {"name": "main", "connection_id": _connection().connection_id},
        _Ctx(
            _request(
                "email.attach",
                {"name": "main", "connection_id": _connection().connection_id},
            ),
            email_connections=EmailConnectionUseCases(runtime),
            run_id=RunId("another-run"),
        ),
    )
    await _run(
        provider,
        {"name": "main", "connection_id": _connection().connection_id},
        _Ctx(
            _request(
                "email.attach",
                {"name": "main", "connection_id": _connection().connection_id},
            ),
            email_connections=EmailConnectionUseCases(runtime),
        ),
    )
    binding = SetEmailBinding.model_validate(runtime.submitted[0].data).binding
    assert binding.owner_context_id == _EMAIL_EXECUTION_OWNER.context_id


@pytest.mark.anyio
async def test_email_attach_requires_connection_and_skips_exact_duplicate() -> None:
    provider = EmailExecutionProvider()
    with pytest.raises(ValueError, match="canonical connection"):
        await _run(
            provider,
            {"name": "main", "connection_id": _connection().connection_id},
            _Ctx(
                _request(
                    "email.attach",
                    {"name": "main", "connection_id": _connection().connection_id},
                )
            ),
        )

    binding = EmailBinding(
        binding_id=EmailBindingId(
            f"email:context-1:{_connection().connection_id}:INBOX"
        ),
        connection_id=email_connection_identity(
            IMProfileOwner.context(ContextId("context-1")),
            "main",
            _EMAIL_EXECUTION_OWNER,
            acquisition_id=OperationId("email-acquire"),
        ),
        channel=f"email:context-1:{_connection().connection_id}:INBOX",
        folder="INBOX",
        owner_context_id=ContextId("context-1"),
    )
    runtime = _runtime_with_connection(bindings=(binding,))
    await _run(
        provider,
        {"name": "main", "connection_id": _connection().connection_id},
        _Ctx(
            _request(
                "email.attach",
                {"name": "main", "connection_id": _connection().connection_id},
            ),
            email_connections=EmailConnectionUseCases(runtime),
            email_operations=_Operations(),
        ),
    )
    assert runtime.submitted == []


def test_email_provider_covers_the_complete_mailbox_operation_family() -> None:
    provider = EmailExecutionProvider()

    # Connecting is no longer one of them: it is a background Handle operation
    # owned by EmailConnectDriver, which registers email.connect and
    # email.connect_cancel of its own.
    assert {registration.name for registration in provider.ops()} == {
        "email.attach",
        "email.disconnect",
        "email.download_attachment",
        "email.detach",
        "email.get_message",
        "email.list_folders",
        "email.list_messages",
        "email.mark_read",
        "email.move",
        "email.reply",
        "email.send",
    }


def test_each_email_operation_is_classified_by_what_it_does() -> None:
    """INLINE is what commits local state; everything that reaches a server is not."""

    ceilings = {
        registration.name: registration.ceiling
        for registration in EmailExecutionProvider().ops()
    }

    # attach and detach write one Job fact; send commits an envelope and returns a
    # queued receipt, and its SMTP exchange belongs to the delivery worker.
    inline = {"email.attach", "email.detach", "email.send"}
    assert {
        name for name, ceiling in ceilings.items() if ceiling is SyscallCeiling.LOCAL
    } == inline
    # Every other row is an IMAP or SMTP round trip. mark_read is a SELECT and a
    # UID STORE against the server; reply reads the original over IMAP before it
    # commits.
    assert {
        name for name, ceiling in ceilings.items() if ceiling is SyscallCeiling.EXTERNAL
    } == set(ceilings) - inline
    assert {"email.mark_read", "email.reply"} <= set(ceilings) - inline


async def _run(provider, arguments, context):
    registration = next(
        item for item in provider.ops() if item.name == str(context.request.name)
    )
    assert registration.prepare is not None
    assert registration.prepare is not None
    prepared = await registration.prepare(arguments, context)
    await context.require_permissions(
        prepared.requirements, ownership=prepared.ownership
    )
    return await prepared.invoke(context)


@pytest.mark.anyio
async def test_email_send_queues_one_multi_recipient_envelope_before_smtp() -> None:
    runtime = _runtime_with_connection()
    context = _Ctx(
        _request(
            "email.send", {"name": "main", "connection_id": _connection().connection_id}
        ),
        email_connections=EmailConnectionUseCases(runtime),
        email_operations=_Operations(),
    )

    result = await _run(
        EmailExecutionProvider(),
        {
            "name": "main",
            "subject": "Status",
            "to": ["one@example.com", "two@example.com"],
            "cc": ["copy@example.com"],
            "text": "Ready",
            "connection_id": _connection().connection_id,
        },
        context,
    )

    assert result == {
        "status": "queued",
        "message_id": "queued-message",
        "delivery_id": "queued-delivery",
    }
    assert len(context.outbound_intents) == 1
    assert tuple(item.address for item in context.outbound_intents[0].to) == (
        "one@example.com",
        "two@example.com",
    )


@pytest.mark.anyio
async def test_email_send_registers_the_supplied_workdir_paths_as_resources() -> None:
    context = _Ctx(
        _request(
            "email.send", {"name": "main", "connection_id": _connection().connection_id}
        ),
        email_connections=EmailConnectionUseCases(_runtime_with_connection()),
        email_operations=_Operations(),
    )

    await _run(
        EmailExecutionProvider(),
        {
            "name": "main",
            "subject": "Invoice",
            "to": ["one@example.com"],
            "text": "Attached",
            "files": ["/billing/invoice.pdf", "/billing/invoice.pdf"],
            "connection_id": _connection().connection_id,
        },
        context,
    )

    (intent,) = context.outbound_intents
    (attachment,) = intent.attachments
    assert attachment.name == "invoice.pdf"


@pytest.mark.anyio
async def test_email_send_refuses_an_identifier_shaped_file_reference() -> None:
    context = _Ctx(
        _request(
            "email.send", {"name": "main", "connection_id": _connection().connection_id}
        ),
        email_connections=EmailConnectionUseCases(_runtime_with_connection()),
        email_operations=_Operations(),
    )

    with pytest.raises(ValueError, match="absolute capability paths"):
        await _run(
            EmailExecutionProvider(),
            {
                "name": "main",
                "subject": "Invoice",
                "to": ["one@example.com"],
                "text": "Attached",
                "files": [{"resource_id": "resource-1", "name": "invoice.pdf"}],
                "connection_id": _connection().connection_id,
            },
            context,
        )

    assert context.outbound_intents == []


@pytest.mark.anyio
async def test_email_reply_requires_and_preserves_canonical_rfc_parent() -> None:
    original = EmailMessageDetail(
        imap_uid="42",
        rfc_message_id="<parent@example.com>",
        folder="INBOX",
        subject="Question",
        sender=EmailAddress(address="sender@example.com"),
        references=("<root@example.com>",),
        text="Question",
    )
    context = _Ctx(
        _request(
            "email.reply",
            {"name": "main", "connection_id": _connection().connection_id},
        ),
        email_connections=EmailConnectionUseCases(_runtime_with_connection()),
        email_operations=_Operations(invoke_result=original.model_dump(mode="json")),
    )

    await _run(
        EmailExecutionProvider(),
        {
            "name": "main",
            "folder": "INBOX",
            "imap_uid": "42",
            "text": "Yes",
            "connection_id": _connection().connection_id,
        },
        context,
    )

    intent = context.outbound_intents[0]
    assert intent.in_reply_to == "<parent@example.com>"
    assert intent.references == ("<root@example.com>", "<parent@example.com>")
    # The original is read over IMAP before the envelope is committed, which is
    # why a reply is a round trip to the mail server and a send is not.
    assert context.email_operations.timeline == ["read:email.get_message", "commit"]


@pytest.mark.anyio
async def test_email_reply_rejects_message_without_canonical_rfc_parent() -> None:
    original = EmailMessageDetail(
        imap_uid="42",
        folder="INBOX",
        subject="Question",
        sender=EmailAddress(address="sender@example.com"),
        text="Question",
    )
    context = _Ctx(
        _request(
            "email.reply",
            {"name": "main", "connection_id": _connection().connection_id},
        ),
        email_connections=EmailConnectionUseCases(_runtime_with_connection()),
        email_operations=_Operations(invoke_result=original.model_dump(mode="json")),
    )

    with pytest.raises(ValueError, match="canonical RFC parent"):
        await _run(
            EmailExecutionProvider(),
            {
                "name": "main",
                "folder": "INBOX",
                "imap_uid": "42",
                "text": "Yes",
                "connection_id": _connection().connection_id,
            },
            context,
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "recipient", ("COPY@Example.COM", {"address": "COPY@Example.COM", "name": "Copy"})
)
async def test_every_outbound_recipient_has_the_same_canonical_authority(
    recipient,
) -> None:
    context = _Ctx(
        _request("email.send", {}),
        email_connections=EmailConnectionUseCases(_runtime_with_connection()),
    )
    arguments = {
        "name": "main",
        "connection_id": _connection().connection_id,
        "subject": "Status",
        "to": "PRIMARY@Example.COM",
        "cc": recipient,
        "bcc": "HIDDEN@Example.COM",
        "text": "Current status.",
    }
    registration = next(
        item for item in EmailExecutionProvider().ops() if item.name == "email.send"
    )
    assert registration.prepare is not None
    prepared = await registration.prepare(arguments, context)
    targets = {
        item.object.counterpart_id
        for item in prepared.requirements
        if isinstance(item.object, MessagingCounterpartPermissionObject)
    }
    assert targets == {"primary@example.com", "copy@example.com", "hidden@example.com"}
    assert all(
        item.level is PermissionLevel.READ_WRITE for item in prepared.requirements
    )
    assert context.outbound_intents == []
    arguments["to"] = "substituted@example.com"
    await prepared.invoke(context)
    assert context.outbound_intents[0].to[0].address == "primary@example.com"


@pytest.mark.anyio
async def test_a_missing_copied_recipient_prevents_attachment_registration_and_send() -> (
    None
):
    context = _Ctx(
        _request("email.send", {}),
        email_connections=EmailConnectionUseCases(_runtime_with_connection()),
        blocked="copy@example.com",
    )
    with pytest.raises(PermissionError):
        await _run(
            EmailExecutionProvider(),
            {
                "name": "main",
                "connection_id": _connection().connection_id,
                "subject": "Invoice",
                "to": "primary@example.com",
                "cc": "COPY@Example.COM",
                "files": ["/billing/invoice.pdf"],
            },
            context,
        )
    assert context.run_owned_operations.staged == []
    assert context.outbound_intents == []


@pytest.mark.anyio
async def test_reply_authorizes_the_account_read_before_original_lookup() -> None:
    original = EmailMessageDetail(
        imap_uid="42",
        folder="INBOX",
        rfc_message_id="<original@example.test>",
        subject="Question",
        sender=EmailAddress(address="SENDER@Example.COM"),
        text="Question",
    )
    context = _Ctx(
        _request("email.reply", {}),
        email_connections=EmailConnectionUseCases(_runtime_with_connection()),
        email_operations=_Operations(invoke_result=original.model_dump(mode="json")),
    )
    await _run(
        EmailExecutionProvider(),
        {
            "name": "main",
            "connection_id": _connection().connection_id,
            "folder": "INBOX",
            "imap_uid": "42",
            "text": "Reply",
            "to": "forged@example.test",
            "cc": "forged-copy@example.test",
        },
        context,
    )
    assert isinstance(context.authorized[0][0].object, MessagingAccountPermissionObject)
    assert context.authorized[0][0].level is PermissionLevel.READ
    assert context.outbound_intents[0].to == (
        EmailAddress(address="sender@example.com"),
    )
    assert context.outbound_intents[0].cc == ()


@pytest.mark.anyio
async def test_display_name_cannot_hide_a_prohibited_transport_recipient() -> None:
    context = _Ctx(
        _request("email.send", {}),
        email_connections=EmailConnectionUseCases(_runtime_with_connection()),
        blocked="blocked@example.com",
    )
    with pytest.raises(PermissionError):
        await _run(
            EmailExecutionProvider(),
            {
                "name": "main",
                "connection_id": _connection().connection_id,
                "subject": "Status",
                "to": "Alice <blocked@example.com>",
            },
            context,
        )
    assert context.outbound_intents == []


@dataclass
class _HeldDirectory:
    closed: bool = False

    def close(self) -> None:
        self.closed = True


@dataclass
class _DownloadCtx(_Ctx):
    """A Step whose resolver refuses the email account and owns its downloads/."""

    private_root: Path = field(default_factory=lambda: Path("/task/private"))
    directory: _HeldDirectory = field(default_factory=_HeldDirectory)
    filesystem_ownership: tuple[PermissionRequirement, ...] = ()

    async def require_permissions(
        self, requirements, *, reason="", ownership=(), refusal_aliases=()
    ) -> None:
        self.authorized.append(requirements)
        if any(
            isinstance(item.object, MessagingAccountPermissionObject)
            for item in requirements
        ):
            raise PermissionError("explicit none on the email account")

    def prepare_filesystem_target(self, path, *, extent, follow_final_symlink=True):
        del extent, follow_final_symlink
        assert path == str(self.private_root / "downloads")
        return self.directory

    async def admit_filesystem(self, entry, *, required_access, extent):
        del required_access
        identity = FilesystemIdentity(
            instance_id=self.instance_id,
            namespace=FilesystemNamespace.TASK,
            owner_context_id=self.context_id,
            path=str(self.private_root / "downloads"),
        )
        requirement = PermissionRequirement(
            object=FilesystemPermissionObject(
                instance_id=self.instance_id,
                namespace=FilesystemNamespace.TASK,
                owner_context_id=self.context_id,
                path=str(self.private_root / "downloads"),
                extent=extent,
            ),
            level=PermissionLevel.READ_WRITE,
        )
        return FilesystemAdmission(
            requirement, (), RouteObservation("/", identity, identity, (), True)
        )


@dataclass
class _FetchingOperations(_Operations):
    fetched: list[int] = field(default_factory=list)

    async def fetch_attachment(
        self, context, *, connection, folder, imap_uid, index, max_bytes
    ):
        self.fetched.append(index)
        raise AssertionError("the account refusal must come before any fetch")


@pytest.mark.anyio
async def test_an_account_refusal_stops_a_download_before_any_fetch() -> None:
    operations = _FetchingOperations()
    context = _DownloadCtx(
        _request("email.download_attachment", {}),
        email_connections=EmailConnectionUseCases(_runtime_with_connection()),
        email_operations=operations,
    )
    provider = EmailExecutionProvider()
    registration = next(
        item for item in provider.ops() if item.name == "email.download_attachment"
    )
    assert registration.prepare is not None
    prepared = await registration.prepare(
        {
            "name": "main",
            "connection_id": _connection().connection_id,
            "folder": "INBOX",
            "imap_uid": "42",
            "index": 0,
        },
        context,
    )
    try:
        with pytest.raises(PermissionError):
            await context.require_permissions(prepared.requirements)
    finally:
        prepared.close()

    levels = {type(item.object): item.level for item in context.authorized[0]}
    assert levels == {
        MessagingAccountPermissionObject: PermissionLevel.READ,
        FilesystemPermissionObject: PermissionLevel.READ_WRITE,
    }
    assert operations.fetched == []
    assert context.directory.closed


@pytest.mark.anyio
@pytest.mark.parametrize(
    "arguments",
    ({"index": -1}, {"index": True}, {"index": "0"}, {"index": 0, "max_bytes": 0}),
    ids=("negative", "bool", "text", "zero-max-bytes"),
)
async def test_a_download_with_an_unusable_index_or_bound_is_refused_at_preparation(
    arguments: dict[str, object],
) -> None:
    operations = _FetchingOperations()
    context = _DownloadCtx(
        _request("email.download_attachment", {}),
        email_connections=EmailConnectionUseCases(_runtime_with_connection()),
        email_operations=operations,
    )
    registration = next(
        item
        for item in EmailExecutionProvider().ops()
        if item.name == "email.download_attachment"
    )
    assert registration.prepare is not None
    with pytest.raises(ValueError):
        await registration.prepare(
            {
                "name": "main",
                "connection_id": _connection().connection_id,
                "imap_uid": "42",
                **arguments,
            },
            context,
        )
    assert operations.fetched == []
