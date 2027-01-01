"""What the email adapter promises about IMAP responses.

Three properties, all driven through a real IMAP endpoint over a real socket by
the production adapter via `imaplib` — nothing on the path under test is
replaced.

**Folder names survive any hierarchy delimiter.** RFC 3501 lets each server
choose the delimiter it reports in LIST: Gmail uses "/", Dovecot and GreenMail
use ".". Assuming one silently returns the unparsed protocol line as a folder.

**A refused operation raises.** An empty list must mean the server answered OK
with nothing. If a rejection also produced an empty list, the Agent would act on
"this mailbox is empty" when the truth is "the server refused", and no result it
can read would say otherwise.

**The watch loop never loses a message it did not read.** Its high-water mark
is what stops a message being delivered twice, so advancing it past a UID that
was never fetched hides that message from every later poll. A message that
cannot be represented is a different case and must be passed over, or one bad
message stops the folder forever.
"""

from __future__ import annotations

import asyncio
import contextlib
import email
import imaplib
import re
import smtplib
import socket
import ssl
import threading
from collections.abc import AsyncIterator
from email.message import EmailMessage
from email.policy import default
from email.utils import parsedate_to_datetime
from importlib.metadata import version
from pathlib import Path

import anyio
import pytest
from helpers.email_corpus import CORPUS, attachment_bytes, mailbox_of
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_mail_servers import (
    FOLDERS,
    MESSAGE,
    UID,
    ImapCommand,
    ScriptedIMAPServer,
    ScriptedSMTPServer,
)
from helpers.stored_secret import stored_secret
from perdura.abi.execution.network import (
    NetworkStreamPolicy,
)
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailEvent,
    EmailExecutionOwner,
    EmailMessageSummary,
    EmailOperationContext,
    EmailOutboundMessage,
    EmailSecurity,
    MaterializedEmailTransport,
    PreparedEmailTransport,
)
from perdura.abi.plugin.email_credentials import prepare_email_credentials
from perdura.abi.plugin.gateway import IngressQueuesConfig
from perdura.abi.plugin.messaging_identity import (
    EmailServiceIdentity,
    email_account_from_profile,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.security import OpaqueSecretRef, SecretBindingMetadata
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.gateway.email_operation_port import (
    StandardEmailAdapterFactory,
    StandardEmailOperationPort,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.plugins.builtin.email.adapter import StandardEmailAdapter
from perdura.plugins.gateway.common.attachments import MAX_INGRESS_BYTES
from perdura.primitive.identities import CommandId, ContextId, OperationId, RunId

from .email_test_support import issue_loopback_mail_tls, loopback_adapter_for


class _MailAcquisition:
    """Retain exact configured credentials while the real adapter owns its sockets."""

    def __init__(self, root: Path, *, smtp_port: int, imap_port: int):
        self.backend = SecretOperationBackend(LocalSecretBackend(root / "secrets.json"))
        self.bindings = {}
        self.revisions = {}
        for name, value in (
            ("mail-user", "agent"),
            ("mail-password", "scripted-server-accepts-anything"),
        ):
            command = CommandId(f"mail-fixture:{name}")
            key = SecretBindingKey(
                owner_kind=SecretBindingOwnerKind.INSTANCE,
                owner_id="instance",
                name=name,
            )
            self.revisions[name] = (key, self.backend.set(command, key, value))
            self.bindings[name] = SecretBindingMetadata(
                name=name,
                owner=IMProfileOwner.instance(),
                binding_identity=derive_secret_binding_id(command, name),
            )
        self.profile = {
            "email_address": "agent@example.test",
            "smtp_host": "127.0.0.1",
            "smtp_port": smtp_port,
            "smtp_security": "none",
            "imap_host": "127.0.0.1",
            "imap_port": imap_port,
            "imap_security": "none",
            "username": OpaqueSecretRef(name="mail-user"),
            "password": OpaqueSecretRef(name="mail-password"),
        }
        account = email_account_from_profile(
            instance_id=LOCAL_INSTANCE_ID,
            owner=IMProfileOwner.instance(),
            name="shared",
            profile=self.profile,
        )
        self.selection = PreparedEmailTransport(
            account=account,
            email_address=account.account_identity,
            service=EmailServiceIdentity.model_validate_json(account.service_identity),
            credentials=prepare_email_credentials(self.profile, self.bindings),
        )
        self.config = ProjectedRuntimeConfigService(
            payload={
                "profiles": [
                    {
                        "name": "shared",
                        "enabled": True,
                        "fields": {
                            field: str(value)
                            for field, value in self.profile.items()
                            if not isinstance(value, OpaqueSecretRef)
                        },
                        "secret_refs": {
                            field: value
                            for field, value in self.profile.items()
                            if isinstance(value, OpaqueSecretRef)
                        },
                    }
                ]
            },
            secret_value_reader=lambda: {},
            secret_bindings=self.bindings,
        )

    async def materialize(self) -> MaterializedEmailTransport:
        values = {
            name: await stored_secret(self.backend, key, revision)
            for name, (key, revision) in self.revisions.items()
        }
        return MaterializedEmailTransport(
            self.selection,
            SecretResolver(values.get, binding_metadata=self.bindings.get),
        )

    async def retained(self, connection) -> MaterializedEmailTransport:
        assert connection.credential_selection == self.selection.secret_selection
        assert connection.certificate_selection is None
        return await self.materialize()


def _mail_factory() -> StandardEmailAdapterFactory:
    return StandardEmailAdapterFactory(
        queue_config=IngressQueuesConfig().email,
        egress=host_configured_egress,
        adapter_constructor=lambda: StandardEmailAdapter,
    )


async def test_outbound_headers_and_greeting_use_sender_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "getfqdn", lambda *_args: "host.ip6.arpa")
    with ScriptedSMTPServer() as smtp, ScriptedIMAPServer() as imap:
        adapter = loopback_adapter_for(imap.port, smtp_port=smtp.port, watch_folders=())
        try:
            await adapter.send(
                EmailOutboundMessage(
                    subject="A threaded reply",
                    to=(EmailAddress(address="recipient@example.test"),),
                    text="The requested result is attached separately.",
                    in_reply_to="<parent@example.test>",
                    references=("<parent@example.test>",),
                )
            )
        finally:
            await adapter.disconnect()
        (accepted,) = smtp.accepted_messages
        message = accepted.parsed
        assert parsedate_to_datetime(str(message["Date"])).utcoffset() is not None
        assert str(message["Message-Id"]).rsplit("@", 1)[1] == "example.test>"
        assert smtp.greetings == ("example.test",)
        assert str(message["In-Reply-To"]) == "<parent@example.test>"
        assert str(message["References"]) == "<parent@example.test>"


@pytest.mark.parametrize("delimiter", (".", "/"))
async def test_folder_names_are_read_whatever_delimiter_the_server_declares(
    delimiter: str,
) -> None:
    with ScriptedIMAPServer(delimiter=delimiter) as server:
        adapter = loopback_adapter_for(server.port)
        try:
            folders = await adapter.list_folders()
        finally:
            await adapter.disconnect()

    assert tuple(folders) == FOLDERS


async def test_a_folder_is_listed_and_opened_by_its_readable_name() -> None:
    # The server stores non-ASCII mailbox names in modified UTF-7.
    stored = ("INBOX", "&W1hoYw-", "Tom &- Jerry", "&VAxrZZXumJg-/&UbJ6gQ-")
    readable = [
        "INBOX",
        "\u5b58\u6863",
        "Tom & Jerry",
        "\u540c\u6b65\u95ee\u9898/\u51b2\u7a81",
    ]
    with ScriptedIMAPServer(folders=stored, mailbox=_numbered(1)) as server:
        adapter = loopback_adapter_for(server.port, watch_folders=())
        try:
            folders = await adapter.list_folders()
            rows, _not_listed = await adapter.list_messages(
                folder="\u5b58\u6863", limit=5, unread_only=False
            )
        finally:
            await adapter.disconnect()
        selected = [command.line for command in server.commands_named("SELECT")]

    assert folders == readable
    assert [row.imap_uid for row in rows] == ["1"]
    assert any("&W1hoYw-" in line for line in selected)


async def test_a_refused_list_raises_instead_of_reporting_no_folders() -> None:
    with ScriptedIMAPServer(refuse=frozenset({"LIST"})) as server:
        adapter = loopback_adapter_for(server.port)
        try:
            with pytest.raises(RuntimeError, match="list_folders"):
                await adapter.list_folders()
        finally:
            await adapter.disconnect()


@pytest.mark.parametrize(
    ("case_value_1",),
    [
        pytest.param(
            "SEARCH", id="a_refused_search_raises_instead_of_reporting_no_messages"
        ),
        pytest.param(
            "FETCH", id="a_refused_fetch_raises_instead_of_dropping_the_message"
        ),
    ],
)
async def test_a_refused_search_raises_instead_of_reporting_no_messages(
    case_value_1: str,
) -> None:
    with ScriptedIMAPServer(refuse=frozenset({case_value_1})) as server:
        adapter = loopback_adapter_for(server.port)
        try:
            with pytest.raises(RuntimeError, match="list_messages"):
                await adapter.list_messages(folder="INBOX", limit=10, unread_only=False)
        finally:
            await adapter.disconnect()


async def test_a_fetch_carrying_no_message_raises() -> None:
    with ScriptedIMAPServer(empty_fetch=True) as server:
        adapter = loopback_adapter_for(server.port)
        try:
            with pytest.raises(RuntimeError, match="list_messages"):
                await adapter.list_messages(folder="INBOX", limit=10, unread_only=False)
        finally:
            await adapter.disconnect()


async def test_a_listing_the_server_answers_normally_still_returns_rows() -> None:
    """The empty-list path must stay reachable: OK with nothing is not failure."""

    with ScriptedIMAPServer() as server:
        adapter = loopback_adapter_for(server.port)
        try:
            rows, _not_listed = await adapter.list_messages(
                folder="INBOX", limit=10, unread_only=False
            )
        finally:
            await adapter.disconnect()

    assert len(rows) == 1
    assert rows[0].sender.address == "sender@example.test"


_NO_FROM_MESSAGE = b"To: agent@example.test\r\nSubject: anonymous\r\n\r\nbody\r\n"


class _Watched:
    """The events the real watch loop has delivered so far, awaitable by count."""

    def __init__(self) -> None:
        self.events: list[EmailEvent] = []
        self._arrived = asyncio.Condition()

    async def record(self, event: EmailEvent) -> None:
        async with self._arrived:
            self.events.append(event)
            self._arrived.notify_all()

    async def at_least(self, count: int) -> list[EmailEvent]:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async with self._arrived:
                await self._arrived.wait_for(lambda: len(self.events) >= count)
        return list(self.events)


@contextlib.asynccontextmanager
async def _watching(adapter: StandardEmailAdapter) -> AsyncIterator[_Watched]:
    """Run the real watch loop for the duration of the block.

    The scripted server answers every IDLE immediately, so the loop polls
    continuously; that is what makes "was this UID asked for again" observable.
    """

    watched = _Watched()
    stream = adapter.events()

    async def drain() -> None:
        async for event in stream:
            await watched.record(event)
            await adapter.acknowledge(event)

    task = asyncio.create_task(drain())
    try:
        yield watched
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await stream.aclose()


async def test_a_watched_message_reaches_the_event_stream() -> None:
    """The happy path must stay reachable, or the rest proves nothing."""

    with ScriptedSMTPServer() as smtp, ScriptedIMAPServer() as server:
        adapter = loopback_adapter_for(
            server.port, smtp_port=smtp.port, watch_folders=("INBOX",)
        )
        await adapter.connect()
        try:
            async with _watching(adapter) as watched:
                events = await watched.at_least(1)
        finally:
            await adapter.disconnect()

    assert events
    assert events[0].sender.address == "sender@example.test"
    assert events[0].folder == "INBOX"
    assert server.seen_uids == frozenset()


@pytest.mark.parametrize("capabilities", ((), ("IDLE",)))
async def test_existing_mail_is_reconciled_before_a_quiet_idle(
    capabilities: tuple[str, ...],
) -> None:
    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(idle_silent=True, capabilities=capabilities) as server,
    ):
        adapter = loopback_adapter_for(
            server.port, smtp_port=smtp.port, watch_folders=("INBOX",)
        )
        await adapter.connect()
        stream = adapter.events()
        first = asyncio.create_task(anext(stream))
        try:
            await server.until(
                lambda: bool(server.fetched_uids or server.commands_named("IDLE")),
                what="initial reconciliation or IDLE",
            )
            assert server.fetched_uids == [UID]
            event = await first
            assert event.imap_uid == UID
        finally:
            first.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await first
            await stream.aclose()
            await adapter.disconnect()


async def test_a_later_fetch_disconnect_preserves_the_first_mail() -> None:
    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(
            unseen_uids=("7", "8"), disconnect_fetch_once=frozenset({8})
        ) as server,
    ):
        adapter = loopback_adapter_for(
            server.port, smtp_port=smtp.port, watch_folders=("INBOX",)
        )
        await adapter.connect()
        try:
            async with _watching(adapter) as watched:
                events = await watched.at_least(1)
                assert events[0].imap_uid == "7"
        finally:
            await adapter.disconnect()


@pytest.mark.parametrize(
    ("initial", "after_login", "send_id"),
    [
        (("ID",), None, True),
        ((), ("ID",), True),
        (("ID",), (), False),
        ((), None, False),
    ],
)
async def test_imap_identifies_itself_only_when_the_server_advertises_id(
    initial: tuple[str, ...],
    after_login: tuple[str, ...] | None,
    send_id: bool,
) -> None:
    with ScriptedIMAPServer(
        capabilities=initial, authenticated_capabilities=after_login
    ) as server:
        adapter = loopback_adapter_for(server.port, watch_folders=())
        try:
            await adapter.list_messages(folder="INBOX", limit=5, unread_only=False)
        finally:
            await adapter.disconnect()
        commands = [command.name for command in server.commands]
        identification = server.commands_named("ID")
        if send_id:
            (request,) = identification
            package_version = version("perdura")
            assert request.line.split(" ", 1)[1] == (
                f'ID ("name" "Perdura" "version" "{package_version}")'
            )
            assert (
                commands.index("LOGIN")
                < commands.index("ID")
                < commands.index("SELECT")
            )
        else:
            assert identification == []


async def test_move_is_uid_scoped_and_never_expunges_other_mail() -> None:
    with ScriptedIMAPServer() as server:
        adapter = loopback_adapter_for(server.port, watch_folders=())
        try:
            await adapter.move(folder="INBOX", imap_uid=UID, target_folder="Archive")
        finally:
            await adapter.disconnect()
        assert server.moved_uids == [int(UID)]
        assert {command.name for command in server.commands} == {
            "CAPABILITY",
            "LOGIN",
            "SELECT",
            "MOVE",
            "LOGOUT",
        }


async def test_move_without_server_capability_refuses_before_mutation() -> None:
    with ScriptedIMAPServer(capabilities=()) as server:
        adapter = loopback_adapter_for(server.port, watch_folders=())
        try:
            with pytest.raises(RuntimeError, match="MOVE"):
                await adapter.move(
                    folder="INBOX", imap_uid=UID, target_folder="Archive"
                )
        finally:
            await adapter.disconnect()
        assert server.moved_uids == []


async def test_a_dead_folder_worker_ends_its_public_stream() -> None:
    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(
            disconnect_fetch_once=frozenset({int(UID)}), refuse_reconnect=True
        ) as server,
    ):
        adapter = loopback_adapter_for(
            server.port, smtp_port=smtp.port, watch_folders=("INBOX",)
        )
        await adapter.connect()
        stream = adapter.events()
        first = asyncio.create_task(anext(stream))
        try:
            await server.until(
                lambda: len(server.commands_named("LOGIN")) >= 2,
                what="refused reconnect",
            )
            completed, _ = await asyncio.wait(
                {first}, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            assert completed == {first}
            with pytest.raises(imaplib.IMAP4.error):
                await first
        finally:
            first.cancel()
            with contextlib.suppress(BaseException):
                await first
            with contextlib.suppress(imaplib.IMAP4.error):
                await stream.aclose()
            await adapter.disconnect()


@pytest.mark.parametrize("failure", ("store", "unbound"))
async def test_mail_ingress_retries_an_unaccepted_uid_before_the_next_one(
    failure: str,
    tmp_path: Path,
) -> None:
    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(unseen_uids=("7", "8")) as server,
    ):
        acquisition = _MailAcquisition(
            tmp_path, smtp_port=smtp.port, imap_port=server.port
        )

        class Inbound:
            def __init__(self) -> None:
                self.attempts: list[str] = []
                self.accepted = asyncio.Event()
                self.unbound = asyncio.Event()

            async def deliver(
                self, *, connection_id: str, connection_name: str, event: EmailEvent
            ) -> bool:
                self.attempts.append(event.imap_uid)
                if len(self.attempts) == 1:
                    if failure == "unbound":
                        self.unbound.set()
                        return False
                    raise OSError("temporarily unavailable canonical store")
                self.accepted.set()
                return True

        inbound = Inbound()
        port = StandardEmailOperationPort(
            _mail_factory(), inbound=inbound, retained_transport=acquisition.retained
        )
        config = acquisition.config
        context = EmailOperationContext(
            config=config,
            owner=IMProfileOwner.instance(),
            execution=_EMAIL_EXECUTION_OWNER_FOR_WATCH,
        )
        try:
            result = await port.connect(
                "shared",
                context,
                acquisition_id=OperationId("mail-ingress-connect"),
                transport=await acquisition.materialize(),
            )
            if failure == "unbound":
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await inbound.unbound.wait()
                await port.binding_changed(result.connection)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await inbound.accepted.wait()
            assert inbound.attempts[:2] == ["7", "7"]
        finally:
            await port.aclose()


_EMAIL_EXECUTION_OWNER_FOR_WATCH = EmailExecutionOwner(
    context_id=ContextId("watch-context"), run_id=RunId("watch-run")
)


async def test_a_watched_literal_over_the_ingress_budget_is_an_explicit_failure() -> (
    None
):
    # The watch asks for a bounded header; this server sends all of it.
    oversized = (
        b"From: sender@example.test\r\nSubject: oversized\r\nX-Padding: "
        + b"x" * (MAX_INGRESS_BYTES + 1)
        + b"\r\n\r\nbody\r\n"
    )
    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(message_for={UID: oversized}, ignore_partial=True) as server,
    ):
        adapter = loopback_adapter_for(
            server.port, smtp_port=smtp.port, watch_folders=("INBOX",)
        )
        await adapter.connect()
        stream = adapter.events()
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                with pytest.raises(ValueError, match="budget"):
                    await anext(stream)
        finally:
            await stream.aclose()
            await adapter.disconnect()


async def test_a_mail_that_cannot_be_taken_in_is_handed_on_as_refused() -> None:
    mails = {
        "7": b"Subject: No sender\r\n\r\nbody\r\n",
        "8": b"From: MAILER-DAEMON\r\nSubject: Undelivered\r\n\r\nbody\r\n",
        "9": b"From: person@example.test\r\nSubject: Odd parts\r\n\r\nbody\r\n",
        "10": b"From: person@example.test\r\nSubject: Good\r\n\r\nbody\r\n",
    }
    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(
            unseen_uids=tuple(mails),
            message_for=mails,
            unreadable_structure_uids=frozenset({9}),
        ) as server,
    ):
        adapter = loopback_adapter_for(
            server.port, smtp_port=smtp.port, watch_folders=("INBOX",)
        )
        await adapter.connect()
        stream = adapter.events()
        read: list[EmailEvent] = []
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                for _mail in mails:
                    read.append(await anext(stream))
                    await adapter.acknowledge(read[-1])
        finally:
            await stream.aclose()
            await adapter.disconnect()
        assert not server.commands_named("STORE")
    *refused, good = read
    assert (good.subject, good.refusal) == ("Good", "")
    assert [
        (mail.imap_uid, mail.raw_headers.get("From", ""), mail.subject)
        for mail in refused
        if mail.refusal
    ] == [
        ("7", "", "No sender"),
        ("8", "MAILER-DAEMON", "Undelivered"),
        ("9", "person@example.test", "Odd parts"),
    ]


async def test_a_new_mailbox_generation_restarts_the_uid_watermark() -> None:
    with ScriptedSMTPServer() as smtp, ScriptedIMAPServer() as server:
        adapter = loopback_adapter_for(
            server.port, smtp_port=smtp.port, watch_folders=("INBOX",)
        )
        await adapter.connect()
        stream = adapter.events()
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                first = await anext(stream)
                server.uidvalidity = 2
                await adapter.acknowledge(first)
                second = await anext(stream)
                assert (first.imap_uid, first.uidvalidity) == (UID, "1")
                assert (second.imap_uid, second.uidvalidity) == (UID, "2")
        finally:
            await stream.aclose()
            await adapter.disconnect()


async def test_an_uncertain_uid_move_is_never_replayed() -> None:
    with ScriptedIMAPServer(disconnect_move=True) as server:
        adapter = loopback_adapter_for(server.port, watch_folders=())
        try:
            with pytest.raises(imaplib.IMAP4.abort):
                await adapter.move(
                    folder="INBOX", imap_uid=UID, target_folder="Archive"
                )
            assert server.moved_uids == [int(UID)]
        finally:
            await adapter.disconnect()


async def test_connect_cancellation_does_not_block_another_mail_account() -> None:
    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer() as stalled,
        ScriptedIMAPServer() as independent,
    ):
        stalled.stall_commands = frozenset({"LOGIN"})
        adapter = loopback_adapter_for(
            stalled.port, smtp_port=smtp.port, watch_folders=("INBOX",)
        )
        other = loopback_adapter_for(independent.port, watch_folders=())
        connecting = asyncio.create_task(adapter.connect())
        progressed = threading.Event()
        observed: list[bool] = []

        def rescue() -> None:
            observed.append(progressed.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS))
            stalled.release_stall()

        try:
            await stalled.until(
                lambda: bool(stalled.commands_named("LOGIN")), what="held LOGIN"
            )
            watchdog = threading.Thread(target=rescue)
            watchdog.start()
            connecting.cancel()
            folders = await other.list_folders()
            progressed.set()
            with pytest.raises(asyncio.CancelledError):
                await connecting
            await anyio.to_thread.run_sync(watchdog.join)
            assert folders == list(FOLDERS)
            assert observed == [True]
        finally:
            progressed.set()
            stalled.release_stall()
            connecting.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await connecting
            await adapter.disconnect()
            await other.disconnect()


async def test_a_message_that_could_not_be_fetched_keeps_its_place() -> None:
    """Advancing past an unfetched UID puts it under the water line forever."""

    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(
            unseen_uids=("7", "8"),
            refuse_fetch_of=frozenset({"7"}),
        ) as server,
    ):
        adapter = loopback_adapter_for(
            server.port, smtp_port=smtp.port, watch_folders=("INBOX",)
        )
        await adapter.connect()
        try:
            async with _watching(adapter) as watched:
                await server.until(
                    lambda: server.fetched_uids.count("7") >= 2,
                    what="the refused UID fetched a second time",
                )
                events = list(watched.events)
        finally:
            await adapter.disconnect()

    assert events == []
    assert server.fetched_uids.count("7") >= 2


@pytest.mark.parametrize("security", (EmailSecurity.TLS, EmailSecurity.STARTTLS))
async def test_a_mailbox_validates_against_the_ca_its_profile_carries(
    tmp_path: Path, security: EmailSecurity
) -> None:
    """The trust anchor an operator configured is the one this connection uses.

    Nothing else on this host trusts it, so a successful handshake can only mean
    the configured anchor reached the connection.
    """

    material = issue_loopback_mail_tls(tmp_path)
    server_context = material.server_context()
    implicit = server_context if security is EmailSecurity.TLS else None
    upgrade = server_context if security is EmailSecurity.STARTTLS else None

    with ScriptedIMAPServer(implicit_tls=implicit, starttls=upgrade) as server:
        adapter = loopback_adapter_for(
            server.port,
            imap_security=security,
            ca_cert_path=str(material.ca_cert_path),
        )
        try:
            folders = await adapter.list_folders()
        finally:
            await adapter.disconnect()

    assert tuple(folders) == FOLDERS


@pytest.mark.parametrize("security", (EmailSecurity.TLS, EmailSecurity.STARTTLS))
async def test_a_mailbox_without_that_ca_is_refused(
    tmp_path: Path, security: EmailSecurity
) -> None:
    """The public bundle is not this connection's anchor and must not stand in."""

    material = issue_loopback_mail_tls(tmp_path)
    server_context = material.server_context()
    implicit = server_context if security is EmailSecurity.TLS else None
    upgrade = server_context if security is EmailSecurity.STARTTLS else None

    with ScriptedIMAPServer(implicit_tls=implicit, starttls=upgrade) as server:
        adapter = loopback_adapter_for(server.port, imap_security=security)
        try:
            with pytest.raises(ssl.SSLCertVerificationError):
                await adapter.list_folders()
        finally:
            await adapter.disconnect()


async def test_an_idle_wait_the_policy_bounds_keeps_its_connection() -> None:
    """A quiet mailbox must refresh IDLE, not lose the connection it idled on.

    The shared transfer policy bounds the IDLE read; DONE is sent on that same
    connection right afterwards, and the next arrival must reach the watch loop
    without the mailbox having reconnected.
    """

    bounded = NetworkStreamPolicy(
        connect_timeout_seconds=5.0,
        idle_timeout_seconds=0.5,
        header_bytes=256 * 1024,
        queue_depth=8,
    )
    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(idle_silent=True) as server,
    ):
        adapter = loopback_adapter_for(
            server.port,
            smtp_port=smtp.port,
            watch_folders=("INBOX",),
            policy=bounded,
        )
        await adapter.connect()
        connections_after_connect = server.accepted_connections
        try:
            idles_before = len(server.commands_named("IDLE"))
            async with _watching(adapter) as watched:
                # Two idle windows with nothing to report, each bounded by the
                # policy and refreshed on the same connection, then one arrival.
                await server.until(
                    lambda: len(server.commands_named("IDLE")) >= idles_before + 3,
                    what="two quiet IDLE windows refreshed",
                )
                server.idle_silent = False
                events = await watched.at_least(1)
        finally:
            await adapter.disconnect()

    assert [event.imap_uid for event in events] == [UID]
    assert server.accepted_connections == connections_after_connect


async def test_a_message_with_no_sender_is_handed_on_once_and_left_behind() -> None:
    """Retrying an unrepresentable message forever would wedge the folder."""

    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(
            unseen_uids=("7", "8"),
            message_for={"7": _NO_FROM_MESSAGE},
        ) as server,
    ):
        adapter = loopback_adapter_for(
            server.port, smtp_port=smtp.port, watch_folders=("INBOX",)
        )
        await adapter.connect()
        try:
            async with _watching(adapter) as watched:
                events = await watched.at_least(2)
        finally:
            await adapter.disconnect()

    assert [(event.imap_uid, bool(event.refusal)) for event in events] == [
        ("7", True),
        ("8", False),
    ]
    assert server.fetched_uids.count("7") == 1


# ---------------------------------------------------------------------------
# What a connect leaves behind when it does not succeed (SOCKET-001,
# DEADLINE-001). The mail servers are the only honest witnesses of an open
# socket, so each case states the relation between two of their own
# observations -- every connection they accepted is a connection they saw
# closed -- rather than asserting the absence of anything.
# ---------------------------------------------------------------------------

_SHORT_CONNECT = NetworkStreamPolicy(
    connect_timeout_seconds=1.0,
    # Far longer than the deadline on purpose: a cancelled or expired connect
    # that waited for a socket read timeout would take this long.
    idle_timeout_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS * 2,
    header_bytes=256 * 1024,
    queue_depth=8,
)


async def _every_connection_closed(
    *servers: ScriptedIMAPServer | ScriptedSMTPServer,
) -> None:
    # This bound is the assertion: a connection the adapter still held would be
    # closed anyway once `_SHORT_CONNECT`'s idle timeout ended it.
    with anyio.fail_after(_SHORT_CONNECT.idle_timeout_seconds / 2):
        for server in servers:
            await server.until(
                lambda server=server: server.open_connections == 0,
                what=f"every connection to port {server.port} closed",
            )


async def test_a_server_that_never_greets_ends_the_connect_at_its_deadline() -> None:
    """One total bound, not one bound per read: the idle timeout outlasts the test."""

    with (
        ScriptedSMTPServer(hold_greeting=True) as smtp,
        ScriptedIMAPServer(hold_greeting=True) as imap,
    ):
        adapter = loopback_adapter_for(
            imap.port,
            smtp_port=smtp.port,
            watch_folders=("INBOX",),
            policy=_SHORT_CONNECT,
        )
        with (
            anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            pytest.raises(TimeoutError),
        ):
            await adapter.connect()
        assert imap.commands_named("LOGIN") == []
        imap.release_greeting()
        smtp.release_greeting()
        await _every_connection_closed(smtp, imap)


async def test_a_server_that_answers_every_step_slowly_still_ends_at_the_deadline() -> (
    None
):
    """No single read exceeds its own timeout and the attempt still ends."""

    with (
        ScriptedSMTPServer(response_delay=0.4) as smtp,
        ScriptedIMAPServer(response_delay=0.4) as imap,
    ):
        adapter = loopback_adapter_for(
            imap.port,
            smtp_port=smtp.port,
            watch_folders=("INBOX",),
            policy=_SHORT_CONNECT,
        )
        with pytest.raises(TimeoutError):
            await adapter.connect()

        await _every_connection_closed(smtp, imap)


async def test_a_refused_login_closes_the_client_it_was_refused_on() -> None:
    """A wrong password must not leak a connection and a thread per attempt."""

    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(refuse_login=True) as imap,
    ):
        adapter = loopback_adapter_for(
            imap.port, smtp_port=smtp.port, watch_folders=("INBOX",)
        )
        with pytest.raises(imaplib.IMAP4.error):
            await adapter.connect()

        await _every_connection_closed(smtp, imap)


async def test_a_refused_smtp_auth_closes_the_client_it_was_refused_on() -> None:
    with (
        ScriptedSMTPServer(refuse_login=True) as smtp,
        ScriptedIMAPServer() as imap,
    ):
        adapter = loopback_adapter_for(
            imap.port, smtp_port=smtp.port, watch_folders=("INBOX",)
        )
        with pytest.raises(smtplib.SMTPAuthenticationError):
            await adapter.connect()

        await _every_connection_closed(smtp, imap)


@pytest.mark.parametrize("trigger", ("anyio_scope", "native_cancel"))
async def test_a_cancelled_connect_leaves_no_connection_open(trigger: str) -> None:
    """An anyio scope and a native Task cancel must be indistinguishable here."""

    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(hold_greeting=True) as imap,
    ):
        adapter = loopback_adapter_for(
            imap.port,
            smtp_port=smtp.port,
            watch_folders=("INBOX",),
            policy=_SHORT_CONNECT,
        )
        if trigger == "anyio_scope":
            # product-budget: the test holds the connect, so it cannot finish; the scope deadline is under test
            with pytest.raises(TimeoutError), anyio.fail_after(0.3):
                await adapter.connect()
        else:
            connecting = asyncio.create_task(adapter.connect())
            await smtp.until(
                lambda: smtp.accepted_connections >= 1,
                what="the connect reached the SMTP server",
            )
            connecting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await connecting

        imap.release_greeting()
        await _every_connection_closed(smtp, imap)


async def test_a_cancelled_command_unblocks_its_thread_and_keeps_the_account() -> None:
    """A cancelled command returns at once and the next one works on a fresh client."""

    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer() as imap,
    ):
        adapter = loopback_adapter_for(
            imap.port,
            smtp_port=smtp.port,
            watch_folders=("INBOX",),
            policy=_SHORT_CONNECT,
        )
        await adapter.connect()
        try:
            imap.stall_commands = frozenset({"LIST"})
            lists_before = len(imap.commands_named("LIST"))
            stalled = asyncio.create_task(adapter.list_folders())
            # The command, not merely its connection, must be at the server:
            # a cancel that lands while the client is still logging in tests
            # a different window.
            await imap.until(
                lambda: len(imap.commands_named("LIST")) > lists_before,
                what="the stalled LIST reached the server",
            )
            accepted = imap.accepted_connections
            stalled.cancel()
            with (
                anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                pytest.raises(asyncio.CancelledError),
            ):
                await stalled
            imap.stall_commands = frozenset()
            assert tuple(await adapter.list_folders()) == FOLDERS
            assert imap.accepted_connections > accepted
            imap.release_stall()
        finally:
            await adapter.disconnect()


# --- folded from test_email_list_round_trips.py ---

_ATTACHMENT_BYTES = 250_000
_NO_FROM = b"To: agent@example.test\r\nSubject: anonymous\r\n\r\nbody\r\n"


def _message_with_attachment() -> bytes:
    message = EmailMessage()
    message["From"] = "reports@example.test"
    message["To"] = "agent@example.test"
    message["Subject"] = "Nightly report"
    message.set_content("A short text part.")
    message.add_attachment(
        attachment_bytes(_ATTACHMENT_BYTES),
        maintype="application",
        subtype="pdf",
        filename="report.pdf",
    )
    return message.as_bytes()


def _numbered(count: int, *, first: int = 1, step: int = 1) -> dict[int, bytes]:
    return {first + index * step: MESSAGE for index in range(count)}


async def _list(
    server: ScriptedIMAPServer,
    *,
    limit: int,
    unread_only: bool = False,
    folder: str = "INBOX",
) -> list[EmailMessageSummary]:
    adapter = loopback_adapter_for(server.port, watch_folders=())
    try:
        rows, _not_listed = await adapter.list_messages(
            folder=folder, limit=limit, unread_only=unread_only
        )
        return rows
    finally:
        await adapter.disconnect()


def _fetches(server: ScriptedIMAPServer) -> list[ImapCommand]:
    return server.commands_named("FETCH")


def _fetch_items(command: ImapCommand) -> list[str]:
    """The item names a FETCH asked for, section text included."""

    listed = re.fullmatch(r"\S+ UID FETCH \S+ \((.*)\)", command.line)
    assert listed is not None, command.line
    return re.findall(r"[A-Za-z0-9.]+(?:\[[^\]]*\](?:<[\d.]+>)?)?", listed.group(1))


def _fetched_uid_set(command: ImapCommand) -> str:
    return command.line.split()[3]


# -- COST-001, BYTES-001 -----------------------------------------------------


async def test_the_round_trips_of_a_listing_do_not_grow_with_the_page() -> None:
    """Five messages and twenty cost the same commands, and none of them is a body."""

    observed: dict[int, list[ImapCommand]] = {}
    for limit in (5, 20):
        with ScriptedIMAPServer(mailbox=_numbered(60)) as server:
            rows = await _list(server, limit=limit)
            observed[limit] = list(server.commands)
        assert len(rows) == limit

    def kinds(limit: int, name: str) -> int:
        return sum(1 for command in observed[limit] if command.name == name)

    assert kinds(5, "FETCH") == kinds(20, "FETCH")
    assert kinds(20, "FETCH") < 20
    assert kinds(5, "SELECT") == kinds(20, "SELECT") == 1
    assert kinds(5, "SEARCH") == kinds(20, "SEARCH") == 1
    fetched_items = {
        item
        for command in observed[20]
        if command.name == "FETCH"
        for item in _fetch_items(command)
    }
    assert fetched_items <= {
        "UID",
        "FLAGS",
        "BODYSTRUCTURE",
        "BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT DATE MESSAGE-ID)]<0.1048576>",
    }


async def test_a_listing_does_not_transfer_an_attachment() -> None:
    raw = _message_with_attachment()
    with ScriptedIMAPServer(mailbox=dict.fromkeys(range(1, 61), raw)) as server:
        rows = await _list(server, limit=20)
        sent = sum(command.response_bytes for command in server.commands)

    assert len(rows) == 20
    assert all(row.has_attachments for row in rows)
    assert sent < _ATTACHMENT_BYTES


# -- ROW-001 -----------------------------------------------------------------

_ROW_FIELDS = {
    "imap_uid",
    "rfc_message_id",
    "folder",
    "subject",
    "sender",
    "to",
    "cc",
    "received_at",
    "unread",
    "has_attachments",
    "unreadable",
}
_ANN = {"address": "ann@example.test", "name": "Ann Author"}
_BOB = {"address": "bob@example.test", "name": "Bob Reader"}
_CAROL = {"address": "carol@example.test", "name": ""}
_DAN = {"address": "dan@example.test", "name": "Dan Copy"}
_DATE = "2026-03-02T10:15:00+00:00"


def _row(
    uid: int,
    message_id: str,
    subject: str,
    *,
    attachments: bool,
    cc: list[dict[str, str]] | None = None,
    unread: bool = True,
    sender: dict[str, str] = _ANN,
    to: list[dict[str, str]] | None = None,
    received_at: str = _DATE,
) -> dict[str, object]:
    return {
        "imap_uid": str(uid),
        "rfc_message_id": message_id,
        "folder": "INBOX",
        "subject": subject,
        "sender": sender,
        "to": [_BOB, _CAROL] if to is None else to,
        "cc": cc or [],
        "received_at": received_at,
        "unread": unread,
        "has_attachments": attachments,
    }


# The rows the tree before this change returned for the corpus, captured from its
# listing with the excerpt left out. Message 103 is the one already read.
_EXPECTED_ROWS = [
    _row(
        110,
        "",
        "(no subject)",
        attachments=False,
        sender={"address": "sender@example.test", "name": ""},
        to=[{"address": "agent@example.test", "name": ""}],
        received_at="",
    ),
    _row(109, "<corpus-forward@example.test>", "Forwarded message", attachments=True),
    _row(
        108,
        "<corpus-described@example.test>",
        "Description says attachment",
        attachments=False,
    ),
    _row(107, "<corpus-inline@example.test>", "Inline logo", attachments=False),
    _row(
        106,
        "<corpus-attachment-first@example.test>",
        "Attachment first",
        attachments=True,
        to=[{"address": "bob@example.test", "name": ""}],
    ),
    _row(105, "<corpus-cjk@example.test>", "日本語の件名", attachments=False),
    _row(104, "<corpus-html@example.test>", "HTML only", attachments=False),
    _row(
        103,
        "<corpus-qp@example.test>",
        "Café résumé — 会议纪要",
        attachments=True,
        cc=[_DAN],
        unread=False,
    ),
    _row(
        102,
        "<corpus-pdf@example.test>",
        "Report attached",
        attachments=True,
        cc=[_DAN],
    ),
    _row(101, "<corpus-short@example.test>", "Short note", attachments=False),
]


async def test_a_listing_row_is_todays_row_without_the_excerpt() -> None:
    assert len(CORPUS) == len(_EXPECTED_ROWS)
    with ScriptedIMAPServer(mailbox=mailbox_of(), seen=frozenset({103})) as server:
        rows = await _list(server, limit=50)

    dumped = [row.model_dump(mode="json") for row in rows]
    assert dumped == [
        {
            **row,
            "unreadable": (
                []
                if row["received_at"]
                else ["its Date header names what is no date: not a date"]
            ),
        }
        for row in _EXPECTED_ROWS
    ]
    assert all(set(item) == _ROW_FIELDS for item in dumped)


# -- PEEK-001 ----------------------------------------------------------------


async def test_a_listing_leaves_every_flag_as_it_found_it() -> None:
    """A server that reads on RFC822 must see no message read by a listing."""

    with ScriptedIMAPServer(mailbox=_numbered(30)) as server:
        first = await _list(server, limit=20, unread_only=True)
        second = await _list(server, limit=20, unread_only=True)
        read = server.seen_uids

    assert read == frozenset()
    assert first == second
    assert len(first) == 20


# -- PARSE-001 ---------------------------------------------------------------


@pytest.mark.parametrize(
    "switches",
    (
        {"reverse_fetch_replies": True},
        {"reverse_fetch_items": True},
        {"interleave_flag_updates": True},
        {"structure_literals": True},
        {
            "reverse_fetch_replies": True,
            "reverse_fetch_items": True,
            "interleave_flag_updates": True,
            "structure_literals": True,
        },
    ),
    ids=("reverse-replies", "reverse-items", "flag-updates", "literals", "all-at-once"),
)
async def test_replies_are_attributed_by_uid(switches: dict[str, bool]) -> None:
    with ScriptedIMAPServer(mailbox=mailbox_of(), seen=frozenset({103})) as in_order:
        expected = await _list(in_order, limit=50)
    with ScriptedIMAPServer(
        mailbox=mailbox_of(), seen=frozenset({103}), **switches
    ) as awkward:
        rows = await _list(awkward, limit=50)

    assert rows == expected
    assert [row.imap_uid for row in rows] == [
        str(uid) for uid in sorted(mailbox_of(), reverse=True)
    ]


# -- RACE-001 ----------------------------------------------------------------


async def test_a_message_that_vanished_is_omitted() -> None:
    with ScriptedIMAPServer(
        mailbox=_numbered(20), drop_uids=frozenset({5, 12})
    ) as server:
        rows = await _list(server, limit=20)

    assert len(rows) == 18
    assert {row.imap_uid for row in rows} == {str(uid) for uid in range(1, 21)} - {
        "5",
        "12",
    }


async def test_an_answer_carrying_no_message_raises() -> None:
    with ScriptedIMAPServer(mailbox=_numbered(20), empty_fetch=True) as server:
        with pytest.raises(RuntimeError, match=r"list_messages.*'INBOX'"):
            await _list(server, limit=20)


async def test_a_message_with_no_sender_is_listed_as_one() -> None:
    mailbox = {1: MESSAGE, 2: MESSAGE, 3: _NO_FROM, 4: MESSAGE}
    with ScriptedIMAPServer(mailbox=mailbox) as server:
        rows = await _list(server, limit=10)

    assert [row.imap_uid for row in rows] == ["4", "3", "2", "1"]
    assert [row.unreadable for row in rows if row.sender is None] == [
        ("its From header names no sender",)
    ]


async def test_limit_and_unread_only_keep_their_meaning() -> None:
    with ScriptedIMAPServer(mailbox=_numbered(12), seen=frozenset({12, 11})) as server:
        newest_one = await _list(server, limit=0)
        everything = await _list(server, limit=500)
        unread = await _list(server, limit=3, unread_only=True)
        searches = [command.line for command in server.commands_named("SEARCH")]

    assert [row.imap_uid for row in newest_one] == ["12"]
    assert [row.imap_uid for row in everything] == [
        str(uid) for uid in range(12, 0, -1)
    ]
    assert [row.imap_uid for row in unread] == ["10", "9", "8"]
    assert [line.split()[-1] for line in searches] == ["ALL", "ALL", "UNSEEN"]


async def test_an_empty_search_returns_an_empty_list_without_a_fetch() -> None:
    with ScriptedIMAPServer(mailbox={}) as server:
        rows = await _list(server, limit=20)
        fetches = _fetches(server)

    assert rows == []
    assert fetches == []


# -- REFUSAL-001 -------------------------------------------------------------


async def test_a_refused_batched_fetch_raises_and_there_is_no_second_path() -> None:
    with ScriptedIMAPServer(
        mailbox=_numbered(20), refuse_multi_uid_fetch=True
    ) as server:
        with pytest.raises(RuntimeError, match=r"list_messages.*'INBOX'.*NO"):
            await _list(server, limit=20)
        single_uid_fetches = [
            command
            for command in _fetches(server)
            if re.fullmatch(r"\d+", _fetched_uid_set(command))
        ]

    assert single_uid_fetches == []


async def test_a_structure_that_cannot_be_read_is_stated_on_its_mail_alone() -> None:
    with ScriptedIMAPServer(
        mailbox=_numbered(3), unreadable_structure_uids=frozenset({2})
    ) as server:
        rows = await _list(server, limit=3)
        adapter = loopback_adapter_for(server.port, watch_folders=())
        try:
            detail = await adapter.get_message(folder="INBOX", imap_uid="2")
            with pytest.raises(ValueError, match="cannot be read"):
                await adapter.fetch_attachment(
                    folder="INBOX", imap_uid="2", index=0, max_bytes=None
                )
        finally:
            await adapter.disconnect()

    assert [(row.imap_uid, row.has_attachments) for row in rows] == [
        ("3", False),
        ("2", None),
        ("1", False),
    ]
    assert rows[1].model_dump(include={"subject", "sender"}) == rows[0].model_dump(
        include={"subject", "sender"}
    )
    for stated in (rows[1].unreadable, detail.unreadable):
        assert "text and attachments are unknown" in " ".join(stated)


# -- HOSTILE-001 -------------------------------------------------------------

_FROM = b"From: person@example.test\r\n"
# Each a mail that anyone can send, and that no reader of a header may fail on.
_HOSTILE = {
    1: b"From: MAILER-DAEMON\r\nSubject: Bounce\r\n",
    2: _FROM + b"To: nobody\r\nCc: good@example.test\r\nSubject: Bad To\r\n",
    3: _FROM + b"Subject: =?utf-8?q?=3D=3Fbogus=3Fq=3Fx=3F=3D?=\r\n",
    4: _FROM + b"Subject: =?utf-8?q?=3D=3Futf-8=3Fb=3Fa=3F=3D?=\r\n",
    5: _FROM + b"Subject: Far\r\nDate: Fri, 31 Dec 9999 23:59:59 -2300\r\n",
    6: _FROM
    + b"Subject: Big\r\nDate: Mon, 01 Jan 99999999999999999999 00:00:00 +0\r\n",
    7: b"From: " + b"(" * 3000 + b"person@example.test\r\nSubject: Deep\r\n",
    8: b"From: =?utf-7?q?+2AA-?= <person@example.test>\r\nSubject: =?utf-7?q?+2AA-?=\r\n",
    9: _FROM + b"Subject: Charset\r\nContent-Type: text/plain; charset=x-bogus\r\n",
    10: _FROM + b"Subject: Long\r\nX-Padding: " + b"x" * 21 * 1024 * 1024 + b"\r\n",
}
_GOOD_UID = 11
_HOSTILE_MAILBOX = {uid: head + b"\r\nbody\r\n" for uid, head in _HOSTILE.items()} | {
    _GOOD_UID: MESSAGE
}


async def test_a_complete_header_at_the_limit_is_read_in_full() -> None:
    start = _FROM + b"Subject: Complete\r\nX-Trace: "
    end = b"\r\n\r\n"
    raw = start + b"x" * (1024 * 1024 - len(start) - len(end)) + end + b"body"
    with ScriptedIMAPServer(mailbox={1: raw}) as server:
        adapter = loopback_adapter_for(server.port, watch_folders=())
        try:
            detail = await adapter.get_message(folder="INBOX", imap_uid="1")
        finally:
            await adapter.disconnect()
    assert detail.subject == "Complete"
    assert detail.unreadable == ()


async def test_a_long_header_keeps_the_sender_and_the_reply_chain() -> None:
    padding = b"X-Trace: first\r\n" + (b" " + b"x" * 74 + b"\r\n") * 14_000
    raw = (
        padding
        + _FROM
        + b"Subject: Re: Invoice\r\n"
        + b"Message-ID: <second@example.test>\r\n"
        + b"In-Reply-To: <first@example.test>\r\n"
        + b"References: <first@example.test>\r\n\r\nbody\r\n"
    )
    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(unseen_uids=("1",), message_for={"1": raw}) as server,
    ):
        adapter = loopback_adapter_for(
            server.port, smtp_port=smtp.port, watch_folders=("INBOX",)
        )
        await adapter.connect()
        try:
            async with _watching(adapter) as watched:
                (event,) = await watched.at_least(1)
            detail = await adapter.get_message(folder="INBOX", imap_uid="1")
        finally:
            await adapter.disconnect()
    assert not event.refusal
    assert detail.text.strip() == "body"
    for message in (event, detail):
        assert message.sender is not None
        assert message.sender.address == "person@example.test"
        assert message.subject == "Re: Invoice"
        assert message.rfc_message_id == "<second@example.test>"
        assert message.in_reply_to == "<first@example.test>"
        assert message.references == ("<first@example.test>",)
        assert message.unreadable


async def test_a_mail_that_cannot_be_read_in_full_stops_only_itself() -> None:
    with ScriptedIMAPServer(mailbox=_HOSTILE_MAILBOX) as server:
        rows = await _list(server, limit=20)
        adapter = loopback_adapter_for(server.port, watch_folders=())
        try:
            details = {
                uid: await adapter.get_message(folder="INBOX", imap_uid=str(uid))
                for uid in _HOSTILE_MAILBOX
            }
        finally:
            await adapter.disconnect()

    listed = {int(row.imap_uid): row for row in rows}
    assert list(listed) == sorted(_HOSTILE_MAILBOX, reverse=True)
    for row in rows:
        # What an Agent is handed is stored and sent as JSON.
        assert row.model_dump_json()
    for uid, detail in details.items():
        assert detail.model_dump_json()
        assert detail.text.strip() == "body"
        assert (detail.subject, detail.sender) == (
            listed[uid].subject,
            listed[uid].sender,
        )
    assert listed[_GOOD_UID].unreadable == details[_GOOD_UID].unreadable == ()
    assert (listed[1].subject, listed[1].sender) == ("Bounce", None)
    assert "MAILER-DAEMON" in listed[1].unreadable[0]
    assert "nobody" in listed[2].unreadable[0]
    assert [to.address for to in listed[2].cc] == ["good@example.test"]
    assert "bogus" in listed[3].subject
    assert "9999" in listed[5].unreadable[0]
    assert (listed[7].subject, listed[7].sender) == ("Deep", None)
    assert listed[7].unreadable
    assert "x-bogus" in details[9].unreadable[0]
    assert "too long" in details[10].unreadable[0]


async def test_a_watched_folder_goes_on_after_every_mail_it_cannot_read_in_full() -> (
    None
):
    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(
            unseen_uids=tuple(str(uid) for uid in _HOSTILE_MAILBOX),
            message_for={str(uid): mail for uid, mail in _HOSTILE_MAILBOX.items()},
        ) as server,
    ):
        adapter = loopback_adapter_for(
            server.port, smtp_port=smtp.port, watch_folders=("INBOX",)
        )
        await adapter.connect()
        connections = server.accepted_connections
        stream = adapter.events()
        read: dict[int, EmailEvent] = {}
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                for _mail in _HOSTILE_MAILBOX:
                    event = await anext(stream)
                    read[int(event.imap_uid)] = event
                    await adapter.acknowledge(event)
            assert server.accepted_connections == connections
        finally:
            await stream.aclose()
            await adapter.disconnect()

    assert list(read) == sorted(_HOSTILE_MAILBOX)
    assert {uid for uid, event in read.items() if event.refusal} == {1, 7}
    assert "MAILER-DAEMON" in read[1].refusal
    assert "nobody" in read[2].unreadable[0]
    assert all(event.model_dump_json() for event in read.values())


# -- CHUNK-001 ---------------------------------------------------------------


async def test_a_large_page_is_split_into_bounded_commands() -> None:
    with ScriptedIMAPServer(
        mailbox=_numbered(700, first=1001, step=2)
    ) as sparse_server:
        sparse_rows = await _list(sparse_server, limit=700)
        sparse = _fetches(sparse_server)
    with ScriptedIMAPServer(mailbox=_numbered(700, first=1001)) as adjacent_server:
        adjacent_rows = await _list(adjacent_server, limit=700)
        adjacent = _fetches(adjacent_server)

    for lines in (sparse, adjacent):
        assert all(len(command.line) <= 1000 for command in lines)
    assert [row.imap_uid for row in sparse_rows] == [
        str(uid) for uid in range(1001 + 2 * 699, 1000, -2)
    ]
    assert len(adjacent_rows) == 700
    assert len(adjacent) == 1
    assert len(sparse) > len(adjacent)
    first_uids = [int(re.split(r"[:,]", _fetched_uid_set(cmd))[0]) for cmd in sparse]
    assert first_uids == sorted(first_uids)


# -- CLASS-001 ---------------------------------------------------------------

_SHORT_IDLE = NetworkStreamPolicy(
    connect_timeout_seconds=30.0,
    # Far longer than the assertions wait: a cancelled call that waited for the
    # socket's own idle timeout would take this long.
    idle_timeout_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS * 2,
    header_bytes=256 * 1024,
    queue_depth=8,
)


async def test_a_listing_cancelled_mid_fetch_unblocks_and_the_account_keeps_working() -> (
    None
):
    with ScriptedIMAPServer(mailbox=_numbered(20)) as server:
        adapter: StandardEmailAdapter = loopback_adapter_for(
            server.port, watch_folders=(), policy=_SHORT_IDLE
        )
        try:
            server.stall_commands = frozenset({"FETCH"})
            stalled = asyncio.create_task(
                adapter.list_messages(folder="INBOX", limit=20, unread_only=False)
            )
            await server.until(
                lambda: bool(_fetches(server)),
                what="the listing's FETCH reached the server",
            )
            accepted = server.accepted_connections
            stalled.cancel()
            with (
                anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                pytest.raises(asyncio.CancelledError),
            ):
                await stalled
            server.stall_commands = frozenset()
            rows, _not_listed = await adapter.list_messages(
                folder="INBOX", limit=20, unread_only=False
            )
            assert server.accepted_connections > accepted
            server.release_stall()
        finally:
            await adapter.disconnect()

    assert len(rows) == 20


async def test_detail_reads_preserve_flags_and_only_mark_read_changes_them() -> None:
    with ScriptedIMAPServer(mailbox=mailbox_of()) as server:
        adapter = loopback_adapter_for(server.port)
        before = server.seen_uids
        try:
            first = await adapter.get_message(folder="INBOX", imap_uid="102")
            second = await adapter.get_message(folder="INBOX", imap_uid="102")
            assert first == second
            assert first.unread is True
            assert first.attachments
            assert server.seen_uids == before
            await adapter.mark_read(folder="INBOX", imap_uid="102")
            marked = await adapter.get_message(folder="INBOX", imap_uid="102")
            assert marked.unread is False
            assert server.seen_uids == before | {102}
        finally:
            await adapter.disconnect()


async def test_two_runs_of_an_inherited_account_own_distinct_socket_leases(
    tmp_path: Path,
) -> None:
    with ScriptedSMTPServer() as smtp, ScriptedIMAPServer() as imap:
        acquisition = _MailAcquisition(
            tmp_path, smtp_port=smtp.port, imap_port=imap.port
        )
        port = StandardEmailOperationPort(
            _mail_factory(), retained_transport=acquisition.retained
        )
        config = acquisition.config
        contexts = tuple(
            EmailOperationContext(
                config=config,
                owner=IMProfileOwner.instance(),
                execution=EmailExecutionOwner(
                    context_id=ContextId(f"context-{i}"), run_id=RunId(f"run-{i}")
                ),
            )
            for i in range(2)
        )
        try:
            first = await port.connect(
                "shared",
                contexts[0],
                acquisition_id=OperationId("email-acquire"),
                transport=await acquisition.materialize(),
            )
            second = await port.connect(
                "shared",
                contexts[1],
                acquisition_id=OperationId("email-acquire"),
                transport=await acquisition.materialize(),
            )
            assert first.connection.connection_id != second.connection.connection_id
            await port.disconnect(first.connection, contexts[0])
            assert port.holds_connection(second.connection, contexts[1])
            rows = await port.invoke(
                "email.list_folders",
                {"name": "shared"},
                contexts[1],
                connection=second.connection,
            )
            assert rows == list(FOLDERS)
            with pytest.raises(ValueError, match="another profile owner"):
                await port.disconnect(second.connection, contexts[0])
            assert smtp.accepted_connections == 2
        finally:
            await port.aclose()
        assert smtp.closed_connections == smtp.accepted_connections


# -- Readable bodies and lazy attachment parts --------------------------------
#
# A read fetches the structure and the header, then one PEEK of the text and
# HTML sections it returns; a download fetches one attachment section. The
# server is the witness of what was transferred and of the flags it holds.

_READ_ATTACHMENT_BYTES = 300_000


def _whole_message_reading(raw: bytes) -> tuple[str, str, list[tuple[str, str]]]:
    """What a parse of the whole message says: its bodies and its attachments."""

    parsed = email.message_from_bytes(raw, policy=default)
    text = html = ""
    attachments: list[tuple[str, str]] = []
    for part in parsed.walk():
        if part.get_content_disposition() == "attachment":
            attachments.append(
                (str(part.get_filename() or ""), part.get_content_type())
            )
            continue
        if part.get_content_type() == "text/plain" and not text:
            text = str(part.get_content())
        elif part.get_content_type() == "text/html" and not html:
            html = str(part.get_content())
    return text, html, attachments


def _named_attachments() -> bytes:
    message = EmailMessage()
    message["From"] = "Ann Author <ann@example.test>"
    message["To"] = "agent@example.test"
    message["Subject"] = "Quotations"
    message.set_content("Two quotations and a note.\nSecond line.")
    message.add_alternative("<p>Two <b>quotations</b></p>", subtype="html")
    message.add_attachment(
        b"%PDF-1.4 first quotation",
        maintype="application",
        subtype="pdf",
        filename="报价 Délta.pdf",
    )
    message.add_attachment(
        b"%PDF-1.4 second quotation",
        maintype="application",
        subtype="pdf",
        filename="报价 Délta.pdf",
    )
    unnamed = EmailMessage()
    unnamed.set_content(b"raw notes", maintype="application", subtype="octet-stream")
    del unnamed["Content-Disposition"]
    unnamed["Content-Disposition"] = "attachment"
    message.attach(unnamed)
    return message.as_bytes()


def _large_attachment_with_bodies() -> bytes:
    message = EmailMessage()
    message["From"] = "reports@example.test"
    message["To"] = "agent@example.test"
    message["Subject"] = "Large report"
    message.set_content("See the report.")
    message.add_alternative("<p>See the report.</p>", subtype="html")
    message.add_attachment(
        attachment_bytes(_READ_ATTACHMENT_BYTES),
        maintype="application",
        subtype="pdf",
        filename="large.pdf",
    )
    return message.as_bytes()


def _body_items(server: ScriptedIMAPServer) -> list[str]:
    return [
        item
        for command in _fetches(server)
        for item in _fetch_items(command)
        if item.upper().startswith(("BODY[", "BODY.PEEK[", "RFC822"))
    ]


async def test_a_read_transfers_its_bodies_and_no_attachment() -> None:
    with ScriptedIMAPServer(mailbox={1: _large_attachment_with_bodies()}) as server:
        adapter = loopback_adapter_for(server.port, watch_folders=())
        try:
            detail = await adapter.get_message(folder="INBOX", imap_uid="1")
        finally:
            await adapter.disconnect()
        sent = sum(command.response_bytes for command in server.commands)
        items = _body_items(server)
        seen = server.seen_uids

    assert detail.text.strip() == "See the report."
    assert detail.html.strip() == "<p>See the report.</p>"
    (attachment,) = detail.attachments
    assert (attachment.index, attachment.name, attachment.content_type) == (
        0,
        "large.pdf",
        "application/pdf",
    )
    assert attachment.encoded_size_bytes > _READ_ATTACHMENT_BYTES
    assert sent < _READ_ATTACHMENT_BYTES
    assert all(item.upper().startswith("BODY.PEEK[") for item in items)
    assert "BODY.PEEK[]" not in items
    assert seen == frozenset()


async def test_a_watched_arrival_names_its_attachment_and_fetches_none_of_it() -> None:
    """The watch reads what the event says; the content waits for the Agent's read."""

    raw = _large_attachment_with_bodies()
    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(mailbox={1: raw}) as server,
    ):
        adapter = loopback_adapter_for(
            server.port, smtp_port=smtp.port, watch_folders=("INBOX",)
        )
        await adapter.connect()
        try:
            async with _watching(adapter) as watched:
                (event,) = await watched.at_least(1)
            watch_fetches = list(_fetches(server))
            seen_after_watch = server.seen_uids
            detail = await adapter.get_message(folder="INBOX", imap_uid=event.imap_uid)
            part = await adapter.fetch_attachment(
                folder="INBOX", imap_uid=event.imap_uid, index=0, max_bytes=None
            )
        finally:
            await adapter.disconnect()

    watch_items = [item for command in watch_fetches for item in _fetch_items(command)]
    assert watch_fetches
    assert sum(command.response_bytes for command in watch_fetches) < (
        _READ_ATTACHMENT_BYTES
    )
    assert [
        item
        for item in watch_items
        if item.upper().startswith(("BODY[", "BODY.PEEK[", "RFC822"))
    ] == ["RFC822.SIZE", "BODY.PEEK[HEADER]<0.1048576>"] * len(watch_fetches)
    assert seen_after_watch == frozenset()
    assert (event.sender.address, event.subject) == (
        "reports@example.test",
        "Large report",
    )
    assert event.size_bytes == len(raw)
    assert [
        (item.index, item.name, item.content_type) for item in event.attachments
    ] == [(0, "large.pdf", "application/pdf")]
    assert detail.text.strip() == "See the report."
    assert detail.html.strip() == "<p>See the report.</p>"
    assert part.content == attachment_bytes(_READ_ATTACHMENT_BYTES)


def _attachment_only() -> bytes:
    message = EmailMessage()
    message["From"] = "scanner@example.test"
    message["To"] = "agent@example.test"
    message["Subject"] = "Scan"
    message.make_mixed()
    message.add_attachment(
        attachment_bytes(4_000),
        maintype="application",
        subtype="pdf",
        filename="scan.pdf",
    )
    return message.as_bytes()


async def test_a_watched_arrival_without_a_body_is_an_event_like_any_other() -> None:
    with (
        ScriptedSMTPServer() as smtp,
        ScriptedIMAPServer(mailbox={1: _attachment_only()}) as server,
    ):
        adapter = loopback_adapter_for(
            server.port, smtp_port=smtp.port, watch_folders=("INBOX",)
        )
        await adapter.connect()
        try:
            async with _watching(adapter) as watched:
                (event,) = await watched.at_least(1)
            detail = await adapter.get_message(folder="INBOX", imap_uid=event.imap_uid)
            part = await adapter.fetch_attachment(
                folder="INBOX", imap_uid=event.imap_uid, index=0, max_bytes=None
            )
        finally:
            await adapter.disconnect()

    assert [(item.index, item.name) for item in event.attachments] == [(0, "scan.pdf")]
    assert (detail.text, detail.html) == ("", "")
    assert [item.name for item in detail.attachments] == ["scan.pdf"]
    assert part.content == attachment_bytes(4_000)


_READABLE = (
    *CORPUS[:-1],
    ("named attachments", _named_attachments()),
)


@pytest.mark.parametrize(
    "raw", [raw for _, raw in _READABLE], ids=[n for n, _ in _READABLE]
)
async def test_a_read_says_what_a_whole_message_parse_says(raw: bytes) -> None:
    with ScriptedIMAPServer(mailbox={1: raw}) as server:
        adapter = loopback_adapter_for(server.port, watch_folders=())
        try:
            detail = await adapter.get_message(folder="INBOX", imap_uid="1")
        finally:
            await adapter.disconnect()

    text, html, attachments = _whole_message_reading(raw)
    assert (detail.text, detail.html) == (text, html)
    assert [
        (item.name, item.content_type) for item in detail.attachments
    ] == attachments
    assert [item.index for item in detail.attachments] == list(range(len(attachments)))


async def test_a_download_transfers_only_the_selected_part() -> None:
    raw = _named_attachments()
    with ScriptedIMAPServer(mailbox={1: raw}) as server:
        adapter = loopback_adapter_for(server.port, watch_folders=())
        try:
            second = await adapter.fetch_attachment(
                folder="INBOX", imap_uid="1", index=1, max_bytes=None
            )
            unnamed = await adapter.fetch_attachment(
                folder="INBOX", imap_uid="1", index=2, max_bytes=100
            )
        finally:
            await adapter.disconnect()
        items = _body_items(server)
        seen = server.seen_uids

    assert (second.index, second.name, second.content) == (
        1,
        "报价 Délta.pdf",
        b"%PDF-1.4 second quotation",
    )
    assert (unnamed.name, unnamed.content) == ("", b"raw notes")
    sections = [item for item in items if item != "BODY.PEEK[HEADER]<0.1048576>"]
    assert sections == ["BODY.PEEK[3]", "BODY.PEEK[4]"]
    assert seen == frozenset()


async def test_a_nested_attachment_downloads_from_its_own_section() -> None:
    raw = dict(CORPUS)["embedded message with attachment"]
    with ScriptedIMAPServer(mailbox={1: raw}) as server:
        adapter = loopback_adapter_for(server.port, watch_folders=())
        try:
            part = await adapter.fetch_attachment(
                folder="INBOX", imap_uid="1", index=0, max_bytes=None
            )
        finally:
            await adapter.disconnect()

    assert (part.name, part.content) == ("inner.pdf", attachment_bytes(1_000))


async def test_a_download_refuses_a_bad_index_a_missing_uid_and_an_oversize_part() -> (
    None
):
    with ScriptedIMAPServer(mailbox={1: _large_attachment_with_bodies()}) as server:
        adapter = loopback_adapter_for(server.port, watch_folders=())
        try:
            with pytest.raises(ValueError, match="index"):
                await adapter.fetch_attachment(
                    folder="INBOX", imap_uid="1", index=1, max_bytes=None
                )
            with pytest.raises(KeyError):
                await adapter.fetch_attachment(
                    folder="INBOX", imap_uid="9", index=0, max_bytes=None
                )
            with pytest.raises(ValueError, match="max_bytes"):
                await adapter.fetch_attachment(
                    folder="INBOX", imap_uid="1", index=0, max_bytes=1_000
                )
            # Still usable: the refusals took no section and kept the account.
            whole = await adapter.fetch_attachment(
                folder="INBOX", imap_uid="1", index=0, max_bytes=None
            )
        finally:
            await adapter.disconnect()
        sections = [
            item
            for item in _body_items(server)
            if item != "BODY.PEEK[HEADER]<0.1048576>"
        ]

    assert whole.content == attachment_bytes(_READ_ATTACHMENT_BYTES)
    assert sections == ["BODY.PEEK[2]"]


async def test_a_part_over_the_ingress_budget_is_refused() -> None:
    message = EmailMessage()
    message["From"] = "reports@example.test"
    message["Subject"] = "Too large"
    message.set_content("Body.")
    message.add_attachment(
        b"x" * MAX_INGRESS_BYTES,
        maintype="application",
        subtype="octet-stream",
        filename="huge.bin",
    )
    with ScriptedIMAPServer(mailbox={1: message.as_bytes()}) as server:
        adapter = loopback_adapter_for(server.port, watch_folders=())
        try:
            with pytest.raises(ValueError, match="budget"):
                await adapter.fetch_attachment(
                    folder="INBOX", imap_uid="1", index=0, max_bytes=None
                )
        finally:
            await adapter.disconnect()
