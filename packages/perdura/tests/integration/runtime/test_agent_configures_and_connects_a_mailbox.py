"""The complete Agent sequence, against a live mailbox, in one chain.

The neighbouring `test_agent_configured_mailbox` starts from a committed
configuration and proves the connection works; the unit coverage in
`tests/unit/app` starts from an Agent call and proves what gets committed.
Neither meets in the middle, and the seam between them is where this defect
lived: a setup path that could not produce a profile the runtime reads, and a
private CA reachable only by replacing the host process's trust store.

So here the Email setup service receives the complete descriptor at the
`comms.email.setup.begin` boundary, the existing profile writer partitions the
credentials, and the connection that follows is a real TLS handshake against
a server this process trusts through one file and nothing else. Also stated:
the reference survives reopen, and an unrelated TLS connection is unaffected
while the mailbox is open, which is the failure that was reported.
"""

from __future__ import annotations

import socket
import ssl
import threading
from functools import partial
from pathlib import Path

import pytest
from helpers.email_transport import configured_email_adapter
from helpers.gateway_plugins import (
    GatewayOnboardingHarness,
    await_gateway_terminal_state,
    build_gateway_onboarding_harness,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_mail_servers import (
    ScriptedIMAPServer,
    ScriptedSMTPServer,
    TlsMaterial,
    create_tls_material,
)
from helpers.stored_secret import stored_secret
from perdura.abi.plugin.email import EmailAddress, EmailOutboundMessage
from perdura.abi.plugin.gateway import (
    IMSetupSessionStartRequest,
    IMSetupSessionState,
    IMSetupSessionStatus,
    IngressQueueConfig,
    QueueBackpressurePolicy,
)
from perdura.abi.plugin.im_profile import resolve_im_profile
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.plugin_host.runtime_config_binding import opaque_secret_names
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.app.secret_reads import with_secrets
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.gateway.email_operation_port import (
    StandardEmailAdapterFactory,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.infra.setup.gateway_sessions import GatewaySetupSessionRegistry
from perdura.plugins.builtin.email.adapter import StandardEmailAdapter

_PROFILE = "main"
_MAILBOX = "agent@meridian.example"
_SUBMITTED_PASSWORD = "typed-by-the-agent"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _setup_start_returns_its_in_flight_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def snapshot(
        registry: GatewaySetupSessionRegistry, session_id: str
    ) -> IMSetupSessionStatus:
        status = registry.get(session_id)
        assert status is not None
        return status

    monkeypatch.setattr(GatewaySetupSessionRegistry, "wait_for_qr", snapshot)


def _queue_config() -> IngressQueueConfig:
    return IngressQueueConfig(
        maxsize=8, backpressure_policy=QueueBackpressurePolicy.BLOCK
    )


class _ConfiguredMailbox:
    """What the Agent's call produced, and the collaborators it used."""

    def __init__(self, harness: GatewayOnboardingHarness) -> None:
        self.harness = harness

    def effective_values(self) -> dict[str, object]:
        """What the production gateway profile resolver reads after setup."""
        return self.harness.plugin_configs.read(
            "email", owner=IMProfileOwner.instance()
        )

    async def resolved_secrets(
        self, backend: SecretOperationBackend | None = None
    ) -> dict[str, str]:
        """What the runtime hands the adapter factory for this profile."""

        snapshot = await self.harness.service.im_profile_snapshot(
            "email", _PROFILE, owner=IMProfileOwner.instance()
        )
        if snapshot is None:
            raise AssertionError("Email setup did not persist the expected profile")
        if backend is None:
            resolved = {
                name: await with_secrets(
                    partial(self.harness.service.resolve_secret_value, name)
                )
                for name in snapshot.secret_refs.values()
            }
            return {
                name: value for name, value in resolved.items() if value is not None
            }
        bindings = self.harness.actor.read_state().settings.secret_bindings
        values: dict[str, str] = {}
        for name in snapshot.secret_refs.values():
            binding = next(
                (item for item in bindings if str(item.name) == name),
                None,
            )
            if binding is None:
                raise AssertionError(f"Email secret binding is absent: name={name!r}")
            value = await stored_secret(
                backend,
                SecretBindingKey(
                    owner_kind=SecretBindingOwnerKind.INSTANCE,
                    owner_id="local",
                    name=name,
                ),
                binding.revision,
            )
            if value is None:
                raise AssertionError(f"Email secret value is absent: name={name!r}")
            values[name] = value
        return values


async def _agent_configures_a_mailbox(
    imap: ScriptedIMAPServer, smtp: ScriptedSMTPServer, tls: TlsMaterial, tmp_path: Path
) -> _ConfiguredMailbox:
    """Drive the public Email setup persistence boundary with credentials inline."""

    harness = build_gateway_onboarding_harness(tmp_path)
    status = await harness.service.start_gateway_session(
        IMSetupSessionStartRequest(
            platform="email",
            name=_PROFILE,
            owner=IMProfileOwner.instance(),
            fields={
                "email_address": _MAILBOX,
                "username": _MAILBOX,
                "password": _SUBMITTED_PASSWORD,
                "imap_host": "127.0.0.1",
                "imap_port": str(imap.port),
                "imap_security": "tls",
                "smtp_host": "127.0.0.1",
                "smtp_port": str(smtp.port),
                "smtp_security": "starttls",
                "ca_cert_path": str(tls.ca_cert_path),
            },
        )
    )
    terminal = await await_gateway_terminal_state(harness.service, status.session_id)
    assert terminal.state is IMSetupSessionState.COMPLETED
    return _ConfiguredMailbox(harness)


@pytest.mark.anyio
async def test_the_agent_configures_then_connects_then_sends(tmp_path: Path) -> None:
    """One chain: the Agent's own call ends in a message the server received."""

    tls = create_tls_material(tmp_path / "mail", "127.0.0.1")
    context = tls.server_context()
    with (
        ScriptedIMAPServer(
            implicit_tls=context, folders=("INBOX", "Sent"), mailbox={}
        ) as imap,
        ScriptedSMTPServer(starttls=context) as smtp,
    ):
        configured = await _agent_configures_a_mailbox(imap, smtp, tls, tmp_path)

        profile = resolve_im_profile(
            configured.effective_values(),
            _PROFILE,
            platform="email",
            context="email.connect",
        )
        factory = StandardEmailAdapterFactory(
            adapter_constructor=lambda: StandardEmailAdapter,
            egress=host_configured_egress,
            queue_config=_queue_config(),
        )
        adapter, secret_refs = await configured_email_adapter(
            factory,
            profile=profile,
            secrets=await configured.resolved_secrets(),
            root=tmp_path / "capture",
        )
        assert secret_refs, "the profile must name its credentials by reference"

        await adapter.connect()
        try:
            assert await adapter.list_folders() == ["INBOX", "Sent"]
            await adapter.send(
                EmailOutboundMessage(
                    to=(EmailAddress(address="vendor@example.test"),),
                    subject="[OBL-0001] revision accepted",
                    text="Confirmed.",
                )
            )
        finally:
            await adapter.disconnect()

    sent = smtp.accepted_messages
    assert [item.subject for item in sent] == ["[OBL-0001] revision accepted"]


@pytest.mark.anyio
async def test_the_committed_message_carries_a_reference_not_the_value(
    tmp_path: Path,
) -> None:
    tls = create_tls_material(tmp_path / "mail", "127.0.0.1")
    context = tls.server_context()
    with (
        ScriptedIMAPServer(
            implicit_tls=context, folders=("INBOX", "Sent"), mailbox={}
        ) as imap,
        ScriptedSMTPServer(starttls=context) as smtp,
    ):
        configured = await _agent_configures_a_mailbox(imap, smtp, tls, tmp_path)

        assert _SUBMITTED_PASSWORD not in str(configured.effective_values())

        stored = await configured.resolved_secrets()
        assert _SUBMITTED_PASSWORD in stored.values()


@pytest.mark.anyio
async def test_the_reference_survives_a_reopen(tmp_path: Path) -> None:
    """A restart resolves the same configuration from durable state alone.

    The committed profile and the secret store are what outlive the process, so
    a second store opened over the same files has to answer identically. If the
    value had been committed instead of referenced, this is where it would show.
    """

    tls = create_tls_material(tmp_path / "mail", "127.0.0.1")
    context = tls.server_context()
    with (
        ScriptedIMAPServer(
            implicit_tls=context, folders=("INBOX", "Sent"), mailbox={}
        ) as imap,
        ScriptedSMTPServer(starttls=context) as smtp,
    ):
        configured = await _agent_configures_a_mailbox(imap, smtp, tls, tmp_path)
        values = configured.effective_values()
        names = opaque_secret_names(values)
        assert names, "the reopened configuration must still name its secrets"

        reopened = SecretOperationBackend(
            LocalSecretBackend(tmp_path / ".perdura" / "setup-secrets.json"),
        )
        resolved = await configured.resolved_secrets(reopened)

        assert _SUBMITTED_PASSWORD in resolved.values()
        profile = resolve_im_profile(
            values, _PROFILE, platform="email", context="reopen"
        )
        factory = StandardEmailAdapterFactory(
            adapter_constructor=lambda: StandardEmailAdapter,
            egress=host_configured_egress,
            queue_config=_queue_config(),
        )
        adapter, _refs = await configured_email_adapter(
            factory, profile=profile, secrets=resolved, root=tmp_path / "capture"
        )
        await adapter.connect()
        await adapter.disconnect()


@pytest.mark.anyio
async def test_an_unrelated_tls_connection_is_unaffected(tmp_path: Path) -> None:
    """The reported failure, stated directly.

    Pointing the process at the mail CA made every other outbound TLS call fail
    to verify. A second server standing in for one -- its own CA, its own
    context, no relation to the mailbox -- must keep working while the mailbox
    is connected, and the mail CA must not be what makes it work.
    """

    other = create_tls_material(tmp_path / "other-service", "127.0.0.1")
    other_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    other_context.load_cert_chain(other.server_cert_path, other.server_key_path)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    other_port = listener.getsockname()[1]

    def _serve(attempts: int) -> None:
        """Answer `attempts` handshakes; a client that refuses us is expected."""

        for _ in range(attempts):
            connection, _address = listener.accept()
            try:
                with other_context.wrap_socket(connection, server_side=True) as tls:
                    tls.recv(16)
            except (ssl.SSLError, OSError):
                connection.close()

    tls = create_tls_material(tmp_path / "mail", "127.0.0.1")
    context = tls.server_context()
    with (
        ScriptedIMAPServer(
            implicit_tls=context, folders=("INBOX", "Sent"), mailbox={}
        ) as imap,
        ScriptedSMTPServer(starttls=context) as smtp,
    ):
        configured = await _agent_configures_a_mailbox(imap, smtp, tls, tmp_path)
        profile = resolve_im_profile(
            configured.effective_values(),
            _PROFILE,
            platform="email",
            context="email.connect",
        )
        factory = StandardEmailAdapterFactory(
            adapter_constructor=lambda: StandardEmailAdapter,
            egress=host_configured_egress,
            queue_config=_queue_config(),
        )
        adapter, _refs = await configured_email_adapter(
            factory,
            profile=profile,
            secrets=await configured.resolved_secrets(),
            root=tmp_path / "capture",
        )

        await adapter.connect()
        try:
            acceptor = threading.Thread(target=_serve, args=(2,), daemon=True)
            acceptor.start()

            # Verifies against its own CA, while the mailbox is open.
            client_context = ssl.create_default_context(cafile=str(other.ca_cert_path))
            with socket.create_connection(
                ("127.0.0.1", other_port), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            ) as raw:
                with client_context.wrap_socket(
                    raw, server_hostname="127.0.0.1"
                ) as other_connection:
                    other_connection.send(b"ping")

            # And the mail CA is not what let it through.
            mail_only = ssl.create_default_context(cafile=str(tls.ca_cert_path))
            with pytest.raises(ssl.SSLError):
                with socket.create_connection(
                    ("127.0.0.1", other_port),
                    timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                ) as raw:
                    mail_only.wrap_socket(raw, server_hostname="127.0.0.1")
            acceptor.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        finally:
            await adapter.disconnect()
            listener.close()
