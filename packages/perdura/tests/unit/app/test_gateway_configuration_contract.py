"""Gateway setup declares profile fields and keeps credentials on the host."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from helpers.builtin_plugins import register_builtin_plugin
from helpers.instance_rows import instance_rows
from helpers.instance_state import build_empty_instance_settings
from helpers.plugin_acquisition_context import context as acquisition_context
from helpers.scripted_mail_servers import create_tls_material
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.email import (
    EmailEvent,
    EmailExecutionOwner,
    EmailMessageDetail,
    EmailMessageSummary,
    EmailOperationContext,
    EmailOutboundMessage,
    EmailSendConfirmation,
    MaterializedEmailTransport,
    PreparedEmailCertificate,
    PreparedEmailTransport,
)
from perdura.abi.plugin.email_credentials import prepare_email_credentials
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewayProfileId,
    IngressQueuesConfig,
    ResolvedMessageAttachment,
)
from perdura.abi.plugin.im_profile import IMPluginProfileConfig
from perdura.abi.plugin.messaging_identity import (
    EmailServiceIdentity,
    email_account_from_profile,
)
from perdura.abi.plugin.ownership import IMProfileOwner, PluginBinding
from perdura.abi.plugin.security import OpaqueSecretRef, SecretBindingMetadata
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.runtime_config_binding import (
    InstanceIMAdapterConfig,
    ProjectedRuntimeConfigService,
    im_credential_fingerprint,
)
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.contracts.public.context_creation import ContextCreateSpec
from perdura.infra.runtime.gateway.email_operation_port import (
    CreatedEmailAdapter,
    StandardEmailAdapterFactory,
    StandardEmailOperationPort,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.instance.plugins import (
    InstancePluginConfiguration,
    InstancePluginState,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID, InstanceRows
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OperationId,
    PluginContentDigest,
    PluginName,
    RunId,
    SecretBindingId,
)
from pydantic import ValidationError

_EMAIL_EXECUTION_OWNER = EmailExecutionOwner(
    context_id=ContextId("context"), run_id=RunId("run")
)

_EMAIL_DIGEST = PluginContentDigest("e" * 64)
_USERNAME_REFERENCE = OpaqueSecretRef(name="mail-username")
_PASSWORD_REFERENCE = OpaqueSecretRef(name="mail-password")

_PROFILE_FIELDS = {
    "email_address": "operator@example.test",
    "imap_host": "imap.example.test",
    "imap_port": "993",
    "imap_security": "tls",
    "smtp_host": "smtp.example.test",
    "smtp_port": "587",
    "smtp_security": "starttls",
    "ca_cert_path": "",
}
_PROFILE_SECRET_REFS = {
    "username": _USERNAME_REFERENCE.model_dump(mode="json"),
    "password": _PASSWORD_REFERENCE.model_dump(mode="json"),
}
_STORED_SECRETS = {
    _USERNAME_REFERENCE.name: "held-only-by-the-host",
    _PASSWORD_REFERENCE.name: "never-crosses-the-boundary",  # pragma: allowlist secret
}


@pytest.fixture
def email_configuration(tmp_path: Path):
    certificate = create_tls_material(tmp_path / "mail-ca", "smtp.example.test")
    return {
        "profiles": [
            {
                "enabled": True,
                "name": "main",
                "fields": {
                    **_PROFILE_FIELDS,
                    "ca_cert_path": str(certificate.ca_cert_path),
                },
                "secret_refs": dict(_PROFILE_SECRET_REFS),
            }
        ]
    }


def test_context_creation_refuses_a_host_environment_mapping() -> None:
    with pytest.raises(ValidationError) as failure:
        ContextCreateSpec.model_validate(
            {
                "model_id": "test-model",
                "mcp_servers": [],
                "env": {
                    "EMAIL_PASSWORD": "supplied-by-the-harness"  # pragma: allowlist secret
                },
            }
        )

    assert [
        (error["loc"], error["type"])
        for error in failure.value.errors()
        if error["loc"] == ("env",)
    ] == [(("env",), "extra_forbidden")]


@dataclass(frozen=True)
class _CommittedInstance:
    state: InstanceRows


def _instance_holding(payload: dict[str, object]) -> _CommittedInstance:
    binding = PluginBinding(
        name=PluginName("email"),
        version="1.0.0",
        content_digest=_EMAIL_DIGEST,
        binding_message_id=MessageId("email-bound"),
    )
    return _CommittedInstance(
        state=instance_rows(
            settings=build_empty_instance_settings(),
            plugins=InstancePluginState(
                bindings=(binding,),
                configurations=(
                    InstancePluginConfiguration(
                        name=PluginName("email"),
                        config=ValidatedPluginConfig(
                            content_digest=_EMAIL_DIGEST,
                            values=payload,
                        ),
                        configuration_message_id=MessageId("email-configured"),
                    ),
                ),
            ),
        )
    )


@dataclass
class _RecordingAdapter:
    calls: list[str] = field(default_factory=list)

    async def connect(self) -> None:
        self.calls.append("connect")

    async def disconnect(self) -> None:
        self.calls.append("disconnect")

    async def events(self) -> AsyncGenerator[EmailEvent]:
        return
        yield  # pragma: no cover - satisfy async generator typing

    async def acknowledge(self, event: EmailEvent) -> None:
        raise AssertionError("This configuration fixture yields no inbound events")

    async def list_folders(self) -> list[str]:
        raise NotImplementedError

    async def list_messages(
        self, *, folder: str, limit: int, unread_only: bool
    ) -> tuple[list[EmailMessageSummary], int]:
        raise NotImplementedError

    async def get_message(self, *, folder: str, imap_uid: str) -> EmailMessageDetail:
        raise NotImplementedError

    async def mark_read(self, *, folder: str, imap_uid: str) -> None:
        raise NotImplementedError

    async def move(self, *, folder: str, imap_uid: str, target_folder: str) -> None:
        raise NotImplementedError

    async def send(
        self,
        message: EmailOutboundMessage,
        *,
        attachments: list[ResolvedMessageAttachment] | None = None,
    ) -> EmailSendConfirmation:
        raise NotImplementedError


@dataclass
class _RecordingFactory:
    adapter: _RecordingAdapter
    selected: list[PreparedEmailTransport] = field(default_factory=list)

    def _construct(self, **arguments):
        assert arguments["username"] == _STORED_SECRETS[_USERNAME_REFERENCE.name]
        assert arguments["password"] == _STORED_SECRETS[_PASSWORD_REFERENCE.name]
        assert "BEGIN CERTIFICATE" in arguments["ca_certificate_data"]
        return self.adapter

    def create(self, *, transport: MaterializedEmailTransport) -> CreatedEmailAdapter:
        self.selected.append(transport.selection)
        return StandardEmailAdapterFactory(
            queue_config=IngressQueuesConfig().email,
            egress=host_configured_egress,
            adapter_constructor=lambda: self._construct,
        ).create(transport=transport)


async def _materialized(configuration, root):
    profile = {**configuration["profiles"][0]["fields"], **_PROFILE_SECRET_REFS}
    account = email_account_from_profile(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.instance(),
        name="main",
        profile=profile,
    )
    bindings = {
        reference.name: SecretBindingMetadata(
            name=reference.name,
            owner=account.owner,
            binding_identity=SecretBindingId(f"configured-mail-{reference.name}"),
        )
        for reference in (_USERNAME_REFERENCE, _PASSWORD_REFERENCE)
    }
    selected = PreparedEmailTransport(
        account=account,
        email_address=account.account_identity,
        service=EmailServiceIdentity.model_validate_json(account.service_identity),
        ca_cert_path=profile["ca_cert_path"],
        credentials=prepare_email_credentials(profile, bindings),
    )
    async with acquisition_context(root) as (context, source):
        target = await context.prepare_host_resource_target(
            selected.ca_cert_path, required_access=FileAccess.READ_ONLY
        )
        try:
            certificate = PreparedEmailCertificate(
                selected.ca_cert_path, target, target.observe_route()
            )
            source.grant(certificate.requirement)
            async with context.admit_filesystem_route(
                target, required_access=FileAccess.READ_ONLY
            ) as route:
                data = certificate.capture(route)
            return MaterializedEmailTransport(
                selected,
                SecretResolver(_STORED_SECRETS.get, binding_metadata=bindings.get),
                certificate.selection,
                data,
            )
        finally:
            target.close()


def _email_context(configuration) -> EmailOperationContext:
    return EmailOperationContext(
        execution=_EMAIL_EXECUTION_OWNER,
        config=ProjectedRuntimeConfigService(
            payload=configuration,
            secret_value_reader=lambda: dict(_STORED_SECRETS),
        ),
        owner=IMProfileOwner.instance(),
    )


async def test_restored_and_connected_profiles_share_one_flattened_shape(
    email_configuration,
    tmp_path: Path,
) -> None:
    restored = InstanceIMAdapterConfig(
        runtime=_instance_holding(email_configuration),
        resolver=MagicMock(),
    ).restored_config(
        GatewayProfile(
            profile_id=GatewayProfileId("gateway-profile-1"),
            owner=IMProfileOwner.instance(),
            platform="email",
            connection_name="main",
        )
    )

    factory = _RecordingFactory(adapter=_RecordingAdapter())
    port = StandardEmailOperationPort(factory)
    await port.connect(
        "main",
        _email_context(email_configuration),
        acquisition_id=OperationId("email-acquire"),
        transport=await _materialized(email_configuration, tmp_path / "first-capture"),
    )
    await port.aclose()

    (selected,) = factory.selected
    assert selected.account == email_account_from_profile(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.instance(),
        name="main",
        profile=restored,
    )
    assert selected.service == EmailServiceIdentity.model_validate(
        {key: restored[key] for key in EmailServiceIdentity.model_fields}
    )
    assert selected.ca_cert_path == restored["ca_cert_path"]
    assert restored == {
        **email_configuration["profiles"][0]["fields"],
        **_PROFILE_SECRET_REFS,
    }


def _registered_email_setup_keys() -> tuple[
    tuple[str, ...], tuple[str, ...], frozenset[str]
]:
    registry = PluginRegistry()
    register_builtin_plugin(
        PluginContext(
            plugin_name="email",
            egress=host_configured_egress,
            registry=registry,
            allowed_surfaces=frozenset({PluginSurface.IM}),
        ),
        "email",
    )
    setup_fields = registry.require_gateway_spec("email").setup_fields
    return (
        tuple(item.key for item in setup_fields if not item.secret),
        tuple(item.key for item in setup_fields if item.secret),
        frozenset(item.key for item in setup_fields if item.system_written),
    )


def test_email_declares_its_plain_fields_and_its_credentials() -> None:
    plain_keys, credential_keys, system_written_keys = _registered_email_setup_keys()

    assert plain_keys == (
        "email_address",
        "imap_host",
        "imap_port",
        "imap_security",
        "smtp_host",
        "smtp_port",
        "smtp_security",
        "ca_cert_path",
        "sign_in_kind",
    )
    assert credential_keys == (
        "username",
        "password",
        "microsoft_sign_in",
        "microsoft_refresh",
    )
    assert system_written_keys == {
        "sign_in_kind",
        "microsoft_sign_in",
        "microsoft_refresh",
    }
    assert frozenset(_PROFILE_FIELDS) == frozenset(plain_keys) - system_written_keys
    assert (
        frozenset(_PROFILE_SECRET_REFS)
        == frozenset(credential_keys) - system_written_keys
    )


async def test_a_configured_profile_connects_by_name_without_exposing_credentials(
    email_configuration,
    tmp_path: Path,
) -> None:
    factory = _RecordingFactory(adapter=_RecordingAdapter())
    port = StandardEmailOperationPort(factory)

    first = await port.connect(
        "main",
        _email_context(email_configuration),
        acquisition_id=OperationId("email-acquire"),
        transport=await _materialized(email_configuration, tmp_path / "first-capture"),
    )
    second = await port.connect(
        "main",
        _email_context(email_configuration),
        acquisition_id=OperationId("email-acquire"),
        transport=await _materialized(email_configuration, tmp_path / "second-capture"),
    )
    await port.aclose()

    assert first.connection == second.connection
    assert second.output == {
        "name": "main",
        "email_address": _PROFILE_FIELDS["email_address"],
        "status": "connected",
    }
    assert second.connection.secret_refs == (
        _USERNAME_REFERENCE.name,
        _PASSWORD_REFERENCE.name,
    )
    agent_visible = second.model_dump_json()
    assert not any(value in agent_visible for value in _STORED_SECRETS.values())


def test_credential_fingerprint_follows_secret_revisions_only() -> None:
    profile = IMPluginProfileConfig(
        name="main",
        fields={"region": "a"},
        secret_refs={"token": OpaqueSecretRef(name="main_token")},
    )
    first = im_credential_fingerprint(profile, {"main_token": "b1:rev-1"})

    assert first == im_credential_fingerprint(profile, {"main_token": "b1:rev-1"})
    assert first != im_credential_fingerprint(profile, {"main_token": "b1:rev-2"})
    assert first == im_credential_fingerprint(
        profile.model_copy(update={"fields": {"region": "b"}}),
        {"main_token": "b1:rev-1"},
    )
