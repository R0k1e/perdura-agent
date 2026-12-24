"""Committed Email envelopes reach a real SMTP peer under current Host authority."""

import asyncio
from datetime import UTC, datetime
from hashlib import sha256
from time import time
from uuid import UUID

import httpx
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.communication_state import (
    merge_communication_states,
    operator_channel_state,
)
from helpers.config_service import build_test_config_service
from helpers.context_definitions import context_message_registry, no_effective_skills
from helpers.context_execution import read_responsible
from helpers.context_plugin_services import _call, _harness
from helpers.network_egress import configured_transport_egress
from helpers.scripted_mail_servers import ScriptedSMTPServer
from perdura.abi.notice.message import EndpointMessageSource, MessageSourceKind
from perdura.abi.notice.message_transform import AgentViewContext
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
from perdura.abi.plugin.endpoint import email_endpoint_id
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
from perdura.app.delivery_executor import DurableDeliveryExecutor
from perdura.app.email_delivery_use_cases import EmailDeliveryUseCases
from perdura.app.email_refresh_grants import EmailRefreshGrants
from perdura.app.messaging_credential_admission import VerifiedMessagingProfile
from perdura.app.native_delivery_reference import NativeDeliveryReference
from perdura.app.plugin_host.registry_contracts import PluginPackageRegistration
from perdura.app.plugin_host.runtime_config_binding import (
    project_context_runtime_config,
)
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
from perdura.infra.runtime.context_delivery_targets import ContextDeliveryTargets
from perdura.infra.runtime.gateway.email_operation_port import (
    StandardEmailAdapterFactory,
    StandardEmailOperationPort,
)
from perdura.infra.runtime.provider_delivery import (
    ProductionProviderDeliveryPortResolver,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.communication.channel_commands import ADD_MEMBER, AddChannelMember
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    RegisterEndpoint,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    DirectDeliveryTarget,
    PostCommunicationMessage,
)
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    EmailDeliveryTarget,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    EmailEndpointDescriptor,
    EndpointKind,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.queries import context_operator_channel
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.authorization import STALE_SETUP_REFUSAL
from perdura.kernel.context.definitions import context_command_definitions
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.resolution import resolve_context
from perdura.kernel.delivery.commands import START_ATTEMPT, StartDeliveryAttempt
from perdura.kernel.delivery.messages import DELIVERY_ABANDONED
from perdura.kernel.delivery.models import DeliveryAbandonReason, DeliveryPhase
from perdura.kernel.delivery.transform import project_delivery_failure
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    canonical_resource_locator,
)
from perdura.kernel.run.models import RunInvocation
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
    OperationId,
    PluginName,
    PluginVersion,
    ResourceId,
    RunId,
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
        host, config, settings=SettingsUseCases(backend, config)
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
        execution=EmailExecutionOwner(context_id=owner, run_id=RunId("smtp-run")),
    )
    lineage = await host.queries.lineage(owner)
    host.states[owner] = admit_run(
        host.states[owner],
        RunInvocation(
            context_id=owner,
            run_id=route.execution.run_id,
            operation_id=OperationId("smtp-admission"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(host.states[owner]),
        system_recovery_ceiling=3,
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


class HostDeliveryRuntime:
    def __init__(self, host):
        self.host = host
        self.files = {}

    async def current(self, context_id):
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id):
        return self.host.states[context_id]

    def new_deadline(self):
        return actor_test_deadline()

    def command_time(self):
        return OccurredAt(10)

    async def submit(self, context_id, command, *, deadline):
        async with self.host.coordinator.hold():
            return await self.host.commit(context_id, command)

    async def read(self, context_id, record):
        return self.files[(context_id, record.resource_id)]


async def queue_email(host, route, selection, message, policy, *, attachments=()):
    definitions = context_command_definitions(
        ExecutionConfig(runtime_operation_timeout_seconds=5),
        message_definitions=context_message_registry(),
        skill_is_effective=no_effective_skills,
        delivery_policies=lambda provider, *, state, target: policy,
    )
    host.definitions = {str(definition.name): definition for definition in definitions}
    owner = route.execution.context_id
    state = host.states[owner]
    host.states[owner] = state.model_copy(
        update={
            "communication": merge_communication_states(
                state.communication, operator_channel_state(str(owner))
            )
        }
    )
    channel = context_operator_channel(host.states[owner].communication, owner)
    if channel is None:
        raise AssertionError("Email delivery requires the canonical operator Channel")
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
                        channel_id=channel.definition.channel_id,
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
                data=PostCommunicationMessage(
                    channel_id=channel.definition.channel_id,
                    sender_endpoint_id=run_by_id(
                        host.states[owner], route.execution.run_id
                    ).responsible_endpoint_id,
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text=message.text
                    ),
                    attachments=attachments,
                    message_id=MessageId("smtp-queued-message"),
                    occurred_at=OccurredAt(4),
                    reply_to=None,
                    origin=None,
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
    return next(
        item
        for item in host.states[owner].delivery.deliveries
        if item.message_id == MessageId("smtp-queued-message")
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "change",
    ["renewed", "sign_in_record_changed", "signed_in_again", "signed_out", "revoked"],
)
async def test_retained_email_authority_follows_the_microsoft_sign_in(tmp_path, change):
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
        target = queued.provider_target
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
            async def current(self, context_id):
                return (await self.snapshot(context_id)).current_view()

            async def snapshot(self, context_id):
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
                await source.access(MicrosoftMailResource.OUTLOOK)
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


def register_report_attachment(runtime, owner, content):
    resource_id = ResourceId("smtp-report")
    digest = ResourceDigest(sha256(content).hexdigest())
    resource = ResourceRecord(
        resource_id=resource_id,
        digest=digest,
        size=ByteCount(len(content)),
        media_type=MediaType("text/plain"),
        locator=canonical_resource_locator(digest),
    )
    state = runtime.host.states[owner]
    runtime.host.states[owner] = state.model_copy(
        update={
            "resources": state.resources.model_copy(update={"records": (resource,)})
        }
    )
    runtime.files[(owner, resource_id)] = content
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
        attachment = register_report_attachment(
            runtime, route.execution.context_id, original
        )
        queued = await queue_email(
            host, route, selection, message, policy, attachments=(attachment,)
        )
        assert queued.phase is DeliveryPhase.PENDING
        transport = ContextTransportPreparation(
            instance_state=lambda: host.state,
            instance_policies=lambda provider: policy,
            targets=ContextDeliveryTargets(runtime),
            configurations=host.queries,
            coordinator=host.coordinator,
        )

        async def no_secret_content(state, run_id):
            raise AssertionError("The frozen message body carries no secret references")

        providers = ProductionProviderDeliveryPortResolver(
            im=None, email=port, gateway_specs=()
        )
        executor = DurableDeliveryExecutor(
            runtime=runtime,
            providers=providers,
            resources=runtime,
            delivery_policies=lambda provider, *, state, target: policy,
            prepare_delivery=transport.prepare,
            secret_resolvers=no_secret_content,
        )
        active = asyncio.create_task(executor.catch_up(route.execution.context_id))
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
        delivered = host.states[route.execution.context_id].delivery.require(
            queued.delivery_id
        )
        assert delivered.phase is DeliveryPhase.SUCCEEDED
        assert delivered.completed_attempts == 1
        assert delivered.message_id == queued.message_id
        sent = smtp.accepted_messages[0]
        assert sent.recipients == (
            "to@example.test",
            "cc@example.test",
            "bcc@example.test",
        )
        assert delivered.provider_receipt.receipt_id == str(sent.parsed["Message-Id"])
        assert sent.subject == message.subject
        assert message.text in sent.raw.decode()
        assert sent.parsed["Bcc"] is None
        (file,) = (
            part for part in sent.parsed.walk() if part.get_filename() is not None
        )
        assert file.get_filename() == "report.txt"
        assert file.get_payload(decode=True) == original
        await executor.catch_up(route.execution.context_id)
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
            targets=ContextDeliveryTargets(runtime),
            configurations=host.queries,
            coordinator=host.coordinator,
        )

        async def no_secret_content(state, run_id):
            raise AssertionError("This queued body has no secret substitutions")

        executor = DurableDeliveryExecutor(
            runtime=runtime,
            providers=ProductionProviderDeliveryPortResolver(
                im=None, email=port, gateway_specs=()
            ),
            resources=runtime,
            delivery_policies=lambda provider, *, state, target: policy,
            prepare_delivery=transport.prepare,
            secret_resolvers=no_secret_content,
        )
        try:
            queued = await queue_email(host, route, selection, message, policy)
            await executor.catch_up(owner)
            delivery = host.states[owner].delivery.require(queued.delivery_id)
            assert delivery.completed_attempts == 1
            assert delivery.last_error is not None
            assert delivery.last_error.category is category
            assert delivery.last_error.possibly_delivered is False
            assert not smtp.accepted_messages
            if category is DeliveryErrorCategory.TRANSPORT_UNAVAILABLE:
                assert delivery.phase is DeliveryPhase.RETRY_WAIT
                assert delivery.abandon_reason is None
                return
            assert delivery.phase is DeliveryPhase.ABANDONED
            assert delivery.abandon_reason is DeliveryAbandonReason.TERMINAL_FAILURE
            (abandoned,) = (
                fact
                for _, _, fact in host.committed_messages.values()
                if fact.meta.name == DELIVERY_ABANDONED
            )
            notice = project_delivery_failure(abandoned, AgentViewContext())
            assert reply in notice.data["error_detail"]
            assert notice.data["outcome_note"] is None
            await executor.catch_up(owner)
            assert host.states[owner].delivery.require(queued.delivery_id) == delivery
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
        await port.send_delivery(
            route=route,
            account=selection.account,
            credential_selection=selection.secret_selection,
            message=message,
            attachments=(),
        )
        assert smtp.accepted_connections == 1
        assert len(smtp.accepted_messages) == 1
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
        assert queued.phase is DeliveryPhase.PENDING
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
                            endpoint_id=run_by_id(
                                before, route.execution.run_id
                            ).responsible_endpoint_id,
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
        assert revised.delivery.require(queued.delivery_id) == queued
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
            targets=ContextDeliveryTargets(runtime),
            configurations=host.queries,
            coordinator=host.coordinator,
        )

        async def no_secret_content(state, run_id):
            raise AssertionError("This queued body has no secret substitutions")

        executor = DurableDeliveryExecutor(
            runtime=runtime,
            providers=ProductionProviderDeliveryPortResolver(
                im=None, email=port, gateway_specs=()
            ),
            resources=runtime,
            delivery_policies=lambda provider, *, state, target: policy,
            prepare_delivery=transport.prepare,
            secret_resolvers=no_secret_content,
        )
        try:
            await executor.catch_up(owner)
            delivered = host.states[owner].delivery.require(queued.delivery_id)
            assert delivered.message_id == queued.message_id
            assert delivered.provider_target == queued.provider_target
            assert delivered.completed_attempts == 1
            if blocker == "recipient":
                assert delivered.phase is DeliveryPhase.ABANDONED, delivered
                assert delivered.last_error is not None
                assert "PermissionDeniedError" in delivered.last_error.detail
                assert reads == []
                assert smtp.accepted_connections == 0
                assert smtp.data_exchanges_begun == 0
                assert smtp.accepted_messages == ()
            else:
                assert delivered.phase is DeliveryPhase.SUCCEEDED, delivered
                assert reads
                assert len(smtp.accepted_messages) == 1
                assert smtp.accepted_messages[0].recipients == tuple(
                    address.address
                    for address in (*message.to, *message.cc, *message.bcc)
                )
                assert smtp.accepted_messages[0].subject == message.subject
                assert delivered.provider_receipt is not None
            await executor.catch_up(owner)
            assert host.states[owner].delivery.require(queued.delivery_id) == delivered
            assert len(smtp.accepted_messages) == (0 if blocker == "recipient" else 1)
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
            async with host.coordinator.hold():
                await host.commit(
                    owner,
                    Command(
                        command_id=CommandId("smtp-provenance-attempt"),
                        name=START_ATTEMPT,
                        data=StartDeliveryAttempt(
                            delivery_id=queued.delivery_id,
                            attempt=AttemptOrdinal(1),
                            message_id=MessageId("smtp-provenance-attempt"),
                            occurred_at=OccurredAt(8),
                        ),
                    ),
                )
        reference = NativeDeliveryReference(
            context_id=owner,
            delivery_id=queued.delivery_id,
            message_id=queued.message_id,
            attempt=AttemptOrdinal(1),
            endpoint_id=queued.endpoint_id,
            provider_target=queued.provider_target,
        )
        if altered == "attempt":
            reference = reference.model_copy(update={"attempt": AttemptOrdinal(2)})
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
                    "provider_target": queued.provider_target.model_copy(
                        update={"subject": "Replaced subject"}
                    )
                }
            )
        elif altered == "payload":
            message = message.model_copy(
                update={"cc": (EmailAddress(address="another@example.test"),)}
            )
        before = host.states[owner].delivery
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
            assert host.states[owner].delivery == before
            assert reads == []
            assert smtp.accepted_connections == 0
            assert smtp.data_exchanges_begun == 0
            assert smtp.accepted_messages == ()
        finally:
            await port.aclose()
