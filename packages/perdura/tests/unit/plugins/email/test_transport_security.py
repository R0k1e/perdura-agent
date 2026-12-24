"""Behavior tests for how a configured Email transport security value is read.

The defect these cover is not at a process boundary, so this is the layer that
reproduces it faithfully: the value arrives as operator configuration and is
resolved exactly once, where the adapter is built. Before this was fixed, any
unrecognised value -- `"ssl"`, `"TLS"`, a typo -- was accepted verbatim, matched
neither the TLS branch nor the STARTTLS branch at connect time, and the account
password went out over an unencrypted connection with no error.
"""

from __future__ import annotations

import pytest
from perdura.abi.plugin.email import (
    EmailSecurity,
    MaterializedEmailTransport,
    PreparedEmailTransport,
    parse_email_security,
)
from perdura.abi.plugin.email_credentials import prepare_email_credentials
from perdura.abi.plugin.gateway import IngressQueueConfig, QueueBackpressurePolicy
from perdura.abi.plugin.messaging_identity import (
    EmailServiceIdentity,
    email_account_from_profile,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.infra.runtime.gateway.email_operation_port import (
    StandardEmailAdapterFactory,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.plugins.builtin.email.adapter import StandardEmailAdapter

VALID_PROFILE: dict[str, object] = {
    "email_address": "sender@example.com",
    "smtp_host": "smtp.example.com",
    "smtp_port": 587,
    "imap_host": "imap.example.com",
    "imap_port": 993,
    "username": "sender@example.com",
    "password": "test-password",  # pragma: allowlist secret
}


def build_factory() -> StandardEmailAdapterFactory:
    return StandardEmailAdapterFactory(
        adapter_constructor=lambda: StandardEmailAdapter,
        egress=host_configured_egress,
        queue_config=IngressQueueConfig(
            maxsize=8, backpressure_policy=QueueBackpressurePolicy.BLOCK
        ),
    )


def create_adapter(profile: dict[str, object]) -> StandardEmailAdapter:
    # These are operator-supplied literal fixture credentials. The production
    # preparation class freezes their classification and exact account before
    # the real adapter factory consumes them; no permission callback is replaced.
    account = email_account_from_profile(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.instance(),
        name="transport-security",
        profile=profile,
    )
    selection = PreparedEmailTransport(
        account=account,
        email_address=account.account_identity,
        service=EmailServiceIdentity.model_validate_json(account.service_identity),
        credentials=prepare_email_credentials(profile, {}),
    )
    created = build_factory().create(
        transport=MaterializedEmailTransport(
            selection=selection,
            resolver=SecretResolver(lambda _name: None),
        )
    )
    assert isinstance(created.adapter, StandardEmailAdapter)
    return created.adapter


@pytest.mark.parametrize("field", ("smtp_security", "imap_security"))
@pytest.mark.parametrize("rejected", ("ssl", "SSL/TLS", "plain", "tls1.2"))
def test_an_unrecognised_security_value_is_refused(
    field: str, rejected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unusable value must fail loudly rather than downgrade to cleartext."""
    profile = {**VALID_PROFILE, field: rejected}
    constructed = []

    def refuse_construction(*args: object, **kwargs: object) -> None:
        constructed.append(True)
        raise AssertionError("Invalid security must not construct a transport")

    monkeypatch.setattr(StandardEmailAdapter, "__init__", refuse_construction)
    with pytest.raises(ValueError):
        create_adapter(profile)


@pytest.mark.parametrize(
    ("configured", "expected"),
    (
        ("tls", EmailSecurity.TLS),
        ("TLS", EmailSecurity.TLS),
        ("  StartTLS  ", EmailSecurity.STARTTLS),
        ("none", EmailSecurity.NONE),
    ),
)
def test_a_recognised_value_resolves_to_its_member(
    configured: str, expected: EmailSecurity
) -> None:
    assert parse_email_security(configured, location="probe") is expected


def test_cleartext_requires_naming_it() -> None:
    """`NONE` is the only route to an unencrypted transport, and it is explicit."""
    profile = {**VALID_PROFILE, "smtp_security": "none", "imap_security": "none"}

    adapter = create_adapter(profile)

    assert adapter.smtp_security is EmailSecurity.NONE
    assert adapter.imap_security is EmailSecurity.NONE


def test_absent_security_values_keep_their_encrypted_defaults() -> None:
    adapter = create_adapter(dict(VALID_PROFILE))

    assert adapter.smtp_security is EmailSecurity.STARTTLS
    assert adapter.imap_security is EmailSecurity.TLS


def test_a_non_string_security_value_names_the_type_it_received() -> None:
    with pytest.raises(ValueError) as failure:
        parse_email_security(443, location="probe.smtp_security")

    message = str(failure.value)
    assert "probe.smtp_security" in message
    assert "received_type=" in message


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
