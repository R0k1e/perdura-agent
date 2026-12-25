"""Native IM attachment, activation and ingress over actual Actor/SQLite owners."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import dataclass

import pytest
from helpers.im_delivery import require_fixture_im_account
from helpers.native_active_run import admit_active_run
from helpers.native_im_run import NativeIMRuntime, native_im_run
from helpers.native_run_operation_boundary import NativeProviderContext
from helpers.prepared_communication import prepared_channel, prepared_provider_call
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.channel import (
    ChannelOperation,
    IMSessionBindingStatus,
    SentMessageDeliveryState,
)
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.delivery import (
    DeliveryErrorCategory,
    DeliveryPolicy,
    ProviderDeliveryError,
    ProviderDeliveryFailure,
)
from perdura.abi.plugin.endpoint import context_endpoint_id, im_session_endpoint_id
from perdura.abi.plugin.gateway import (
    IM_UNTITLED_CONVERSATION_LABEL,
    GatewayProfile,
    GatewaySession,
    GatewaySessionId,
    IMAccountPermissionIdentity,
    IMActivationNextAction,
    IMActivationResult,
    IMActivationStatus,
    IMDiscoveredSession,
    IMEvent,
    IMMessageRef,
    IMProviderSpec,
    IMSendRequest,
    IMSendResult,
    IMSendStatus,
    gateway_profile_id,
)
from perdura.abi.plugin.im_profile import IMPluginConfig, IMPluginProfileConfig
from perdura.abi.plugin.interaction import Interaction
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    PermissionRulesDraft,
)
from perdura.abi.tool.handle_ready import IMActivationDelivery, IMActivationIdentity
from perdura.app.context_permission_rules import materialize_permission_rules
from perdura.app.delivery_executor import (
    ContextDeliveryResourceReader,
    DurableDeliveryExecutor,
)
from perdura.app.gateway_ingress_use_cases import (
    CommunicationIngressService,
    normalize_im_event,
)
from perdura.app.gateway_session_use_cases import GatewaySessionUseCases
from perdura.app.im_delivery_use_cases import IMDeliveryUseCases
from perdura.app.native_delivery_reference import NativeDeliveryReference
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.infra.runtime.provider_delivery import (
    ProductionProviderDeliveryPortResolver,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    ChannelName,
    ImEndpointDescriptor,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.queries import messages_for_channel
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.security_commands import ChangeContextPermissions
from perdura.kernel.delivery.models import DeliveryPhase
from perdura.kernel.execution.inference_prompt import render_inference_prompt
from perdura.kernel.instance.gateways import (
    REGISTER_GATEWAY_SESSION,
    UPDATE_GATEWAY_SESSION,
)
from perdura.kernel.messaging.command import Command
from perdura.plugins.builtin.im.execution_provider import IMExecutionProvider
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
)

_PLATFORM = "telegram"
_CHAT = "chat-9"
_DELIVERY_POLICY = DeliveryPolicy(timeout_seconds=5, max_attempts=1, backoff_seconds=())
_GREETING_IDENTITY = "im-verification-greeting:0"
_IDENTITY = IMAccountPermissionIdentity(
    principal="synthetic-sdk-sender", service="https://synthetic-im.example.test"
)


def _account():
    return MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.instance(),
        platform=_PLATFORM,
        profile_name="main",
        account_identity=_IDENTITY.principal,
        service_identity=_IDENTITY.service,
    )


def _session_policy(provider, *, state, target):
    if provider not in {"dashboard", _PLATFORM}:
        raise ValueError(f"This session test did not install provider: {provider}")
    return _DELIVERY_POLICY


@asynccontextmanager
async def _scenario(root):
    async with native_im_run(root, delivery_policies=_session_policy) as runtime:
        await _grant_session_authority(runtime)
        yield runtime


async def _grant_session_authority(runtime):
    account = _account()
    peer = MessagingCounterpartPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        account=account,
        counterpart_kind=MessagingCounterpartKind.CHAT,
        counterpart_id=_CHAT,
    )
    command_id = CommandId("native-im-exact-account")
    state = runtime.context
    permissions = materialize_permission_rules(
        PermissionRulesDraft.model_validate(
            {
                "rules": [
                    {
                        "object": target.model_dump(mode="json"),
                        "level": "read_write",
                        "lifetime": "continuing",
                    }
                    for target in (account, peer)
                ]
            }
        ),
        context_id=runtime.context_id,
        goal_epoch=state.record.permission_goal_epoch,
        command_id=command_id,
    )
    await runtime.submit(
        runtime.context_id,
        Command(
            command_id=command_id,
            name=CommandName("context.change_permissions"),
            data=ChangeContextPermissions(
                context_id=runtime.context_id,
                expected_revision=state.record.revision,
                permissions=permissions,
                edit_intent_digest=None,
                message_id=MessageId("native-im-permissions-changed"),
                occurred_at=OccurredAt(9),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("native-im-fixture-operator"),
                ),
            ),
        ),
        deadline=runtime.new_deadline(),
    )


async def _channel(runtime, operation, arguments, *, suffix):
    executor = await runtime.executor(operation, arguments, suffix)
    return await prepared_channel(
        executor,
        operation,
        arguments,
        context=_activation_step(executor, runtime.sessions),
    )


async def _attach_session(runtime, *, suffix, title="", display_name=""):
    result = await _channel(
        runtime,
        ChannelOperation.ATTACH_IM_SESSION.value,
        {
            "platform": _PLATFORM,
            "name": "main",
            "chat_id": _CHAT,
            "title": title,
            "display_name": display_name,
        },
        suffix=suffix,
    )
    return str(result["channel_id"])


@dataclass
class _ActivationStep(NativeProviderContext):
    gateway_sessions: object
    runtime_config: ProjectedRuntimeConfigService

    @property
    def im_operations(self):
        return self

    def bound_account_permission_identity(self, *, profile_id, owner):
        expected_owner = IMProfileOwner.instance()
        if owner != expected_owner or profile_id != gateway_profile_id(
            expected_owner, _PLATFORM, "main"
        ):
            raise PermissionError("This SDK peer did not bind that account")
        return _IDENTITY

    async def resolve_runtime_config(
        self, plugin_name: str
    ) -> ProjectedRuntimeConfigService:
        if plugin_name != _PLATFORM:
            raise LookupError(f"This activation fixture did not admit {plugin_name}")
        return self.runtime_config


def _activation_step(executor, sessions) -> _ActivationStep:
    configuration = IMPluginConfig(
        profiles=(
            IMPluginProfileConfig(
                name="main", enabled=True, account_identity=_IDENTITY
            ),
        )
    )
    return _ActivationStep(
        executor,
        sessions,
        ProjectedRuntimeConfigService(
            payload=configuration.model_dump(mode="python"),
            secret_value_reader=lambda: {},
            value_sources=(
                PluginConfigValueSource(
                    field_name="profiles",
                    entry_key="main",
                    owner_kind=OwnerScopeKind.INSTANCE,
                ),
            ),
        ),
    )


@dataclass(frozen=True)
class _ActivationCall:
    operation_id: OperationId
    delivery: IMActivationDelivery


_ACTIVATION_ARGUMENTS = {
    "platform": _PLATFORM,
    "name": "main",
    "chat_id": _CHAT,
    "greeting": "Ready to chat.",
}


async def _activation_call(runtime, *, suffix):
    """One recorded activation call; preparing it again replays that call."""

    return await runtime.executor(
        "im.activate_for_context", dict(_ACTIVATION_ARGUMENTS), suffix
    )


async def _activate_main_profile(runtime, *, suffix=None, call=None):
    arguments = dict(_ACTIVATION_ARGUMENTS)
    executor = call or await _activation_call(runtime, suffix=suffix)
    address = await prepared_provider_call(
        IMExecutionProvider(_NoGatewaySpecs()),
        arguments,
        _activation_step(executor, runtime.sessions),
    )
    operation_id = OperationId(str(address["operation_id"]))
    activation = runtime.context.operations.require(operation_id)
    assert activation.outcome is None
    assert activation.result is None
    identity = IMActivationIdentity.model_validate(
        activation.request.arguments["identity"]
    )
    assert identity.delivery is not None
    return _ActivationCall(operation_id, identity.delivery)


async def _listed_main_sessions(runtime, *, suffix):
    arguments = {"platform": _PLATFORM, "name": "main"}
    executor = await runtime.executor("im.list_sessions", arguments, suffix)
    rows = await prepared_provider_call(
        IMExecutionProvider(_NoGatewaySpecs()),
        arguments,
        _activation_step(executor, runtime.sessions),
    )
    return tuple(IMDiscoveredSession.model_validate(row) for row in rows)


def _messages_posted_by_run(runtime, channel_id, *, limit=10):
    return messages_for_channel(
        runtime.context.communication,
        ChannelId(channel_id),
        limit=limit,
        sender_endpoint_id=context_endpoint_id(runtime.context_id),
    ).messages


def _greeting_deliveries(runtime, channel_id):
    posted = {
        message.message_id for message in _messages_posted_by_run(runtime, channel_id)
    }
    return tuple(
        record.phase
        for record in runtime.context.delivery.deliveries
        if record.message_id in posted
    )


async def _post_owned_message(runtime, *, call, channel_id, identity, text):
    return await call.post_owned_message(
        channel_id=channel_id, identity=identity, text=text, account=_account()
    )


async def _prepared(state, target):
    """Tests start the provider adapter explicitly."""


async def _no_secrets(state, run_id):
    raise AssertionError("Greeting cases carry no secret references")


async def _settle_deliveries(runtime, transport):
    spec = IMProviderSpec(
        platform=_PLATFORM,
        connect_tool_name="connect",
        connect_description="test provider",
        connect_signature="",
        delivery_policy=_DELIVERY_POLICY,
    )
    await DurableDeliveryExecutor(
        runtime=runtime,
        providers=ProductionProviderDeliveryPortResolver(
            im=transport, email=_UnusedEmail(), gateway_specs=(spec,)
        ),
        resources=ContextDeliveryResourceReader(runtime),
        delivery_policies=_session_policy,
        prepare_delivery=_prepared,
        secret_resolvers=_no_secrets,
    ).catch_up(runtime.context_id)


class _UnusedEmail:
    async def send_delivery(self, **arguments):
        raise AssertionError("IM greeting cannot use email")


def _profile(connection: str) -> GatewayProfile:
    return GatewayProfile(
        profile_id=gateway_profile_id(IMProfileOwner.instance(), _PLATFORM, connection),
        owner=IMProfileOwner.instance(),
        platform=_PLATFORM,
        connection_name=connection,
    )


def _session(
    connection: str, chat: str = _CHAT, *, title: str = "", display_name: str = ""
) -> GatewaySession:
    return GatewaySession(
        session_id=GatewaySessionId(
            str(im_session_endpoint_id(_PLATFORM, connection, chat))
        ),
        profile_id=_profile(connection).profile_id,
        platform=_PLATFORM,
        connection_name=connection,
        title=title,
        display_name=display_name,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("title", "display_name", "expected_name"),
    [
        ("", "Alice Chen", "Alice Chen"),
        ("Project Alpha", "Alice Chen", "Project Alpha"),
        ("", "", IM_UNTITLED_CONVERSATION_LABEL),
    ],
)
async def test_an_attached_session_records_a_readable_name_not_its_own_route(
    tmp_path,
    title,
    display_name,
    expected_name,
) -> None:
    async with _scenario(tmp_path) as runtime:
        await runtime.configure(
            _profile("main"), chat_id=_CHAT, title=title, display_name=display_name
        )
        result = await _activate_main_profile(runtime, suffix="first")
        channel_id = result.delivery.channel_id
        attached = runtime.context.communication.endpoint(
            im_session_endpoint_id(_PLATFORM, "main", _CHAT)
        ).endpoint
        descriptor = attached.descriptor
        assert isinstance(descriptor, ImEndpointDescriptor)
        assert descriptor.name == expected_name
        assert descriptor.platform == _PLATFORM
        assert descriptor.connection == "main"
        assert descriptor.name != str(attached.endpoint_id)
        channel = next(
            item
            for item in runtime.context.communication.channels
            if item.definition.channel_id == ChannelId(channel_id)
        )
        assert channel.definition.name == ChannelName(expected_name)
        assert descriptor.owner_context_id == runtime.context_id
        assert descriptor.profile_id == _profile("main").profile_id
        assert descriptor.profile_owner == IMProfileOwner.instance()
        assert runtime.sessions.sessions()[0].session_id == im_session_endpoint_id(
            _PLATFORM, "main", _CHAT
        )


@pytest.mark.anyio
async def test_later_runs_share_context_attachment_without_cross_context_takeover(
    tmp_path,
):
    async with _scenario(tmp_path) as runtime:
        profile = _profile("main")
        await runtime.configure(profile, chat_id=_CHAT)
        first_channel = await _attach_session(runtime, suffix="first")
        await runtime.start_later_code("later-owner-code")
        second_channel = await _attach_session(runtime, suffix="second")
        assert second_channel == first_channel
        foreign_id, foreign_admission, foreign_claim = await admit_active_run(
            runtime.opened, key="foreign-context"
        )
        foreign = NativeIMRuntime(
            runtime.opened, runtime.root, foreign_id, foreign_admission, foreign_claim
        )
        await _grant_session_authority(foreign)
        await _attach_session(foreign, suffix="foreign")
        foreign_before = foreign.context
        owner_before = runtime.context
        ingress = CommunicationIngressService(
            runtime,
            sessions=runtime.sessions,
            owner_context_id=runtime.context_id,
            approval_grants=HostApprovalGrants(),
            always_allow=None,
        )
        result = await ingress.ingest(
            normalize_im_event(
                profile,
                IMEvent(
                    chat_id=_CHAT,
                    sender_id="user-1",
                    sender_name="User",
                    title="Project Alpha",
                    display_name="Alice Chen",
                    text="hello",
                    message_id="provider-1",
                    raw={},
                ),
                occurred_at=OccurredAt(60),
            )
        )
        assert result.route_count == 1
        assert result.submitted_effect_count == 1
        posted = PostCommunicationMessage.model_validate(
            runtime.context_commands[-1][1].data
        )
        assert str(posted.channel_id) == second_channel
        assert foreign.context == foreign_before
        assert (
            len(runtime.context.communication.all_messages())
            == len(owner_before.communication.all_messages()) + 1
        )
        assert runtime.sessions.profiles() == (profile,)
        assert runtime.sessions.sessions()[0].title == "Project Alpha"
        assert runtime.sessions.sessions()[0].display_name == "Alice Chen"


@pytest.mark.anyio
async def test_a_listed_session_states_its_attachment_to_the_reading_context(
    tmp_path,
) -> None:
    """IM-SES-001: an attached session lists as attached, with its channel."""
    async with _scenario(tmp_path) as runtime:
        await runtime.configure(_profile("main"), chat_id=_CHAT, title="Project Alpha")
        (before,) = await _listed_main_sessions(runtime, suffix="list-before")
        channel_id = await _attach_session(runtime, suffix="attach")
        (after,) = await _listed_main_sessions(runtime, suffix="list-after")
        assert (before.status, before.channel_id, before.owner_context_id) == (
            IMSessionBindingStatus.DISCOVERED.value,
            None,
            None,
        )
        assert (after.status, after.channel_id, after.owner_context_id) == (
            IMSessionBindingStatus.ATTACHED.value,
            channel_id,
            str(runtime.context_id),
        )


@pytest.mark.anyio
async def test_a_first_activation_states_the_greeting_delivery_as_pending(
    tmp_path,
) -> None:
    """IM-ACT-003: a posted greeting the provider has not settled is not a failure."""
    async with _scenario(tmp_path) as runtime:
        await runtime.configure(_profile("main"), chat_id=_CHAT, title="Project Alpha")
        result = await _activate_main_profile(runtime, suffix="first")
        posted = _messages_posted_by_run(runtime, result.delivery.channel_id)
        assert _greeting_deliveries(runtime, result.delivery.channel_id) == (
            DeliveryPhase.PENDING,
        )
        operation = runtime.context.operations.require(result.operation_id)
        assert operation.outcome is None
        assert operation.result is None
        assert operation.error is None
        assert result.delivery.session_id == _CHAT
        assert result.delivery.message_id == posted[0].message_id


@pytest.mark.anyio
async def test_a_run_reads_the_delivery_of_the_message_it_owns_by_identity(
    tmp_path,
) -> None:
    """IM-ACT-006: an owned Message is found by identity, per Context and call."""
    async with _scenario(tmp_path) as runtime:
        await runtime.configure(_profile("main"), chat_id=_CHAT, title="Project Alpha")
        own = await _activation_call(runtime, suffix="first")
        result = await _activate_main_profile(runtime, call=own)
        pending = own.owned_message_delivery(
            channel_id=result.delivery.channel_id, identity=_GREETING_IDENTITY
        )
        await _settle_deliveries(runtime, _GreetingTransport(runtime))
        delivered = own.owned_message_delivery(
            channel_id=result.delivery.channel_id, identity=_GREETING_IDENTITY
        )
        foreign_id, foreign_admission, foreign_claim = await admit_active_run(
            runtime.opened, key="foreign-owner"
        )
        foreign = NativeIMRuntime(
            runtime.opened, runtime.root, foreign_id, foreign_admission, foreign_claim
        )
        other = await foreign.executor(
            "im.activate_for_context",
            {"platform": _PLATFORM, "name": "main"},
            "read-other",
        )
        assert pending is not None and delivered is not None
        assert str(pending.message_id) == result.delivery.message_id
        assert pending.state is SentMessageDeliveryState.PENDING
        assert delivered.state is SentMessageDeliveryState.DELIVERED
        assert (
            other.owned_message_delivery(
                channel_id=result.delivery.channel_id, identity=_GREETING_IDENTITY
            )
            is None
        )
        assert (
            own.owned_message_delivery(
                channel_id=result.delivery.channel_id, identity="unposted"
            )
            is None
        )


@pytest.mark.anyio
async def test_an_owned_message_is_posted_once_under_its_identity(tmp_path) -> None:
    """IM-ACT-007: one identity is one Message, whatever a later post carries."""
    async with _scenario(tmp_path) as runtime:
        await runtime.configure(_profile("main"), chat_id=_CHAT, title="Project Alpha")
        channel_id = await _attach_session(runtime, suffix="attach")
        messages_before = len(runtime.context.communication.all_messages())
        call = await runtime.executor(
            "im.activate_for_context", {"platform": _PLATFORM, "name": "main"}, "post"
        )
        first = await _post_owned_message(
            runtime, call=call, channel_id=channel_id, identity="notice", text="first"
        )
        second = await _post_owned_message(
            runtime, call=call, channel_id=channel_id, identity="notice", text="second"
        )
        assert second.message_id == first.message_id
        assert len(runtime.context.communication.all_messages()) == messages_before + 1
        assert len(_messages_posted_by_run(runtime, channel_id)) == 1


@pytest.mark.anyio
async def test_channel_traffic_does_not_make_activation_post_a_second_greeting(
    tmp_path,
) -> None:
    """IM-ACT-007: the greeting is found by identity, not in a history window."""
    async with _scenario(tmp_path) as runtime:
        await runtime.configure(_profile("main"), chat_id=_CHAT, title="Project Alpha")
        call = await _activation_call(runtime, suffix="first")
        first = await _activate_main_profile(runtime, call=call)
        for index in range(60):
            await _channel(
                runtime,
                ChannelOperation.SEND.value,
                {
                    "channel_id": first.delivery.channel_id,
                    "text": f"update {index}",
                    "reply_to_message_id": "",
                    "files": [],
                },
                suffix=f"traffic-{index}",
            )
        second = await _activate_main_profile(runtime, call=call)
        assert second.delivery.message_id == first.delivery.message_id
        assert (
            len(_messages_posted_by_run(runtime, first.delivery.channel_id, limit=100))
            == 61
        )


@pytest.mark.anyio
async def test_a_retry_before_the_delivery_settles_is_still_pending(tmp_path) -> None:
    """IM-ACT-004: a replayed call demands the evidence the first one demands."""
    async with _scenario(tmp_path) as runtime:
        await runtime.configure(_profile("main"), chat_id=_CHAT, title="Project Alpha")
        call = await _activation_call(runtime, suffix="first")
        first = await _activate_main_profile(runtime, call=call)
        second = await _activate_main_profile(runtime, call=call)
        assert runtime.context.operations.require(first.operation_id).outcome is None
        assert runtime.context.operations.require(second.operation_id).outcome is None
        assert second.delivery.message_id == first.delivery.message_id
        assert len(_messages_posted_by_run(runtime, first.delivery.channel_id)) == 1


@pytest.mark.anyio
async def test_activation_is_connected_once_the_provider_acknowledged_the_greeting(
    tmp_path,
) -> None:
    """IM-ACT-004: connected is the provider's acknowledgement, on any replay."""
    async with _scenario(tmp_path) as runtime:
        await runtime.configure(_profile("main"), chat_id=_CHAT, title="Project Alpha")
        transport = _GreetingTransport(runtime)
        call = await _activation_call(runtime, suffix="first")
        first = await _activate_main_profile(runtime, call=call)
        await _settle_deliveries(runtime, transport)
        second = await _activate_main_profile(runtime, call=call)
        assert _greeting_deliveries(runtime, first.delivery.channel_id) == (
            DeliveryPhase.SUCCEEDED,
        )
        assert (
            runtime.context.operations.require(first.operation_id).outcome
            is OperationOutcome.SUCCEEDED
        )
        await _settle_deliveries(runtime, transport)
        completed = runtime.context.operations.require(second.operation_id)
        assert completed.outcome is OperationOutcome.SUCCEEDED
        assert completed.result is not None
        result = IMActivationResult.model_validate(completed.result.value)
        assert result.status is IMActivationStatus.CONNECTED
        assert result.next_action is IMActivationNextAction.USE_ATTACHED_SESSION
        assert result.verification_delivered is True
        assert result.context_addressable is True
        assert result.verification_message_id == first.delivery.message_id
        assert second.delivery.message_id == first.delivery.message_id
        assert len(transport.sent) == 1
        assert len(_messages_posted_by_run(runtime, first.delivery.channel_id)) == 1


@pytest.mark.anyio
async def test_an_abandoned_greeting_is_reported_with_its_cause_and_retried(
    tmp_path,
) -> None:
    """IM-ACT-005: an abandoned greeting is never reported as connected."""
    async with _scenario(tmp_path) as runtime:
        await runtime.configure(_profile("main"), chat_id=_CHAT, title="Project Alpha")
        transport = _GreetingTransport(runtime, failure="provider is down")
        first = await _activate_main_profile(runtime, suffix="first")
        await _settle_deliveries(runtime, transport)
        abandoned = runtime.context.delivery.deliveries[0]
        second = await _activate_main_profile(runtime, suffix="second")
        assert abandoned.phase is DeliveryPhase.ABANDONED
        assert abandoned.last_error is not None
        original = runtime.context.operations.require(first.operation_id)
        assert original.outcome is OperationOutcome.FAILED
        assert original.error is not None
        assert (
            original.error.details["verification_error_type"]
            == abandoned.last_error.category.value
        )
        assert (
            original.error.details["verification_error"] == abandoned.last_error.detail
        )
        assert (
            original.error.details["verification_possibly_delivered"]
            is abandoned.last_error.possibly_delivered
        )
        assert runtime.context.operations.require(second.operation_id).outcome is None
        assert second.delivery.message_id != first.delivery.message_id
        assert set(_greeting_deliveries(runtime, first.delivery.channel_id)) == {
            DeliveryPhase.ABANDONED,
            DeliveryPhase.PENDING,
        }
        assert len(_messages_posted_by_run(runtime, first.delivery.channel_id)) == 2
        transport.failure = ""
        await _settle_deliveries(runtime, transport)
        replacement = runtime.context.operations.require(second.operation_id)
        assert replacement.outcome is OperationOutcome.SUCCEEDED
        assert replacement.result is not None
        result = IMActivationResult.model_validate(replacement.result.value)
        assert result.status is IMActivationStatus.CONNECTED
        assert result.verification_message_id == second.delivery.message_id
        assert (
            runtime.context.operations.require(first.operation_id).outcome
            is OperationOutcome.FAILED
        )
        assert len(transport.sent) == 2


@pytest.mark.anyio
async def test_an_unknown_greeting_outcome_is_not_retried_as_a_new_send(
    tmp_path,
) -> None:
    async with _scenario(tmp_path) as runtime:
        await runtime.configure(_profile("main"), chat_id=_CHAT, title="Project Alpha")
        transport = _GreetingTransport(
            runtime,
            failure="provider acknowledgement was lost",
            possibly_delivered=True,
        )
        call = await _activation_call(runtime, suffix="first")
        first = await _activate_main_profile(runtime, call=call)
        await _settle_deliveries(runtime, transport)
        second = await _activate_main_profile(runtime, call=call)
        assert second.delivery.message_id == first.delivery.message_id
        await _settle_deliveries(runtime, transport)
        for call in (first, second):
            operation = runtime.context.operations.require(call.operation_id)
            assert operation.outcome is OperationOutcome.OUTCOME_UNKNOWN
            assert operation.error is not None
            assert operation.error.details["verification_possibly_delivered"] is True
            assert operation.error.details["verification_error"] == transport.failure
        assert len(transport.sent) == 1
        assert len(_messages_posted_by_run(runtime, first.delivery.channel_id)) == 1


@pytest.mark.anyio
async def test_later_ingress_enriches_an_existing_session_fact(tmp_path) -> None:
    async with _scenario(tmp_path) as runtime:
        await runtime.configure(_profile("main"), chat_id=_CHAT)
        await GatewaySessionUseCases(runtime).register(
            _session("main"), operation_id=OperationId("op-register-empty-session")
        )
        await CommunicationIngressService(
            runtime, approval_grants=HostApprovalGrants(), always_allow=None
        ).ingest(
            normalize_im_event(
                _profile("main"),
                IMEvent(
                    chat_id=_CHAT,
                    sender_id="user-1",
                    sender_name="User",
                    title="Project Alpha",
                    display_name="Alice Chen",
                    text="hello",
                    message_id="provider-enrichment-1",
                    raw={},
                ),
                occurred_at=OccurredAt(9.0),
            )
        )
        assert tuple(
            command.name
            for command in runtime.instance_commands
            if command.name in {REGISTER_GATEWAY_SESSION, UPDATE_GATEWAY_SESSION}
        ) == (REGISTER_GATEWAY_SESSION, UPDATE_GATEWAY_SESSION)
        assert runtime.state.gateways.sessions == (
            _session("main", title="Project Alpha", display_name="Alice Chen"),
        )


@pytest.mark.anyio
async def test_catch_up_ingress_yields_the_same_canonical_messages_as_live(tmp_path):
    event = IMEvent(
        chat_id=_CHAT,
        sender_id="user-1",
        sender_name="User",
        text="missed while offline",
        message_id="provider-77",
        source_account_identity=_IDENTITY,
        raw={},
    )
    projections = []
    for location in ("live", "catch-up"):
        async with _scenario(tmp_path / location) as runtime:
            await runtime.configure(_profile("main"), chat_id=_CHAT)
            await _attach_session(runtime, suffix="attach")
            await CommunicationIngressService(
                runtime,
                sessions=runtime.sessions,
                owner_context_id=runtime.context_id,
                approval_grants=HostApprovalGrants(),
                always_allow=None,
            ).ingest_provider_event(_profile("main"), event)
            (command,) = tuple(
                command
                for _, command in runtime.context_commands
                if command.name == POST_MESSAGE
            )
            projections.append(
                (
                    command.command_id,
                    PostCommunicationMessage.model_validate(command.data),
                )
            )
    assert projections[0] == projections[1]
    assert projections[0][1].content == TextMessageContent(
        kind=MessageContentKind.TEXT, text="missed while offline"
    )


@pytest.mark.anyio
async def test_a_reply_refused_as_a_command_is_the_next_input_of_the_one_who_asked(
    tmp_path,
) -> None:
    async with _scenario(tmp_path) as runtime:
        await runtime.configure(_profile("main"), chat_id=_CHAT)
        asked = await _activate_main_profile(runtime, suffix="first")
        await _settle_deliveries(runtime, _GreetingTransport(runtime))
        ingress = CommunicationIngressService(
            runtime,
            sessions=runtime.sessions,
            owner_context_id=runtime.context_id,
            approval_grants=HostApprovalGrants(),
            always_allow=None,
        )
        before = runtime.context.inbox.all_entries()

        async def reply(
            text: str,
            *,
            to: str,
            message_id: str,
            account: IMAccountPermissionIdentity | None = _IDENTITY,
        ) -> None:
            await ingress.ingest_provider_event(
                _profile("main"),
                IMEvent(
                    chat_id=_CHAT,
                    sender_id="user-1",
                    sender_name="User",
                    text=text,
                    message_id=message_id,
                    reply_to_message_id=to,
                    source_account_identity=account,
                    raw={},
                ),
            )

        ours = f"provider-{asked.delivery.message_id}"
        # A command that answers nothing of ours is no news to anyone.
        await reply("/start", to="another-message", message_id="provider-1")
        assert runtime.context.inbox.all_entries() == before
        # Nor is one that an ordinary message of its kind would not get through:
        # from an account the chat is not attached with, or from none.
        other = _IDENTITY.model_copy(update={"principal": "another-account"})
        await reply("/yes", to=ours, message_id="provider-3", account=other)
        await reply("/yes", to=ours, message_id="provider-4", account=None)
        assert runtime.context.inbox.all_entries() == before
        # The provider hands the same reply over twice.
        await reply("/yes, go on", to=ours, message_id="provider-2")
        await reply("/yes, go on", to=ours, message_id="provider-2")

        known = {entry.message_id for entry in before}
        (refusal,) = (
            entry
            for entry in runtime.context.inbox.all_entries()
            if entry.message_id not in known
        )
        origin = runtime.admission.origin
        execution = await runtime.opened.configurations.inference_execution(
            runtime.context, origin.operation_id
        )
        prompt = render_inference_prompt(
            runtime.context,
            execution,
            origin.model_copy(update={"input_message_id": refusal.message_id}),
        ).snapshot
        assert prompt.context_segments is not None
        told = json.loads(
            prompt.context_segments.volatile.rsplit("[Input]\n", 1)[1].splitlines()[0]
        )["input"]
        assert str(asked.delivery.message_id) in told["body"]["item"]
        assert "/" in told["body"]["reason"]
        assert "go on" not in json.dumps(told)


class _NoGatewaySpecs:
    """Activation reads no provider spec; a listing would."""

    def list_gateway_specs(self) -> tuple[IMProviderSpec, ...]:
        return ()

    def require_gateway_spec(self, platform: str) -> IMProviderSpec:
        raise AssertionError(
            f"activation must not read a provider spec; platform={platform!r}"
        )


class _GreetingTransport:
    """The provider SDK edge: the one double below the delivery port."""

    def __init__(
        self, runtime, *, failure: str = "", possibly_delivered: bool = False
    ) -> None:
        self.runtime = runtime
        self.sent: list[IMSendRequest] = []
        self.failure = failure
        self.possibly_delivered = possibly_delivered

    def supports_idempotency(self, provider: str) -> bool:
        del provider
        return False

    async def send_delivery(
        self,
        request: IMSendRequest,
        *,
        context_id: ContextId,
        expected_account: object,
        endpoint_id: str,
        interaction: Interaction | None,
        request_message_id: str,
        profile_id,
        profile_owner,
        native_delivery: NativeDeliveryReference | None = None,
    ) -> IMSendResult:
        del endpoint_id, interaction
        require_fixture_im_account(expected_account, _IDENTITY)
        assert isinstance(expected_account, MessagingAccountPermissionObject)
        assert native_delivery is not None
        await IMDeliveryUseCases(self.runtime.opened.configurations).authorize(
            context_id, expected_account, request.chat_id, native_delivery
        )
        self.sent.append(request)
        if self.failure:
            raise ProviderDeliveryError(
                ProviderDeliveryFailure(
                    category=DeliveryErrorCategory.PROVIDER_REJECTION,
                    detail=self.failure,
                    possibly_delivered=self.possibly_delivered,
                )
            )
        return IMSendResult(
            status=IMSendStatus.SENT,
            message_ref=IMMessageRef(
                chat_id=request.chat_id, message_id=f"provider-{request_message_id}"
            ),
            raw={},
        )
