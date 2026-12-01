"""Context-owned IM configuration reaches a live mailbox adapter.

The configuration merge is the production Instance/Context resolver. The
transport checks exercise the real adapter against a local TLS mail server;
their assertions cover resolved credentials, per-connection trust, and the
message received by the server.
"""

from __future__ import annotations

import socket
import ssl
from pathlib import Path

import pytest
from helpers.email_transport import configured_email_adapter
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_mail_servers import (
    ScriptedIMAPServer,
    ScriptedSMTPServer,
    TlsMaterial,
    create_tls_material,
)
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.plugin.configuration import PluginConfigInheritanceUnit
from perdura.abi.plugin.email import EmailAddress, EmailOutboundMessage
from perdura.abi.plugin.gateway import (
    IngressQueueConfig,
    QueueBackpressurePolicy,
)
from perdura.abi.plugin.im_profile import resolve_im_profile
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import PermissionDeniedError
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.app.plugin_host.runtime_config_binding import opaque_secret_names
from perdura.infra.runtime.gateway.email_operation_port import (
    StandardEmailAdapterFactory,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.plugin_configuration import (
    PluginConfigurationLayer,
    ValidatedPluginConfig,
    resolve_plugin_configuration,
)
from perdura.plugins.builtin.email.adapter import StandardEmailAdapter
from perdura.primitive.identities import PluginContentDigest

_USERNAME_REF = "mail-username"
_PASSWORD_REF = "mail-password"  # pragma: allowlist secret
_MAILBOX = "agent@meridian.example"
_GATEWAY_UNITS = (
    PluginConfigInheritanceUnit(field_name="profiles", identity_key="name"),
)


def _committed(marker: str, values: JsonObject) -> ValidatedPluginConfig:
    return ValidatedPluginConfig(
        content_digest=PluginContentDigest(marker * 64),
        values=values,
    )


def _context_profile(
    imap: ScriptedIMAPServer, smtp: ScriptedSMTPServer, tls: TlsMaterial
) -> JsonObject:
    return {
        "profiles": [
            {
                "enabled": True,
                "name": "main",
                "fields": {
                    "email_address": _MAILBOX,
                    "imap_host": "127.0.0.1",
                    "imap_port": str(imap.port),
                    "imap_security": "tls",
                    "smtp_host": "127.0.0.1",
                    "smtp_port": str(smtp.port),
                    "smtp_security": "starttls",
                    "ca_cert_path": str(tls.ca_cert_path),
                },
                "secret_refs": {
                    "username": OpaqueSecretRef(name=_USERNAME_REF).model_dump(
                        mode="json"
                    ),
                    "password": OpaqueSecretRef(name=_PASSWORD_REF).model_dump(
                        mode="json"
                    ),
                },
            }
        ]
    }


def _resolved_secrets() -> dict[str, str]:
    """The owner-scoped resolver's values for this test profile."""

    return {
        _USERNAME_REF: _MAILBOX,
        _PASSWORD_REF: "fixture-only",  # pragma: allowlist secret
    }


def _adapter_factory() -> StandardEmailAdapterFactory:
    return StandardEmailAdapterFactory(
        adapter_constructor=lambda: StandardEmailAdapter,
        egress=host_configured_egress,
        queue_config=IngressQueueConfig(
            maxsize=8,
            backpressure_policy=QueueBackpressurePolicy.BLOCK,
        ),
    )


def _effective_context_values(
    instance_values: JsonObject, context_values: JsonObject
) -> JsonObject:
    effective = resolve_plugin_configuration(
        (
            PluginConfigurationLayer(
                origin=OwnerScopeKind.INSTANCE,
                config=_committed("a", instance_values),
            ),
            PluginConfigurationLayer(
                origin=OwnerScopeKind.CONTEXT,
                config=_committed("c", context_values),
            ),
        ),
        inheritance_units=_GATEWAY_UNITS,
    ).config
    assert effective is not None
    return validate_json_object_projection(
        effective.values, location="effective mailbox configuration"
    )


@pytest.mark.anyio
async def test_context_profile_connects_with_its_own_trust_anchor(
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
        effective = _effective_context_values(
            {"profiles": []}, _context_profile(imap, smtp, tls)
        )
        assert sorted(opaque_secret_names(effective)) == [
            _PASSWORD_REF,
            _USERNAME_REF,
        ]

        profile = resolve_im_profile(
            effective, "main", platform="email", context="integration"
        )
        adapter, secret_refs = await configured_email_adapter(
            _adapter_factory(),
            profile=profile,
            secrets=_resolved_secrets(),
            root=tmp_path / "capture",
        )
        assert set(secret_refs) == {_USERNAME_REF, _PASSWORD_REF}

        await adapter.connect()
        try:
            assert await adapter.list_folders() == ["INBOX", "Sent"]
        finally:
            await adapter.disconnect()


@pytest.mark.anyio
async def test_the_connection_ca_never_enters_the_host_trust_store(
    tmp_path: Path,
) -> None:
    before = len(ssl.create_default_context().get_ca_certs())
    tls = create_tls_material(tmp_path / "mail", "127.0.0.1")
    context = tls.server_context()
    with (
        ScriptedIMAPServer(
            implicit_tls=context, folders=("INBOX", "Sent"), mailbox={}
        ) as imap,
        ScriptedSMTPServer(starttls=context) as smtp,
    ):
        profile = resolve_im_profile(
            _context_profile(imap, smtp, tls),
            "main",
            platform="email",
            context="integration",
        )
        adapter, _refs = await configured_email_adapter(
            _adapter_factory(),
            profile=profile,
            secrets=_resolved_secrets(),
            root=tmp_path / "capture",
        )
        await adapter.connect()
        try:
            during = ssl.create_default_context()
            assert len(during.get_ca_certs()) == before
            with pytest.raises(ssl.SSLError):
                during.wrap_socket(
                    socket.create_connection(
                        ("127.0.0.1", imap.port),
                        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    ),
                    server_hostname="127.0.0.1",
                )
        finally:
            await adapter.disconnect()
    assert len(ssl.create_default_context().get_ca_certs()) == before


@pytest.mark.anyio
async def test_an_outbound_message_reaches_the_server(tmp_path: Path) -> None:
    tls = create_tls_material(tmp_path / "mail", "127.0.0.1")
    context = tls.server_context()
    with (
        ScriptedIMAPServer(
            implicit_tls=context, folders=("INBOX", "Sent"), mailbox={}
        ) as imap,
        ScriptedSMTPServer(starttls=context) as smtp,
    ):
        profile = resolve_im_profile(
            _context_profile(imap, smtp, tls),
            "main",
            platform="email",
            context="integration",
        )
        adapter, _refs = await configured_email_adapter(
            _adapter_factory(),
            profile=profile,
            secrets=_resolved_secrets(),
            root=tmp_path / "capture",
        )
        await adapter.connect()
        try:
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
    assert sent[0].recipients == ("vendor@example.test",)


def test_context_override_keeps_other_instance_profiles_reachable() -> None:
    effective = _effective_context_values(
        {
            "profiles": [
                {
                    "enabled": True,
                    "name": "main",
                    "fields": {"imap_host": "instance"},
                },
                {
                    "enabled": True,
                    "name": "archive",
                    "fields": {"imap_host": "kept"},
                },
            ]
        },
        {
            "profiles": [
                {
                    "enabled": True,
                    "name": "main",
                    "fields": {"imap_host": "context"},
                }
            ]
        },
    )

    assert resolve_im_profile(
        effective, "main", platform="email", context="context"
    ) == {"imap_host": "context"}
    assert resolve_im_profile(
        effective, "archive", platform="email", context="context"
    ) == {"imap_host": "kept"}


def test_an_absent_profile_names_the_reading_boundary() -> None:
    with pytest.raises(ValueError) as failure:
        resolve_im_profile(
            {"profiles": []}, "main", platform="email", context="email.connect"
        )

    assert "email.connect" in str(failure.value)
    assert "main" in str(failure.value)


pytestmark = pytest.mark.contract_family("runtime.mailbox")


@pytest.mark.anyio
async def test_custom_ca_current_none_refuses_before_any_mail_connection(
    tmp_path: Path,
) -> None:
    tls = create_tls_material(tmp_path / "mail", "127.0.0.1")
    context = tls.server_context()
    with (
        ScriptedIMAPServer(
            implicit_tls=context, folders=("INBOX",), mailbox={}
        ) as imap,
        ScriptedSMTPServer(starttls=context) as smtp,
    ):
        profile = resolve_im_profile(
            _effective_context_values(
                {"profiles": []}, _context_profile(imap, smtp, tls)
            ),
            "main",
            platform="email",
            context="integration",
        )
        with pytest.raises(PermissionDeniedError):
            await configured_email_adapter(
                _adapter_factory(),
                profile=profile,
                secrets=_resolved_secrets(),
                root=tmp_path / "capture",
                refuse_ca=True,
            )
        assert imap.accepted_connections == 0
        assert smtp.accepted_connections == 0
