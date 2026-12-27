"""Committed Email envelopes reach a real SMTP peer under current Host authority."""

import asyncio
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from time import time
from uuid import UUID

import httpx
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.config_service import build_test_config_service
from helpers.context_plugin_services import _call, _harness
from helpers.context_view import ContextView
from helpers.conversation_rows import (
    agent_endpoint,
    channel_rows,
    endpoint_row,
)
from helpers.network_egress import configured_transport_egress
from helpers.outbound_sends import no_secrets
from helpers.scripted_mail_servers import ScriptedSMTPServer
from helpers.waiting_secret_store import store_needs_the_admission
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.message import EndpointMessageSource, MessageSourceKind
from perdura.abi.plugin.delivery import DeliveryErrorCategory, DeliveryPolicy
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailDeliveryRoute,
    EmailExecutionOwner,
    EmailOperationContext,
    EmailOutboundMessage,
    PreparedEmailTransport,
)
from perdura.abi.plugin.email_credentials import (
    MICROSOFT_REFRESH_FIELD,
    MICROSOFT_SIGN_IN_FIELD,
    MICROSOFT_SIGN_IN_KIND,
    MicrosoftEmailCredentials,
    MicrosoftSignInRecord,
    prepare_email_credentials,
    resolve_email_credential,
)
from perdura.abi.plugin.endpoint import (
    context_endpoint_id,
    dashboard_endpoint_id,
    email_endpoint_id,
)
from perdura.abi.plugin.gateway import (
    IMSetupSessionStartRequest,
    IngressQueueConfig,
    QueueBackpressurePolicy,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.messaging_identity import (
    EmailServiceIdentity,
    email_service_identity,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.app.context_secret_writes import ContextSecretWriter
from perdura.app.context_settings_use_cases import (
    ContextSecretDecisionRequest,
    ContextSettingsUseCases,
)
from perdura.app.context_transport_preparation import ContextTransportPreparation
from perdura.app.email_delivery_use_cases import EmailDeliveryUseCases
from perdura.app.email_refresh_grants import EmailRefreshGrants
from perdura.app.messaging_credential_admission import VerifiedMessagingProfile
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.app.plugin_host.runtime_config_binding import (
    project_context_runtime_config,
)
from perdura.app.provider_request import SendAttempt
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
from perdura.infra.runtime.effects.running import EffectRow
from perdura.infra.runtime.gateway.email_operation_port import (
    StandardEmailAdapterFactory,
    StandardEmailOperationPort,
)
from perdura.infra.runtime.outbound_sends import OutboundSends
from perdura.infra.runtime.provider_delivery import (
    ProductionProviderDeliveryPortResolver,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.communication.channel_commands import ADD_MEMBER, AddChannelMember
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    RegisterEndpoint,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    DirectDeliveryTarget,
    new_post,
)
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    EmailDeliveryTarget,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    EmailEndpointDescriptor,
    EndpointKind,
    ImEndpointDescriptor,
)
from perdura.kernel.context.authorization import STALE_SETUP_REFUSAL
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.delivery.notices import notice_of
from perdura.kernel.messaging.command import Command
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    canonical_resource_locator,
)
from perdura.plugins.builtin.email.adapter import StandardEmailAdapter
from perdura.plugins.builtin.email.microsoft_oauth import (
    MicrosoftMailConfig,
    MicrosoftMailResource,
    MicrosoftOAuth,
    MicrosoftSignInError,
    MicrosoftSignInStatus,
    MicrosoftTokenSource,
)
from perdura.plugins.builtin.email.provider import build_provider_declaration
from perdura.plugins.builtin.im.config_provider import IMPluginConfigProvider
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    PluginName,
    PluginVersion,
    ResourceId,
    RuntimeComponentId,
)
from pydantic import SecretStr
from returns.result import Success


async def configured_email(
    tmp_path, smtp, *, lifetime=PermissionRuleLifetime.CONTINUING, provider_setup=None
):
    service, host, backend, materializer = _harness(tmp_path)
    registry = materializer.registry
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "email",
            "version": "1.0.0",
            "description": "Synthetic SMTP service",
            "extensions": {
                "dev.perdura": {
                    "entrypoint": "dev.perdura/plugin.py:register",
                    "config": {"optional": [{"name": "profiles"}]},
                }
            },
        }
    )
    registry.record_plugin_package(
        PluginPackageRegistration(
            manifest=manifest,
            root=tmp_path,
            content=b"smtp-fixture",
            content_digest=sha256(b"smtp-fixture").hexdigest(),
            provided_surfaces=frozenset({PluginSurface.CONFIG}),
        )
    )
    registry.gateway_providers["email"] = build_provider_declaration()
    materializer.providers = {PluginName("email"): IMPluginConfigProvider(registry)}
    owner = ContextId("leaf")
    result = await service.binding(
        _call("smtp-bind"),
        owner,
        PluginName("email"),
        ContextPluginBindingRequest(
            expected_revision=host.states[owner].record.revision,
            decision=ContextPluginBindingDecision.BIND,
            version=PluginVersion("1.0.0"),
        ),
    )
    assert isinstance(result, Success), result
    fields = {
        "email_address": "sender@example.test",
        "smtp_host": "127.0.0.1",
        "smtp_port": str(smtp.port),
        "smtp_security": "none",
        "imap_host": "127.0.0.1",
        "imap_port": "1",
        "imap_security": "none",
    }
    if provider_setup is not None:
        await provider_setup(service, host, backend, owner, fields)
    else:
        result = await service.patch(
            _call("smtp-config"),
            owner,
            PluginName("email"),
            ContextPluginConfigPatchRequest(
                expected_revision=host.states[owner].record.revision,
                values={
                    "profiles": [
                        {
                            "name": "main",
                            "enabled": True,
                            "fields": {
                                **fields,
                                "username": "smtp-user",
                                "password": "smtp-password",
                            },
                        }
                    ]
                },
            ),
        )
        assert isinstance(result, Success), result
    native = next(
        item
        for item in host.states[owner].record.declarations.plugin_configurations
        if item.name == "email"
    )
    admission = native.credential_admissions[0]
    account = admission.account
    selected_profile = native.config.values["profiles"][0]
    selection = PreparedEmailTransport(
        account=account,
        email_address=account.account_identity,
        service=EmailServiceIdentity.model_validate_json(account.service_identity),
        credentials=prepare_email_credentials(
            {**selected_profile["fields"], **selected_profile["secret_refs"]},
            {str(item.binding.name): item.binding for item in admission.credentials},
        ),
    )
    config = build_test_config_service(
        tmp_path,
        secret_backend=backend,
        instance_state=lambda: host.state,
        plugin_registry=registry,
    )
    operator = ContextSettingsUseCases(
        host,
        config,
        settings=SettingsUseCases(backend, config),
    )
    message = EmailOutboundMessage(
        subject="Frozen status",
        to=(EmailAddress(address="to@example.test"),),
        cc=(EmailAddress(address="cc@example.test"),),
        bcc=(EmailAddress(address="bcc@example.test"),),
        text="Frozen body",
    )
    objects = (
        account,
        *(
            MessagingCounterpartPermissionObject(
                instance_id=account.instance_id,
                account=account,
                counterpart_kind=MessagingCounterpartKind.EMAIL,
                counterpart_id=address.address,
            )
            for address in (*message.to, *message.cc, *message.bcc)
        ),
    )
    # A credential's actual Context owner supplies its READ default through the
    # shared native binding selector, never an extra operator Secret grant.
    rules = tuple(
        ObjectPermissionRuleDraft(
            id=None,
            object=target,
            level=PermissionLevel.READ_WRITE,
            lifetime=lifetime,
        )
        for target in objects
    )
    result = await operator.patch_permissions(
        _call("smtp-allow"),
        owner,
        ContextPermissionsPatchRequest(
            expected_revision=host.states[owner].record.revision,
            permissions=PermissionRulesDraft(rules=rules),
        ),
    )
    assert isinstance(result, Success), result
    if host.queries is None:
        raise AssertionError("Email fixture requires actual Host configuration queries")
    route = EmailDeliveryRoute(
        owner=account.owner,
        name="main",
        execution=EmailExecutionOwner(context_id=owner, run_id=None),
    )

    async def configuration(actual_route):
        current = await host.queries.plugin_configuration(
            actual_route.execution.context_id, None
        )
        projected = project_context_runtime_config(
            PluginName("email"),
            configuration=current,
            registry=host.queries.runtime_for(current).registry,
            secret_backend=backend,
            lineage=partial(
                host.queries.resident_lineage, actual_route.execution.context_id
            ),
        )
        return EmailOperationContext(
            config=projected, owner=actual_route.owner, execution=actual_route.execution
        )

    authority = EmailDeliveryUseCases(host, host.queries, backend)
    port = StandardEmailOperationPort(
        StandardEmailAdapterFactory(
            queue_config=IngressQueueConfig(
                maxsize=8, backpressure_policy=QueueBackpressurePolicy.BLOCK
            ),
            egress=host_configured_egress,
            adapter_constructor=lambda: StandardEmailAdapter,
        ),
        delivery_configuration=configuration,
        delivery_transport=authority,
    )
    return host, operator, port, authority, route, selection, message


def view(host, context_id):
    """Every row of one Context as it stands."""

    return host.contexts.at(context_id).ask(ContextView.of)


class HostDeliveryRuntime:
    """The rows and Commands of the fixture Host, as the send loop reaches them."""

    def __init__(self, host):
        self.host = host

    async def read(self, context_id, question):
        return await self.host.contexts.read(context_id, question)

    def new_deadline(self):
        return actor_test_deadline()

    def command_time(self):
        return OccurredAt(10)

    async def submit(self, context_id, command, *, deadline):
        async with self.host.coordinator.hold():
            return await self.host.commit(context_id, command)

    async def submit_if_operation_pending(
        self, context_id, operation_id, command, *, deadline
    ):
        if view(self.host, context_id).operation(operation_id).outcome is not None:
            return None
        return await self.submit(context_id, command, deadline=deadline)


class ResourceBytes:
    def __init__(self):
        self.files = {}

    async def read(self, context_id, record):
        return self.files[(context_id, record.resource_id)]


async def queue_email(host, route, selection, message, policy, *, attachments=()):
    owner = route.execution.context_id
    channel = operator_channel_id(owner)
    person = dashboard_endpoint_id(owner)
    agent = agent_endpoint(owner)

    def opening(tx):
        tx.put(endpoint_row(agent))
        tx.put(
            endpoint_row(
                CommunicationEndpoint(
                    endpoint_id=person,
                    descriptor=ImEndpointDescriptor(
                        kind=EndpointKind.IM,
                        platform="dashboard",
                        connection="default",
                        session=str(owner),
                        name="Person",
                        owner_context_id=owner,
                        profile_id=None,
                        profile_owner=None,
                    ),
                )
            )
        )
        for row in channel_rows(channel, agent.endpoint_id, person):
            tx.put(row)

    host.contexts.at(owner).write(opening)
    async with host.coordinator.hold():
        for index, address in enumerate(
            (
                selection.account.account_identity,
                *(item.address for item in (*message.to, *message.cc, *message.bcc)),
            )
        ):
            endpoint = email_endpoint_id(address)
            await host.commit(
                owner,
                Command(
                    command_id=CommandId(f"smtp-endpoint-{index}"),
                    name=REGISTER_ENDPOINT,
                    data=RegisterEndpoint(
                        endpoint=CommunicationEndpoint(
                            endpoint_id=endpoint,
                            descriptor=EmailEndpointDescriptor(
                                kind=EndpointKind.EMAIL, mailbox_address=address
                            ),
                        ),
                        message_id=MessageId(f"smtp-endpoint-{index}"),
                        occurred_at=OccurredAt(2),
                    ),
                ),
            )
            await host.commit(
                owner,
                Command(
                    command_id=CommandId(f"smtp-member-{index}"),
                    name=ADD_MEMBER,
                    data=AddChannelMember(
                        channel_id=channel,
                        endpoint_id=endpoint,
                        message_id=MessageId(f"smtp-member-{index}"),
                        occurred_at=OccurredAt(3),
                    ),
                ),
            )
        await host.commit(
            owner,
            Command(
                command_id=CommandId("smtp-queue"),
                name=POST_MESSAGE,
                data=new_post(
                    MessageId("smtp-queued-message"),
                    channel_id=channel,
                    sender=context_endpoint_id(owner),
                    says=message.text,
                    at=OccurredAt(4),
                    attachments=attachments,
                    delivery_targets=(
                        DirectDeliveryTarget(
                            endpoint_id=email_endpoint_id(
                                selection.account.account_identity
                            ),
                            provider_target=EmailDeliveryTarget(
                                kind=DeliveryTargetKind.EMAIL,
                                account=selection.account,
                                credential_selection=selection.secret_selection,
                                route=route,
                                subject=message.subject,
                                to_endpoint_ids=tuple(
                                    email_endpoint_id(item.address)
                                    for item in message.to
                                ),
                                cc_endpoint_ids=tuple(
                                    email_endpoint_id(item.address)
                                    for item in message.cc
                                ),
                                bcc_endpoint_ids=tuple(
                                    email_endpoint_id(item.address)
                                    for item in message.bcc
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        )
    (queued,) = (
        item
        for item in view(host, owner).sends
        if item.message_id == MessageId("smtp-queued-message")
    )
    return queued


def sent_as(host, owner, queued):
    """The same send, as the Context holds it now."""

    (sent,) = (
        item
        for item in view(host, owner).sends
        if item.operation.operation_id == queued.operation.operation_id
    )
    return sent


@pytest.mark.anyio
@pytest.mark.parametrize(
    "change",
    ["renewed", "sign_in_record_changed", "signed_in_again", "signed_out", "revoked"],
)
async def test_retained_email_authority_follows_the_microsoft_sign_in(
    tmp_path, monkeypatch, change
):
    def sign_in_record(generation: int) -> str:
        return MicrosoftSignInRecord(
            account="test-account",
            signed_in_at=datetime.fromtimestamp(generation, UTC),
            tenant_id=UUID("19c1d921-af61-49f6-b31d-b70678a82ceb"),
            requested_mail_send=True,
        ).model_dump_json()

    async def sign_in(service, owner, fields, generation):
        credential_fields = {
            **fields,
            "sign_in_kind": MICROSOFT_SIGN_IN_KIND,
            MICROSOFT_SIGN_IN_FIELD: sign_in_record(generation),
            MICROSOFT_REFRESH_FIELD: "fixture-original-grant",
        }
        identity = {
            "principal": fields["email_address"],
            "service": email_service_identity(fields).model_dump_json(),
        }
        setup_owner = IMProfileOwner.context(owner)
        admission = await service.admit_operator_im_setup(
            _call(f"microsoft-sign-in-{generation}"),
            IMSetupSessionStartRequest(platform="email", owner=setup_owner),
            f"microsoft-session-{generation}",
            time() + 30,
        )
        await service.configure_operator_im_setup(
            admission,
            {
                "profiles": [
                    {
                        "name": "main",
                        "enabled": True,
                        "account_identity": identity,
                        "fields": credential_fields,
                    }
                ]
            },
            VerifiedMessagingProfile(
                platform="email",
                profile_name="main",
                owner=setup_owner,
                account_identity=identity["principal"],
                service_identity=identity["service"],
                verified_fields=tuple(sorted(credential_fields.items())),
                authenticated_credential_fields=(MICROSOFT_SIGN_IN_FIELD,),
            ),
        )

    setup_dependencies = []

    async def configure(service, host, backend, owner, fields):
        await sign_in(service, owner, fields, 1)
        setup_dependencies.append((service, backend, owner, fields))

    with ScriptedSMTPServer() as smtp:
        (
            host,
            operator,
            port,
            authority,
            route,
            selection,
            message,
        ) = await configured_email(tmp_path, smtp, provider_setup=configure)
        service, backend, owner, fields = setup_dependencies[0]
        queued = await queue_email(
            host,
            route,
            selection,
            message,
            DeliveryPolicy(timeout_seconds=5, max_attempts=1, backoff_seconds=()),
        )
        target = queued.delivery.provider_target
        assert isinstance(target, EmailDeliveryTarget)
        original = await authority.materialize(
            route=route,
            account=target.account,
            credential_selection=target.credential_selection,
            message=message,
        )
        credentials = original.selection.credentials
        assert isinstance(credentials, MicrosoftEmailCredentials)

        def verified_revisions():
            (config,) = (
                item
                for item in host.states[owner].record.declarations.plugin_configurations
                if item.name == "email"
            )
            (admission,) = config.credential_admissions
            return admission.verified_revisions

        verified = verified_revisions()
        assert verified is not None

        async def authorize_retained():
            await authority.authorize(
                route=route,
                account=target.account,
                credential_selection=target.credential_selection,
                message=message,
            )

        class ContextWrites:
            async def now(self, context_id):
                return host.states[context_id]

            async def submit_held(self, context_id, command, *, deadline):
                return await host.commit(context_id, command)

            def new_deadline(self):
                return actor_test_deadline()

        settings = SettingsUseCases(backend, build_test_config_service(tmp_path))
        context_writes = ContextWrites()
        grant = EmailRefreshGrants(
            coordinator=host.coordinator,
            instance=host,
            contexts=context_writes,
            writer=ContextSecretWriter(
                instance=host,
                contexts=context_writes,
                commands=context_writes,
                settings=settings,
                component=RuntimeComponentId("email"),
            ),
            settings=settings,
            backend=backend,
            configurations=host.queries,
        ).select(
            target.account,
            credentials,
            resolve_email_credential(credentials.sign_in, original.resolver),
        )

        def token_endpoint(_request):
            if change == "revoked":
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(
                200,
                json={
                    "access_token": "fixture-access",
                    "refresh_token": "fixture-rotated-grant",
                    "expires_in": 3600,
                },
            )

        source = MicrosoftTokenSource(
            MicrosoftOAuth(
                MicrosoftMailConfig(),
                configured_transport_egress(httpx.MockTransport(token_endpoint)),
            ),
            grant,
            timeout_seconds=5,
        )
        try:
            if change == "renewed":
                taken = store_needs_the_admission(monkeypatch, host.coordinator)
                await source.access(MicrosoftMailResource.OUTLOOK)
                assert {"get", "set", "delete"} <= set(taken)
                assert await grant.load() == "fixture-rotated-grant"
                assert verified_revisions() == verified
                await authorize_retained()
                return
            if change == "sign_in_record_changed":
                result = await operator.decide_secret(
                    _call("microsoft-change-sign-in-record"),
                    owner,
                    credentials.sign_in.binding.name,
                    ContextSecretDecisionRequest(
                        expected_revision=host.states[owner].record.revision,
                        decision=SecretLocalDecision.BIND,
                        value=SecretStr(sign_in_record(2)),
                    ),
                )
                assert isinstance(result, Success), result
                with pytest.raises(PermissionDeniedError) as refusal:
                    await authorize_retained()
                assert refusal.value.refusal == STALE_SETUP_REFUSAL
                assert not smtp.accepted_messages
                return
            if change == "signed_in_again":
                await sign_in(service, owner, fields, 2)
                assert verified_revisions() != verified
            elif change == "signed_out":
                result = await operator.decide_secret(
                    _call("microsoft-sign-out"),
                    owner,
                    credentials.sign_in.binding.name,
                    ContextSecretDecisionRequest(
                        expected_revision=host.states[owner].record.revision,
                        decision=SecretLocalDecision.DISABLE,
                    ),
                )
                assert isinstance(result, Success), result
            else:
                with pytest.raises(MicrosoftSignInError) as refusal:
                    await source.access(MicrosoftMailResource.OUTLOOK)
                assert refusal.value.status is MicrosoftSignInStatus.GRANT_REVOKED
            with pytest.raises(PermissionError):
                await authorize_retained()
            assert not smtp.accepted_messages
        finally:
            await port.aclose()


def register_report_attachment(host, files, owner, content):
    resource_id = ResourceId("smtp-report")
    digest = ResourceDigest(sha256(content).hexdigest())
    resource = ResourceRecord(
        resource_id=resource_id,
        digest=digest,
        size=ByteCount(len(content)),
        media_type=MediaType("text/plain"),
        locator=canonical_resource_locator(digest),
    )
    host.contexts.at(owner).write(lambda tx: tx.put(resource))
    files.files[(owner, resource_id)] = content
    return ResourceAttachment(resource_id=resource_id, name="report.txt")


@pytest.mark.anyio
async def test_committed_smtp_delivery_sends_attachment_and_records_receipt(
    tmp_path,
):
    with ScriptedSMTPServer(hold_data=True) as smtp:
        host, operator, port, _, route, selection, message = await configured_email(
            tmp_path, smtp
        )
        policy = DeliveryPolicy(timeout_seconds=5, max_attempts=1, backoff_seconds=())
        runtime = HostDeliveryRuntime(host)
        original = b"Original frozen report"
        files = ResourceBytes()
        attachment = register_report_attachment(
            host, files, route.execution.context_id, original
        )
        queued = await queue_email(
            host, route, selection, message, policy, attachments=(attachment,)
        )
        assert queued.progress == "pending"
        transport = ContextTransportPreparation(
            instance_state=lambda: host.state,
            instance_policies=lambda provider: policy,
            contexts=runtime,
            configurations=host.queries,
            coordinator=host.coordinator,
        )

        providers = ProductionProviderDeliveryPortResolver(
            im=None, email=port, gateway_specs=()
        )
        outbound = OutboundSends(
            runtime=runtime,
            providers=providers,
            resources=files,
            transports=transport,
            secret_resolvers=no_secrets,
        )
        active = asyncio.create_task(outbound.reconcile(route.execution.context_id))
        try:
            await smtp.until(
                lambda: smtp.data_exchanges_begun == 1, what="SMTP DATA admission"
            )
            result = await operator.patch_permissions(
                _call("smtp-revoke-during-attempt"),
                route.execution.context_id,
                ContextPermissionsPatchRequest(
                    expected_revision=host.states[
                        route.execution.context_id
                    ].record.revision,
                    permissions=PermissionRulesDraft(
                        rules=(
                            ObjectPermissionRuleDraft(
                                id=None,
                                object=selection.account,
                                level=PermissionLevel.NONE,
                                lifetime=PermissionRuleLifetime.CONTINUING,
                            ),
                        )
                    ),
                ),
            )
            assert isinstance(result, Success), result
        finally:
            smtp.release_data()
        await active
        delivered = sent_as(host, route.execution.context_id, queued)
        assert delivered.delivered
        assert delivered.delivery.attempts == 1
        assert delivered.message_id == queued.message_id
        sent = smtp.accepted_messages[0]
        assert sent.recipients == (
            "to@example.test",
            "cc@example.test",
            "bcc@example.test",
        )
        assert delivered.receipt.receipt_id == str(sent.parsed["Message-Id"])
        assert sent.subject == message.subject
        assert message.text in sent.raw.decode()
        assert sent.parsed["Bcc"] is None
        (file,) = (
            part for part in sent.parsed.walk() if part.get_filename() is not None
        )
        assert file.get_filename() == "report.txt"
        assert file.get_payload(decode=True) == original
        await outbound.reconcile(route.execution.context_id)
        assert len(smtp.accepted_messages) == 1
        await smtp.until(
            lambda: smtp.open_connections == 0, what="SMTP connection cleanup"
        )
        await port.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("data_code", "recipient_codes", "refuse_login", "category"),
    [
        (550, (), False, DeliveryErrorCategory.PROVIDER_REJECTION),
        (None, (550, 552, 553), False, DeliveryErrorCategory.PROVIDER_REJECTION),
        (451, (), False, DeliveryErrorCategory.TRANSPORT_UNAVAILABLE),
        (None, (450, 451, 452), False, DeliveryErrorCategory.TRANSPORT_UNAVAILABLE),
        (None, (550, 450, 553), False, DeliveryErrorCategory.TRANSPORT_UNAVAILABLE),
        (None, (), True, DeliveryErrorCategory.AUTHENTICATION),
    ],
)
async def test_smtp_refusal_controls_delivery_retry_and_agent_notice(
    tmp_path, data_code, recipient_codes, refuse_login, category
):
    reply = "authentication failed" if refuse_login else "scripted mailbox refusal"
    addresses = ("to@example.test", "cc@example.test", "bcc@example.test")
    with ScriptedSMTPServer(
        data_refusal=None if data_code is None else f"{data_code} {reply}".encode(),
        recipient_refusals={
            address: f"{code} {reply}".encode()
            for address, code in zip(addresses, recipient_codes, strict=False)
        },
        refuse_login=refuse_login,
    ) as smtp:
        host, _, port, _, route, selection, message = await configured_email(
            tmp_path, smtp
        )
        policy = build_provider_declaration().delivery_policy
        owner = route.execution.context_id
        runtime = HostDeliveryRuntime(host)
        transport = ContextTransportPreparation(
            instance_state=lambda: host.state,
            instance_policies=lambda provider: policy,
            contexts=runtime,
            configurations=host.queries,
            coordinator=host.coordinator,
        )

        outbound = OutboundSends(
            runtime=runtime,
            providers=ProductionProviderDeliveryPortResolver(
                im=None, email=port, gateway_specs=()
            ),
            resources=ResourceBytes(),
            transports=transport,
            secret_resolvers=no_secrets,
        )
        try:
            queued = await queue_email(host, route, selection, message, policy)
            await outbound.reconcile(owner)
            delivery = sent_as(host, owner, queued)
            assert delivery.delivery.attempts == 1
            assert delivery.error is not None
            assert delivery.error.category is category
            assert delivery.error.possibly_delivered is False
            assert not smtp.accepted_messages
            if category is DeliveryErrorCategory.TRANSPORT_UNAVAILABLE:
                assert delivery.progress == "retry_wait"
                return
            assert delivery.operation.outcome is OperationOutcome.FAILED
            _, notice = notice_of(delivery, None)
            assert isinstance(notice, dict)
            assert reply in str(notice["error_detail"])
            assert notice["outcome_note"] is None
            await outbound.reconcile(owner)
            assert sent_as(host, owner, queued) == delivery
        finally:
            await port.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("level", (PermissionLevel.NONE, None))
async def test_frozen_smtp_attempt_refuses_current_none_or_removed_grant(
    tmp_path, level
):
    with ScriptedSMTPServer() as smtp:
        host, operator, port, _, route, selection, message = await configured_email(
            tmp_path, smtp
        )
        rules = (
            ()
            if level is None
            else (
                ObjectPermissionRuleDraft(
                    id=None,
                    object=selection.account,
                    level=level,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                ),
            )
        )
        result = await operator.patch_permissions(
            _call("smtp-revoke"),
            route.execution.context_id,
            ContextPermissionsPatchRequest(
                expected_revision=host.states[
                    route.execution.context_id
                ].record.revision,
                permissions=PermissionRulesDraft(rules=rules),
            ),
        )
        assert isinstance(result, Success), result
        expected = (
            PermissionUnavailableError if level is None else PermissionDeniedError
        )
        with pytest.raises(expected):
            await port.send_delivery(
                route=route,
                account=selection.account,
                credential_selection=selection.secret_selection,
                message=message,
                attachments=(),
            )
        assert smtp.accepted_connections == 0
        assert smtp.accepted_messages == ()
        await port.aclose()


@pytest.mark.anyio
async def test_committed_smtp_owned_credentials_still_obey_secret_none(tmp_path):
    with ScriptedSMTPServer() as smtp:
        (
            host,
            operator,
            port,
            authority,
            route,
            selection,
            message,
        ) = await configured_email(tmp_path, smtp)
        # This checks metadata-only admission before a transport or secret value
        # is required; the same selector is used by actual send materialization.
        await authority.authorize(
            route=route,
            account=selection.account,
            credential_selection=selection.secret_selection,
            message=message,
        )
        current = host.states[
            route.execution.context_id
        ].record.declarations.permissions.rules
        secret = secret_binding_object(
            selection.account.instance_id, selection.secret_selection.bindings[0]
        )
        assert all(rule.object != secret for rule in current)
        result = await operator.patch_permissions(
            _call("smtp-secret-none"),
            route.execution.context_id,
            ContextPermissionsPatchRequest(
                expected_revision=host.states[
                    route.execution.context_id
                ].record.revision,
                permissions=PermissionRulesDraft(
                    rules=(
                        *(
                            ObjectPermissionRuleDraft(
                                id=rule.id,
                                object=rule.object,
                                level=rule.level,
                                lifetime=PermissionRuleLifetime.CONTINUING,
                            )
                            for rule in current
                        ),
                        ObjectPermissionRuleDraft(
                            id=None,
                            object=secret,
                            level=PermissionLevel.NONE,
                            lifetime=PermissionRuleLifetime.CONTINUING,
                        ),
                    )
                ),
            ),
        )
        assert isinstance(result, Success), result
        with pytest.raises(PermissionDeniedError):
            await port.send_delivery(
                route=route,
                account=selection.account,
                credential_selection=selection.secret_selection,
                message=message,
                attachments=(),
            )
        assert smtp.accepted_connections == 0
        assert smtp.accepted_messages == ()
        await port.aclose()


@pytest.mark.anyio
async def test_committed_smtp_owned_credentials_do_not_authorize_another_recipient(
    tmp_path,
):
    with ScriptedSMTPServer() as smtp:
        _, _, port, _, route, selection, message = await configured_email(
            tmp_path, smtp
        )
        unapproved = message.model_copy(
            update={"cc": (EmailAddress(address="unapproved@example.test"),)}
        )
        with pytest.raises(PermissionUnavailableError) as refused:
            await port.send_delivery(
                route=route,
                account=selection.account,
                credential_selection=selection.secret_selection,
                message=unapproved,
                attachments=(),
            )
        assert refused.value.reason is PermissionUnavailableReason.SOURCE_NOT_LIVE
        assert any(
            isinstance(requirement.object, MessagingCounterpartPermissionObject)
            and requirement.object.counterpart_id == "unapproved@example.test"
            for requirement in refused.value.requirements
        )
        assert smtp.accepted_connections == 0
        assert smtp.accepted_messages == ()
        await port.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("blocker", [None, "secret", "recipient"])
async def test_the_same_queued_smtp_effect_survives_revised_instructions_but_obeys_current_none(
    tmp_path, monkeypatch, blocker
):
    with ScriptedSMTPServer() as smtp:
        (
            host,
            operator,
            port,
            authority,
            route,
            selection,
            message,
        ) = await configured_email(tmp_path, smtp, lifetime=PermissionRuleLifetime.TASK)
        owner = route.execution.context_id
        # Authorization is real and precedes the canonical queue command. The
        # later attempt must consume this same native record, not a fresh grant.
        await authority.authorize(
            route=route,
            account=selection.account,
            credential_selection=selection.secret_selection,
            message=message,
        )
        policy = DeliveryPolicy(timeout_seconds=5, max_attempts=1, backoff_seconds=())
        queued = await queue_email(host, route, selection, message, policy)
        before = host.states[owner]
        assert queued.progress == "pending"
        assert all(
            rule.lifetime is PermissionRuleLifetime.TASK
            for rule in before.record.declarations.permissions.rules
        )
        async with host.coordinator.hold():
            await host.submit(
                _call("smtp-next-goal"),
                owner,
                Command(
                    command_id=CommandId("smtp-next-goal"),
                    name=CHANGE_CONTEXT_METADATA,
                    data=ChangeContextMetadata(
                        context_id=owner,
                        expected_revision=before.record.revision,
                        instructions="The next independent goal",
                        message_id=MessageId("smtp-next-goal"),
                        occurred_at=OccurredAt(8),
                        source=EndpointMessageSource(
                            kind=MessageSourceKind.ENDPOINT,
                            endpoint_id=context_endpoint_id(owner),
                        ),
                    ),
                ),
            )
        revised = host.states[owner]
        assert (
            revised.record.permission_goal_epoch == before.record.permission_goal_epoch
        )
        assert (
            revised.record.declarations.permissions
            == before.record.declarations.permissions
        )
        assert sent_as(host, owner, queued) == queued
        if blocker is not None:
            target = (
                secret_binding_object(
                    selection.account.instance_id,
                    selection.secret_selection.bindings[0],
                )
                if blocker == "secret"
                else MessagingCounterpartPermissionObject(
                    instance_id=selection.account.instance_id,
                    account=selection.account,
                    counterpart_kind=MessagingCounterpartKind.EMAIL,
                    counterpart_id=message.cc[0].address,
                )
            )
            result = await operator.patch_permissions(
                _call("smtp-revised-none"),
                owner,
                ContextPermissionsPatchRequest(
                    expected_revision=revised.record.revision,
                    permissions=PermissionRulesDraft(
                        rules=(
                            ObjectPermissionRuleDraft(
                                id=None,
                                object=target,
                                level=PermissionLevel.NONE,
                                lifetime=PermissionRuleLifetime.CONTINUING,
                            ),
                        )
                    ),
                ),
            )
            assert isinstance(result, Success), result
        reads = []
        actual_resolve = authority.backend.resolve

        def resolve(binding, revision):
            reads.append((binding, revision))
            return actual_resolve(binding, revision)

        monkeypatch.setattr(authority.backend, "resolve", resolve)
        runtime = HostDeliveryRuntime(host)
        transport = ContextTransportPreparation(
            instance_state=lambda: host.state,
            instance_policies=lambda provider: policy,
            contexts=runtime,
            configurations=host.queries,
            coordinator=host.coordinator,
        )

        outbound = OutboundSends(
            runtime=runtime,
            providers=ProductionProviderDeliveryPortResolver(
                im=None, email=port, gateway_specs=()
            ),
            resources=ResourceBytes(),
            transports=transport,
            secret_resolvers=no_secrets,
        )
        try:
            await outbound.reconcile(owner)
            delivered = sent_as(host, owner, queued)
            assert delivered.message_id == queued.message_id
            assert delivered.delivery.provider_target == queued.delivery.provider_target
            assert delivered.delivery.attempts == 1
            if blocker is not None:
                assert delivered.progress == "abandoned", delivered
                assert delivered.error is not None
                assert "PermissionDeniedError" in delivered.error.detail
                assert reads == []
                assert smtp.accepted_connections == 0
                assert smtp.data_exchanges_begun == 0
                assert smtp.accepted_messages == ()
            else:
                assert delivered.delivered, delivered
                assert reads
                assert len(smtp.accepted_messages) == 1
                assert smtp.accepted_messages[0].recipients == tuple(
                    address.address
                    for address in (*message.to, *message.cc, *message.bcc)
                )
                assert smtp.accepted_messages[0].subject == message.subject
                assert delivered.receipt is not None
            await outbound.reconcile(owner)
            assert sent_as(host, owner, queued) == delivered
            assert len(smtp.accepted_messages) == (0 if blocker is not None else 1)
        finally:
            await port.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "altered", ["pending", "attempt", "message", "endpoint", "target", "payload"]
)
async def test_smtp_native_provenance_requires_the_exact_active_record(
    tmp_path, monkeypatch, altered
):
    with ScriptedSMTPServer() as smtp:
        host, _, port, authority, route, selection, message = await configured_email(
            tmp_path, smtp
        )
        policy = DeliveryPolicy(timeout_seconds=5, max_attempts=1, backoff_seconds=())
        queued = await queue_email(host, route, selection, message, policy)
        owner = route.execution.context_id
        if altered != "pending":
            contexts = HostDeliveryRuntime(host)
            await EffectRow(
                contexts,
                owner,
                queued.operation.operation_id,
                request=None,
                clock=contexts.command_time,
            ).start(None)
        reference = SendAttempt(
            context_id=owner,
            operation_id=queued.operation.operation_id,
            message_id=queued.message_id,
            attempt=1,
            endpoint_id=queued.delivery.endpoint_id,
            provider_target=queued.delivery.provider_target,
        )
        if altered == "attempt":
            reference = reference.model_copy(update={"attempt": 2})
        elif altered == "message":
            reference = reference.model_copy(
                update={"message_id": MessageId("another-message")}
            )
        elif altered == "endpoint":
            reference = reference.model_copy(
                update={"endpoint_id": email_endpoint_id("another@example.test")}
            )
        elif altered == "target":
            reference = reference.model_copy(
                update={
                    "provider_target": queued.delivery.provider_target.model_copy(
                        update={"subject": "Replaced subject"}
                    )
                }
            )
        elif altered == "payload":
            message = message.model_copy(
                update={"cc": (EmailAddress(address="another@example.test"),)}
            )
        before = view(host, owner).operations
        reads = []
        actual_resolve = authority.backend.resolve

        def resolve(binding, revision):
            reads.append((binding, revision))
            return actual_resolve(binding, revision)

        monkeypatch.setattr(authority.backend, "resolve", resolve)
        try:
            with pytest.raises(PermissionError):
                await port.send_delivery(
                    native_delivery=reference,
                    route=route,
                    account=selection.account,
                    credential_selection=selection.secret_selection,
                    message=message,
                    attachments=(),
                )
            assert view(host, owner).operations == before
            assert reads == []
            assert smtp.accepted_connections == 0
            assert smtp.data_exchanges_begun == 0
            assert smtp.accepted_messages == ()
        finally:
            await port.aclose()
