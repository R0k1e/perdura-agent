from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
import pytest
from helpers.config_service import build_test_config_service
from helpers.context_plugin_services import _call, _harness
from helpers.instance_rows import instance_receipt, run_command
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.source_delays import record_source_delays, tell_every_outage
from helpers.source_notices import NotedContexts, StoppedWhileRead
from loguru import logger
from perdura.abi.context import ContextRevision
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailConnection,
    EmailDeliveryRoute,
    EmailExecutionOwner,
    EmailMessageDetail,
    EmailMessageSummary,
    EmailOutboundMessage,
    EmailSendConfirmation,
    MaterializedEmailTransport,
    PreparedEmailTransport,
    email_connection_identity,
)
from perdura.abi.plugin.email_credentials import (
    prepare_email_credentials,
    resolve_email_credentials,
)
from perdura.abi.plugin.gateway import (
    IngressQueueConfig,
    QueueBackpressurePolicy,
    ResolvedMessageAttachment,
)
from perdura.abi.plugin.im_profile import resolve_im_profile
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.messaging_identity import (
    EmailServiceIdentity,
    email_account_from_profile,
    resolve_email_account,
)
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    ObjectPermissionRule,
    ObjectPermissionRuleDraft,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.plugin.provider_stream_liveness import bind_provider_stop
from perdura.abi.plugin.secret_materialization import (
    MaterializedSecretBinding,
    MaterializedSecretBindings,
)
from perdura.abi.plugin.security import (
    SecretBindingMetadata,
    SecretLocalDecision,
    SecretMaskedError,
)
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_settings_use_cases import (
    ContextSecretDecisionRequest,
    ContextSettingsUseCases,
)
from perdura.app.email_connection_use_cases import EmailConnectionUseCases
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.app.secret_materialization import materialized_secret_resolver
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.contracts.dashboard.context_permissions import (
    ContextPermissionsPatchRequest,
    PermissionRulesDraft,
)
from perdura.contracts.dashboard.context_plugins import (
    ContextPluginBindingDecision,
    ContextPluginBindingRequest,
    ContextPluginConfigPatchRequest,
)
from perdura.infra.runtime.gateway.email_operation_port import (
    CreatedEmailAdapter,
    EmailAdapterPort,
    StandardEmailAdapterFactory,
    StandardEmailOperationPort,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.context.events.source_failure import SourceHandling
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextLifecycle,
    ContextRecord,
)
from perdura.kernel.context.open_lineage import ContextLifecycleRefused
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.messaging.command import Command
from perdura.plugins.builtin.email.execution_provider import (
    EmailOperationContext,
    email_operation_context,
)
from perdura.plugins.builtin.email.provider import build_provider_declaration
from perdura.plugins.builtin.im.config_provider import IMPluginConfigProvider
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    OperationId,
    PluginName,
    PluginVersion,
    RunId,
    SecretBindingId,
    SecretName,
)
from pydantic import SecretStr
from returns.result import Success

_EMAIL_EXECUTION_OWNER = EmailExecutionOwner(
    context_id=ContextId("context"), run_id=RunId("run")
)


class _Config:
    def read_plugin_config_payload(self, name: str) -> dict[str, object]:
        assert name == "email"
        # The persisted shape a writer actually produces: plain settings under
        # fields, credentials named by reference under secret_refs.
        return {
            "profiles": [
                {
                    "enabled": True,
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
                    "secret_refs": {
                        "username": {
                            "kind": "opaque_secret_ref",
                            "name": "email-user",
                        },
                        "password": {
                            "kind": "opaque_secret_ref",
                            "name": "email-password",
                        },
                    },
                }
            ]
        }

    def read_secret_values(self) -> dict[str, str]:
        raise AssertionError("Email adapter attempted ambient secret access")


@dataclass
class _Adapter:
    calls: list[str] = field(default_factory=list)

    async def connect(self) -> None:
        self.calls.append("connect")

    async def disconnect(self) -> None:
        self.calls.append("disconnect")

    async def list_folders(self) -> list[str]:
        return ["INBOX"]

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
class _Factory:
    adapter: EmailAdapterPort

    def create(self, *, transport: MaterializedEmailTransport) -> CreatedEmailAdapter:
        assert transport.selection.email_address == "ops@example.com"
        resolved = resolve_email_credentials(
            transport.selection.credentials, transport.resolver
        )
        assert resolved.password == "secret"
        return CreatedEmailAdapter(self.adapter, resolved.mask)


def _transport(
    context: EmailOperationContext, profile: Mapping[str, object] | None = None
) -> MaterializedEmailTransport:
    selected = (
        profile
        if profile is not None
        else resolve_im_profile(
            context.config.read_plugin_config_payload("email"),
            "main",
            platform="email",
            context="isolated-port-test",
        )
    )
    account = email_account_from_profile(
        instance_id=InstanceId("local"),
        owner=context.owner,
        name="main",
        profile=selected,
    )
    bindings = {
        name: SecretBindingMetadata(
            name=SecretName(name),
            owner=context.owner,
            binding_identity=SecretBindingId("isolated-created-" + name),
        )
        for name in ("email-user", "email-password")
    }
    credentials = prepare_email_credentials(selected, bindings)
    values = {"email-user": "ops", "email-password": "secret"}
    resolver = materialized_secret_resolver(
        MaterializedSecretBindings(
            tuple(
                MaterializedSecretBinding(
                    binding=binding, value=values[str(binding.name)]
                )
                for binding in credentials.bindings
            )
        )
    )
    return MaterializedEmailTransport(
        PreparedEmailTransport(
            account=account,
            email_address=account.account_identity,
            service=EmailServiceIdentity.model_validate_json(account.service_identity),
            credentials=credentials,
        ),
        resolver,
    )


@pytest.mark.anyio
async def test_standard_email_port_connects_real_adapter_and_closes_all_handles() -> (
    None
):
    adapter = _Adapter()
    port = StandardEmailOperationPort(_Factory(adapter))
    context = EmailOperationContext(
        execution=_EMAIL_EXECUTION_OWNER,
        config=_Config(),
        owner=IMProfileOwner.context(ContextId("owner")),
    )

    result = await port.connect(
        "main",
        context,
        acquisition_id=OperationId("email-acquire"),
        transport=_transport(context),
    )
    await port.aclose()

    assert result.connection.email_address == "ops@example.com"
    assert result.connection.secret_refs == ("email-user", "email-password")


@pytest.mark.anyio
async def test_connection_failure_masks_values_used_by_actual_adapter() -> None:
    original = RuntimeError("Provider echoed secret while connecting")

    class RejectingAdapter(_Adapter):
        async def connect(self) -> None:
            raise original

    adapter = RejectingAdapter()
    port = StandardEmailOperationPort(_Factory(adapter))
    context = EmailOperationContext(
        execution=_EMAIL_EXECUTION_OWNER,
        config=_Config(),
        owner=IMProfileOwner.context(ContextId("owner")),
    )
    with pytest.raises(SecretMaskedError) as caught:
        await port.connect(
            "main",
            context,
            acquisition_id=OperationId("rejected-acquire"),
            transport=_transport(context),
        )
    assert caught.value.error is original
    assert "secret" not in str(caught.value)
    assert "secret" not in repr(caught.value)
    before_close = tuple(adapter.calls)
    await port.aclose()
    assert tuple(adapter.calls) == before_close
    assert before_close == ("disconnect",)


@pytest.mark.anyio
async def test_standard_email_port_reconnect_preserves_opaque_credential_names() -> (
    None
):
    adapter = _Adapter()
    port = StandardEmailOperationPort(_Factory(adapter))
    context = EmailOperationContext(
        execution=_EMAIL_EXECUTION_OWNER,
        config=_Config(),
        owner=IMProfileOwner.context(ContextId("owner")),
    )

    await port.connect(
        "main",
        context,
        acquisition_id=OperationId("email-acquire"),
        transport=_transport(context),
    )
    result = await port.connect(
        "main",
        context,
        acquisition_id=OperationId("email-acquire"),
        transport=_transport(context),
    )

    assert result.connection.secret_refs == ("email-user", "email-password")


@pytest.mark.anyio
@pytest.mark.parametrize("revocation", ("removed", "none", "recreated", "closing"))
async def test_owned_email_read_cannot_reconnect_after_its_live_proof_expires(
    tmp_path,
    monkeypatch,
    revocation,
) -> None:
    service, runtime, backend, materializer = _harness(tmp_path, agent=True)
    registry = materializer.registry
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "email",
            "version": "1.0.0",
            "description": "Isolated Email configuration",
            "extensions": {
                "dev.perdura": {
                    "entrypoint": "dev.perdura/plugin.py:register",
                    "config": {"optional": [{"name": "profiles"}]},
                }
            },
        }
    )
    content = b"isolated-email-package"
    registry.record_plugin_package(
        PluginPackageRegistration(
            manifest=manifest,
            root=tmp_path,
            content=content,
            content_digest=sha256(content).hexdigest(),
            provided_surfaces=frozenset({PluginSurface.CONFIG}),
        )
    )
    registry.gateway_providers["email"] = build_provider_declaration()
    materializer.providers = {PluginName("email"): IMPluginConfigProvider(registry)}
    context_id = ContextId("leaf")
    result = await service.binding(
        _call("bind-email"),
        context_id,
        PluginName("email"),
        ContextPluginBindingRequest(
            expected_revision=runtime.states[context_id].record.revision,
            decision=ContextPluginBindingDecision.BIND,
            version=PluginVersion("1.0.0"),
        ),
    )
    assert isinstance(result, Success), result
    profile = _Config().read_plugin_config_payload("email")["profiles"][0]
    result = await service.patch(
        _call("configure-email"),
        context_id,
        PluginName("email"),
        ContextPluginConfigPatchRequest(
            expected_revision=runtime.states[context_id].record.revision,
            values={
                "profiles": [
                    {
                        "name": "main",
                        "enabled": True,
                        "fields": {
                            **profile["fields"],
                            "username": "ops",
                            "password": "secret",
                        },
                    }
                ]
            },
        ),
    )
    assert isinstance(result, Success), result
    native = next(
        item
        for item in runtime.states[context_id].record.declarations.plugin_configurations
        if item.name == "email"
    )
    admission = native.credential_admissions[0]
    selected = resolve_im_profile(
        native.config.values, "main", platform="email", context="retained-email-test"
    )
    selection = PreparedEmailTransport(
        account=admission.account,
        email_address=admission.account.account_identity,
        service=EmailServiceIdentity.model_validate_json(
            admission.account.service_identity
        ),
        credentials=prepare_email_credentials(
            selected,
            {str(item.binding.name): item.binding for item in admission.credentials},
        ),
    )

    async def submit_instance(command):
        runtime.state, facts = run_command(runtime.state, command.data)
        return instance_receipt(runtime.state, facts)

    runtime.submit_instance = submit_instance
    connections = EmailConnectionUseCases(runtime)
    execution = EmailExecutionOwner(context_id=context_id, run_id=None)
    acquired = EmailConnection(
        connection_id=email_connection_identity(
            admission.account.owner,
            "main",
            execution,
            acquisition_id=OperationId("email-acquire"),
        ),
        acquisition_id=OperationId("email-acquire"),
        execution=execution,
        owner=admission.account.owner,
        name="main",
        email_address=admission.account.account_identity,
        credential_selection=selection.secret_selection,
    )
    await connections.register(
        acquired, operation_id=OperationId("accepted-acquisition")
    )
    assert runtime.queries is not None
    adapter = _Adapter()
    port = StandardEmailOperationPort(
        _Factory(adapter),
        retained_transport=partial(
            connections.materialize_retained_transport,
            configurations=runtime.queries,
            backend=backend,
        ),
    )
    ordinary = EmailOperationContext(
        execution=execution,
        config=_Config(),
        owner=admission.account.owner,
    )
    owned = EmailOperationContext(
        execution=execution,
        config=ordinary.config,
        owner=ordinary.owner,
        allow_reconnect=False,
    )
    receipt = await port.connect(
        "main",
        ordinary,
        acquisition_id=OperationId("email-acquire"),
        retained=acquired,
    )
    assert port.holds_connection(receipt.connection, owned)
    await port.disconnect(receipt.connection, ordinary)
    assert port.holds_connection(receipt.connection, owned) is False
    with pytest.raises(RuntimeError):
        await port.invoke(
            "email.list_folders",
            {"name": "main"},
            owned,
            connection=receipt.connection,
        )
    assert await port.invoke(
        "email.list_folders",
        {"name": "main"},
        ordinary,
        connection=receipt.connection,
    ) == ["INBOX"]
    await port.disconnect(receipt.connection, ordinary)
    config = build_test_config_service(
        tmp_path,
        secret_backend=backend,
        instance_state=lambda: runtime.state,
        plugin_registry=registry,
    )
    operator = ContextSettingsUseCases(
        runtime,
        config,
        settings=SettingsUseCases(backend, config),
    )
    credential = admission.credentials[0]
    original_binding = next(
        item
        for item in runtime.states[context_id].record.declarations.secret_bindings
        if item.name == credential.binding.name
    )
    result = await operator.decide_secret(
        _call("rotate-retained-secret"),
        context_id,
        original_binding.name,
        ContextSecretDecisionRequest(
            expected_revision=runtime.states[context_id].record.revision,
            decision=SecretLocalDecision.BIND,
            value=SecretStr("ops" if credential.field_name == "username" else "secret"),
        ),
    )
    assert isinstance(result, Success), result
    rotated = next(
        item
        for item in runtime.states[context_id].record.declarations.secret_bindings
        if item.name == original_binding.name
    )
    assert rotated.binding_identity == original_binding.binding_identity
    assert rotated.revision != original_binding.revision
    assert await port.invoke(
        "email.list_folders", {"name": "main"}, ordinary, connection=receipt.connection
    ) == ["INBOX"]
    await port.disconnect(receipt.connection, ordinary)
    if revocation == "removed":
        await connections.remove(
            acquired.connection_id, operation_id=OperationId("remove-acquisition")
        )
    elif revocation == "none":
        result = await operator.patch_permissions(
            _call("deny-retained-account"),
            context_id,
            ContextPermissionsPatchRequest(
                expected_revision=runtime.states[context_id].record.revision,
                permissions=PermissionRulesDraft(
                    rules=(
                        ObjectPermissionRuleDraft(
                            id=None,
                            object=admission.account,
                            level=PermissionLevel.NONE,
                            lifetime=PermissionRuleLifetime.CONTINUING,
                        ),
                    )
                ),
            ),
        )
        assert isinstance(result, Success), result
    elif revocation == "closing":
        runtime.rewrite(
            context_id,
            lifecycle=ContextLifecycle.CLOSING,
            revision=runtime.states[context_id].record.revision + 1,
        )
    else:
        original = admission.credentials[0].binding
        for index, (decision, value) in enumerate(
            (
                (SecretLocalDecision.INHERIT, None),
                (SecretLocalDecision.BIND, SecretStr("replacement")),
            )
        ):
            result = await operator.decide_secret(
                _call(f"recreate-retained-secret-{index}"),
                context_id,
                original.name,
                ContextSecretDecisionRequest(
                    expected_revision=runtime.states[context_id].record.revision,
                    decision=decision,
                    value=value,
                ),
            )
            assert isinstance(result, Success), result
        current = next(
            item
            for item in runtime.states[context_id].record.declarations.secret_bindings
            if item.name == original.name
        )
        assert current.binding_identity != original.binding_identity
    reads = []
    original_resolve = backend.resolve

    def resolve(*args, **kwargs):
        reads.append(args)
        return original_resolve(*args, **kwargs)

    monkeypatch.setattr(backend, "resolve", resolve)
    before = tuple(adapter.calls)
    with pytest.raises((PermissionError, ContextLifecycleRefused)):
        await port.invoke(
            "email.list_folders",
            {"name": "main"},
            ordinary,
            connection=receipt.connection,
        )
    assert reads == []
    assert tuple(adapter.calls) == before
    await port.aclose()


def test_standard_email_factory_accepts_plaintext_credentials() -> None:
    constructed = []

    def construct(**arguments):
        constructed.append(arguments)
        return _Adapter()

    factory = StandardEmailAdapterFactory(
        adapter_constructor=lambda: construct,
        egress=host_configured_egress,
        queue_config=IngressQueueConfig(
            maxsize=1,
            backpressure_policy=QueueBackpressurePolicy.BLOCK,
        ),
    )

    context = EmailOperationContext(
        execution=_EMAIL_EXECUTION_OWNER,
        config=_Config(),
        owner=IMProfileOwner.context(ContextId("owner")),
    )
    transport = _transport(
        context,
        {
            "email_address": "ops@example.com",
            "smtp_host": "smtp.example.com",
            "smtp_port": 587,
            "imap_host": "imap.example.com",
            "imap_port": 993,
            "username": "plain-user",
            "password": "plain-password",  # pragma: allowlist secret
        },
    )
    created = factory.create(transport=transport)
    adapter = created.adapter
    assert isinstance(adapter, _Adapter)
    assert constructed[0]["username"] == "plain-user"
    assert constructed[0]["password"] == "plain-password"
    assert transport.selection.credentials.bindings == ()


@pytest.mark.anyio
async def test_queued_delivery_refuses_a_replaced_service_before_building_transport() -> (
    None
):
    class DeliveryConfig(_Config):
        smtp_host = "smtp.example.test"

        def read_plugin_config_payload(self, name):
            payload = super().read_plugin_config_payload(name)
            payload["profiles"][0]["fields"].update(
                {
                    "smtp_host": self.smtp_host,
                    "smtp_port": "587",
                    "smtp_security": "starttls",
                    "imap_host": "imap.example.test",
                    "imap_port": "993",
                    "imap_security": "tls",
                }
            )
            return payload

    class UnbuiltFactory:
        def create(self, **kwargs):
            raise AssertionError(
                "A replaced service must be refused before transport construction"
            )

    config = DeliveryConfig()
    owner = IMProfileOwner.context(ContextId("owner"))
    context = EmailOperationContext(
        config=config, execution=_EMAIL_EXECUTION_OWNER, owner=owner
    )
    route = EmailDeliveryRoute(
        owner=owner, name="main", execution=_EMAIL_EXECUTION_OWNER
    )
    account = resolve_email_account(
        instance_id=InstanceId("local"),
        context=context,
        name="main",
        email_address="ops@example.com",
    )
    config.smtp_host = "replaced.example.test"

    async def configuration(selected):
        assert selected == route
        return context

    port = StandardEmailOperationPort(
        UnbuiltFactory(), delivery_configuration=configuration
    )
    with pytest.raises(PermissionError):
        await port.send_delivery(
            route=route,
            account=account,
            credential_selection=_transport(context).selection.secret_selection,
            message=EmailOutboundMessage(
                subject="Status",
                to=(EmailAddress(address="recipient@example.test"),),
                text="Hello",
            ),
            attachments=(),
        )
    await port.aclose()


@pytest.mark.anyio
async def test_agent_read_uses_live_session_and_rw_connection_obeys_current_none():
    owner = _EMAIL_EXECUTION_OWNER.context_id
    instance = InstanceId("email-session-boundary")

    class Config(_Config):
        def read_plugin_config_value_sources(self):
            return (
                PluginConfigValueSource(
                    field_name="profiles",
                    entry_key="main",
                    owner_kind=OwnerScopeKind.CONTEXT,
                    context_origin=ContextRevision(context_id=owner, revision=0),
                ),
            )

    async def resolve_runtime_config(name):
        assert name == "email"
        return Config()

    ctx = SimpleNamespace(
        context_id=owner,
        run_id=_EMAIL_EXECUTION_OWNER.run_id,
        resolve_runtime_config=resolve_runtime_config,
    )
    context = await email_operation_context(ctx, name="main")
    adapter = _Adapter()
    port = StandardEmailOperationPort(_Factory(adapter))
    account = resolve_email_account(
        instance_id=instance,
        context=context,
        name="main",
        email_address="ops@example.com",
    )
    read = PermissionRequirement(object=account, level=PermissionLevel.READ)
    write = PermissionRequirement(object=account, level=PermissionLevel.READ_WRITE)

    def policy(level):
        rule = ObjectPermissionRule(
            id="account-rule",
            object=account,
            level=level,
            lifetime=PermissionRuleLifetime.CONTINUING,
            owner_context_id=owner,
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        )
        record = ContextRecord(
            context_id=owner,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Email",
            instructions="",
            declarations=ContextDeclarations(
                permissions=PermissionConfiguration(rules=(rule,))
            ),
        )
        return CurrentFilePolicy(
            instance_id=instance,
            context_id=owner,
            goal_epoch=0,
            lineage=ContextLineage(nodes=(record,)),
        )

    assert policy(PermissionLevel.READ).resolve((write,)).missing == (write,)
    assert policy(PermissionLevel.READ).resolve((write,)).denied == ()
    assert not adapter.calls
    assert not policy(PermissionLevel.READ_WRITE).resolve((write,)).missing
    receipt = await port.connect(
        "main",
        context,
        acquisition_id=OperationId("explicit-rw-connect"),
        transport=_transport(context),
    )
    assert not policy(PermissionLevel.READ).resolve((read,)).missing
    await port.invoke(
        "email.list_folders", {"name": "main"}, context, connection=receipt.connection
    )
    await port.disconnect(receipt.connection, context)
    before = tuple(adapter.calls)
    with pytest.raises(RuntimeError, match="already held connection"):
        await port.invoke(
            "email.list_folders",
            {"name": "main"},
            context,
            connection=receipt.connection,
        )
    assert tuple(adapter.calls) == before
    assert policy(PermissionLevel.NONE).resolve((write,)).denied == (write,)
    assert tuple(adapter.calls) == before
    await port.aclose()


class _FailingStreamAdapter(_Adapter):
    """An adapter whose inbound stream fails as soon as it is read."""

    async def events(self):
        raise RuntimeError("IMAP connection reset by peer")
        yield  # pragma: no cover - makes this an async generator

    async def acknowledge(self, event: object) -> None:
        raise AssertionError("no event was delivered")


class _QuietStreamAdapter(_Adapter):
    """An adapter whose inbound stream stays open with no mail."""

    async def events(self):
        await anyio.sleep_forever()
        yield  # pragma: no cover - makes this an async generator

    async def acknowledge(self, event: object) -> None:
        raise AssertionError("no event was delivered")


@dataclass
class _SequenceFactory:
    adapters: list[EmailAdapterPort]

    def create(self, *, transport: MaterializedEmailTransport) -> CreatedEmailAdapter:
        resolved = resolve_email_credentials(
            transport.selection.credentials, transport.resolver
        )
        return CreatedEmailAdapter(self.adapters.pop(0), resolved.mask)


@pytest.mark.anyio
@pytest.mark.parametrize("failures", [1, 3])
async def test_a_failed_inbound_consumer_is_reported_and_reconnects(
    monkeypatch: pytest.MonkeyPatch, failures: int
) -> None:
    """A dead inbound stream tells its Context, reconnects, and tells it again.

    A stream that dies again at once waits longer before each next connection.
    """

    delays = record_source_delays(monkeypatch)

    replacement = _QuietStreamAdapter()
    context = EmailOperationContext(
        execution=_EMAIL_EXECUTION_OWNER,
        config=_Config(),
        owner=IMProfileOwner.context(ContextId("owner")),
    )
    facts = NotedContexts()

    async def retained(connection: EmailConnection) -> MaterializedEmailTransport:
        del connection
        return _transport(context)

    port = StandardEmailOperationPort(
        _SequenceFactory(
            [*(_FailingStreamAdapter() for _ in range(failures)), replacement]
        ),
        inbound=SimpleNamespace(deliver=AsyncMock(return_value=True)),
        retained_transport=retained,
        source_failures=facts,
    )
    result = await port.connect(
        "main",
        context,
        acquisition_id=OperationId("email-acquire"),
        transport=_transport(context),
    )
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await facts.until(2 * failures)
        assert port.holds_connection(result.connection, context)
    finally:
        await port.aclose()

    assert (
        facts.heard(_EMAIL_EXECUTION_OWNER.context_id)
        == facts.handlings()
        == [SourceHandling.UNAVAILABLE, SourceHandling.RESTORED] * failures
    )
    assert delays.asked == list(range(1, failures + 1))
    assert replacement.calls[0] == "connect"


@pytest.mark.anyio
async def test_a_context_that_cannot_be_told_hears_later_while_mail_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_source_delays(monkeypatch, seconds=0.01)
    context = EmailOperationContext(
        execution=_EMAIL_EXECUTION_OWNER,
        config=_Config(),
        owner=IMProfileOwner.context(ContextId("owner")),
    )

    class RefusesOnce(NotedContexts):
        """Each notice is refused once before it can be told."""

        refusals = 0

        async def submit(
            self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
        ) -> None:
            if self.refusals == len(self.commands):
                self.refusals += 1
                raise OSError("the Context cannot be written")
            await super().submit(context_id, command, deadline=deadline)

    facts = RefusesOnce()

    async def retained(connection: EmailConnection) -> MaterializedEmailTransport:
        del connection
        if not facts.commands:
            raise OSError("provider still down")
        return _transport(context)

    port = StandardEmailOperationPort(
        _SequenceFactory([_FailingStreamAdapter(), _QuietStreamAdapter()]),
        inbound=SimpleNamespace(deliver=AsyncMock(return_value=True)),
        retained_transport=retained,
        source_failures=facts,
    )
    await port.connect(
        "main",
        context,
        acquisition_id=OperationId("email-acquire"),
        transport=_transport(context),
    )
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await facts.until(2)
    finally:
        await port.aclose()
    assert facts.handlings() == [SourceHandling.UNAVAILABLE, SourceHandling.RESTORED]


@pytest.mark.anyio
async def test_the_log_of_a_failed_stream_masks_the_password_the_server_repeats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _RepeatingAdapter(_FailingStreamAdapter):
        async def events(self):
            raise RuntimeError("LOGIN refused for ops with secret")
            yield  # pragma: no cover - makes this an async generator

    record_source_delays(monkeypatch)
    context = EmailOperationContext(
        execution=_EMAIL_EXECUTION_OWNER,
        config=_Config(),
        owner=IMProfileOwner.context(ContextId("owner")),
    )
    facts = NotedContexts()

    async def retained(connection: EmailConnection) -> MaterializedEmailTransport:
        del connection
        return _transport(context)

    port = StandardEmailOperationPort(
        _SequenceFactory([_RepeatingAdapter(), _QuietStreamAdapter()]),
        inbound=SimpleNamespace(deliver=AsyncMock(return_value=True)),
        retained_transport=retained,
        source_failures=facts,
    )
    logged: list[str] = []
    sink = logger.add(logged.append, level="CRITICAL", format="{message}")
    try:
        await port.connect(
            "main",
            context,
            acquisition_id=OperationId("email-acquire"),
            transport=_transport(context),
        )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await facts.until(2)
    finally:
        logger.remove(sink)
        await port.aclose()

    (entry,) = logged
    assert "LOGIN refused for" in entry
    assert "in events" in entry
    assert "with secret" not in entry


@pytest.mark.anyio
async def test_the_next_host_tells_the_end_of_an_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_source_delays(monkeypatch, seconds=3600)
    context = EmailOperationContext(
        execution=_EMAIL_EXECUTION_OWNER,
        config=_Config(),
        owner=IMProfileOwner.context(ContextId("owner")),
    )
    facts = NotedContexts()
    for adapter, notices in ((_FailingStreamAdapter(), 1), (_QuietStreamAdapter(), 2)):
        port = StandardEmailOperationPort(
            _SequenceFactory([adapter]),
            inbound=SimpleNamespace(deliver=AsyncMock(return_value=True)),
            source_failures=facts,
        )
        await port.connect(
            "main",
            context,
            acquisition_id=OperationId("email-acquire"),
            transport=_transport(context),
        )
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await facts.until(notices)
        finally:
            await port.aclose()
    assert facts.handlings() == [SourceHandling.UNAVAILABLE, SourceHandling.RESTORED]


@pytest.mark.anyio
async def test_no_outage_is_told_once_the_stop_has_begun(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tell_every_outage(monkeypatch)
    context = EmailOperationContext(
        execution=_EMAIL_EXECUTION_OWNER,
        config=_Config(),
        owner=IMProfileOwner.context(ContextId("owner")),
    )
    # The first lookup is that of the connection, whether an outage has ended.
    facts = StoppedWhileRead(lookups_before=1)
    with bind_provider_stop(facts.stop):
        port = StandardEmailOperationPort(
            _SequenceFactory([_FailingStreamAdapter()]),
            inbound=SimpleNamespace(deliver=AsyncMock(return_value=True)),
            source_failures=facts,
        )
        await port.connect(
            "main",
            context,
            acquisition_id=OperationId("email-acquire"),
            transport=_transport(context),
        )
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await facts.stop.wait()
                await anyio.sleep(0.1)
        finally:
            await port.aclose()
    assert facts.commands == []
