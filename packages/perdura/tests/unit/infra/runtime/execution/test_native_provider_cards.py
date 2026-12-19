"""Actual IM adapters and ingress over native ContextActor/SQLite communication."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field

import anyio
import httpx
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.native_im_run import NativeIMRuntime, native_im_run
from helpers.native_run_operation_boundary import NativeProviderContext
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.channel import (
    ChannelOperation,
    CommunicationOrigin,
    InteractionRequestLifecycleState,
)
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.email import EmailConnectionId, EmailOutboundMessage
from perdura.abi.plugin.endpoint import dashboard_endpoint_id, im_session_endpoint_id
from perdura.abi.plugin.gateway import (
    CommunicationIngressResult,
    GatewayProfile,
    GatewayProfileId,
    IMAccountPermissionIdentity,
    IMEvent,
    IMProviderSpec,
    IMSendRequest,
    IMSendResult,
    InboundEventRefusalKind,
    IngressQueuesConfig,
    ResolvedMessageAttachment,
    gateway_profile_id,
)
from perdura.abi.plugin.gateway_profile_generation import (
    GatewayProfileFailureStage,
    GatewayProfileRuntimeFailure,
    GatewayProfileRuntimeReady,
    GatewayProfileRuntimeStatus,
    GatewayProfileRuntimeStopped,
)
from perdura.abi.plugin.im_profile import IMPluginConfig, IMPluginProfileConfig
from perdura.abi.plugin.interaction import FormInteraction, Interaction
from perdura.abi.plugin.interaction_protocol import (
    ChooseOneResponse,
    ConfirmationResponse,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.abi.plugin.resource import MediaType
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.app.context_permission_rules import materialize_permission_rules
from perdura.app.delivery_executor import (
    ContextDeliveryResourceReader,
    DurableDeliveryExecutor,
)
from perdura.app.gateway_ingress_use_cases import CommunicationIngressService
from perdura.app.im_delivery_use_cases import IMDeliveryUseCases
from perdura.app.interaction_rendering import render_interaction_request
from perdura.app.interaction_use_cases import interaction_request_lifecycle
from perdura.app.native_delivery_reference import NativeDeliveryReference
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.infra.runtime.gateway.im_adapter_coordinator import IMAdapterRuntime
from perdura.infra.runtime.provider_delivery import (
    ProductionProviderDeliveryPortResolver,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    DirectDeliveryTarget,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.queries import interaction_response_for
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.security_commands import ChangeContextPermissions
from perdura.kernel.delivery.models import DeliveryPhase
from perdura.kernel.messaging.command import Command
from perdura.plugins.builtin.feishu import adapter as feishu_adapter
from perdura.plugins.builtin.feishu.adapter import FeiShuAdapter
from perdura.plugins.builtin.feishu.sdk_import import attr as _feishu_attr
from perdura.plugins.builtin.telegram.adapter import TelegramAdapter
from perdura.plugins.builtin.telegram.provider import build_provider_declaration
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from perdura.primitive.object_identity import ObjectKind, is_short_object_id

P2CardActionTrigger = _feishu_attr(
    "event.callback.model.p2_card_action_trigger.P2CardActionTrigger"
)

_PLATFORM = "telegram"
_FEISHU = "feishu"
_CHAT = "chat-9"
_DELIVERY_POLICY = DeliveryPolicy(timeout_seconds=5, max_attempts=1, backoff_seconds=())


@dataclass
class _CardContext(NativeProviderContext):
    platform: str
    runtime_config: ProjectedRuntimeConfigService
    account: MessagingAccountPermissionObject

    @property
    def im_operations(self):
        return self

    def bound_account_permission_identity(self, *, profile_id, owner):
        if owner != self.account.owner or profile_id != gateway_profile_id(
            self.account.owner, self.account.platform, self.account.profile_name
        ):
            raise PermissionError("The connected adapter did not bind that account")
        return IMAccountPermissionIdentity(
            principal=self.account.account_identity,
            service=self.account.service_identity,
        )

    async def resolve_runtime_config(self, plugin_name: str):
        if plugin_name != self.platform:
            raise LookupError("The card fixture did not acquire that provider")
        return self.runtime_config


async def _card_context(runtime, executor):
    (profile,) = tuple(item for item in runtime.sessions.profiles() if not item.retired)
    if profile.platform == _FEISHU:
        identity = _feishu_adapter_without_a_socket().permission_identity
    else:
        api = _TelegramBotApi()
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                "perdura.plugins.builtin.telegram.adapter.host_configured_client",
                lambda _egress, _url, **_kwargs: httpx.AsyncClient(
                    transport=httpx.MockTransport(api.handle)
                ),
            )
            adapter = TelegramAdapter(
                egress=host_configured_egress, token="test-token", poll_timeout=0
            )
            await adapter.connect()
            try:
                identity = adapter.permission_identity
            finally:
                await adapter.disconnect()
    config = IMPluginConfig(
        profiles=(
            IMPluginProfileConfig(
                name=profile.connection_name,
                enabled=True,
                account_identity=identity,
            ),
        )
    )
    return _CardContext(
        executor,
        profile.platform,
        ProjectedRuntimeConfigService(
            payload=config.model_dump(mode="python"),
            secret_value_reader=lambda: {},
            value_sources=(
                PluginConfigValueSource(
                    field_name="profiles",
                    entry_key=profile.connection_name,
                    owner_kind=profile.owner.scope,
                ),
            ),
        ),
        MessagingAccountPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            owner=profile.owner,
            platform=profile.platform,
            profile_name=profile.connection_name,
            account_identity=identity.principal,
            service_identity=identity.service,
        ),
    )


async def _card_effect(runtime, executor, operation, arguments, *, interaction):
    context = await _card_context(runtime, executor)
    prepared = await (
        executor.prepare_interaction(operation, arguments, context)
        if interaction
        else executor.prepare_channel(ChannelOperation(operation), arguments, context)
    )
    try:
        # These cases exercise delivery and replies. Operator grants name only
        # the exact prepared account/Channel/counterpart, through the real writer.
        state = runtime.context
        command_id = CommandId(
            f"card-authority:{runtime.run_id}:{executor.operation_id}"
        )
        permissions = materialize_permission_rules(
            PermissionRulesDraft(
                rules=tuple(
                    ObjectPermissionRuleDraft(
                        object=item.object,
                        level=item.level,
                        lifetime=PermissionRuleLifetime.CONTINUING,
                    )
                    for item in prepared.requirements
                )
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
                    message_id=MessageId(f"{command_id}:changed"),
                    occurred_at=runtime.command_time(),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("native-card-fixture-operator"),
                    ),
                ),
            ),
            deadline=runtime.new_deadline(),
        )
        await context.require_permissions(
            prepared.requirements,
            ownership=prepared.ownership,
            refusal_aliases=prepared.refusal_aliases,
        )
        return await prepared.invoke(context)
    finally:
        prepared.close()


async def _channel(runtime, operation, arguments, *, suffix):
    executor = await runtime.executor(operation, arguments, suffix)
    return await _card_effect(
        runtime, executor, operation, arguments, interaction=False
    )


async def _interaction(runtime, operation, arguments, *, suffix):
    executor = await runtime.executor(operation.value, arguments, suffix)
    return await _card_effect(runtime, executor, operation, arguments, interaction=True)


async def _attach_session(runtime, *, suffix, **unused):
    result = await _channel(
        runtime,
        ChannelOperation.ATTACH_IM_SESSION.value,
        {
            "platform": _PLATFORM,
            "name": "main",
            "chat_id": _CHAT,
            "title": "",
            "display_name": "",
        },
        suffix=suffix,
    )
    return str(result["channel_id"])


def _card_delivery_policy(provider, *, state, target):
    if provider not in {"dashboard", _PLATFORM, _FEISHU}:
        raise ValueError(f"This card test did not install provider: {provider}")
    return _DELIVERY_POLICY


async def _prepared(state, target):
    """Provider adapter startup is controlled explicitly by each test."""


async def _no_secrets(state, run_id):
    raise AssertionError("Card cases carry no secret references")


def _profile(connection: str) -> GatewayProfile:
    return GatewayProfile(
        profile_id=gateway_profile_id(IMProfileOwner.instance(), _PLATFORM, connection),
        owner=IMProfileOwner.instance(),
        platform=_PLATFORM,
        connection_name=connection,
    )


async def _settle_deliveries(
    runtime: NativeIMRuntime, transport: _AuthorizedTelegramTransport
) -> None:
    """One catch-up of the production delivery executor over the Context state."""
    spec = IMProviderSpec(
        platform=_PLATFORM,
        connect_tool_name="connect",
        connect_description="test provider",
        connect_signature="",
        delivery_policy=_DELIVERY_POLICY,
        supported_media=build_provider_declaration().supported_media,
    )
    await DurableDeliveryExecutor(
        runtime=runtime,
        providers=ProductionProviderDeliveryPortResolver(
            im=transport, email=_UnusedEmail(), gateway_specs=(spec,)
        ),
        resources=ContextDeliveryResourceReader(runtime),
        delivery_policies=lambda provider, *, state, target: _DELIVERY_POLICY,
        prepare_delivery=_prepared,
        secret_resolvers=_no_secrets,
    ).catch_up(runtime.context_id)


def _feishu_profile() -> GatewayProfile:
    return GatewayProfile(
        profile_id=gateway_profile_id(IMProfileOwner.instance(), _FEISHU, "main"),
        owner=IMProfileOwner.instance(),
        platform=_FEISHU,
        connection_name="main",
    )


@dataclass
class _ProfileFailures:
    """The runtime's failure reporter: what it was told, nothing else."""

    failures: list[GatewayProfileRuntimeFailure] = field(default_factory=list)
    reported: anyio.Event = field(default_factory=anyio.Event)

    async def ready(self, ready: GatewayProfileRuntimeReady) -> None:
        del ready

    async def stopped(self, stopped: GatewayProfileRuntimeStopped) -> None:
        del stopped

    async def report(self, failure: GatewayProfileRuntimeFailure) -> None:
        self.failures.append(failure)
        self.reported.set()


class _ObservedIngress(CommunicationIngressService):
    """The production ingress, announcing when it has handled every event."""

    def __init__(
        self,
        runtime: NativeIMRuntime,
        *,
        approval_grants: HostApprovalGrants,
        expected: int,
    ) -> None:
        super().__init__(
            runtime,
            approval_grants=approval_grants,
            sessions=runtime.sessions,
            owner_context_id=runtime.context_id,
        )
        self._remaining = expected
        self.handled = anyio.Event()

    async def ingest_provider_event(
        self, profile: GatewayProfile, event: IMEvent
    ) -> CommunicationIngressResult | None:
        try:
            return await super().ingest_provider_event(profile, event)
        finally:
            self._remaining -= 1
            if self._remaining == 0:
                self.handled.set()


@dataclass(frozen=True)
class _OneAdapter:
    adapter: FeiShuAdapter

    def build(self, profile: GatewayProfile) -> FeiShuAdapter:
        del profile
        return self.adapter


class _FeishuAdapterWithoutASocket(FeiShuAdapter):
    """A real Feishu adapter whose only doubled edge is the websocket itself."""

    async def connect(self) -> None:
        self._loop = asyncio.get_running_loop()


def _feishu_adapter_without_a_socket() -> FeiShuAdapter:
    return _FeishuAdapterWithoutASocket(
        app_id="app",
        app_secret="secret",  # pragma: allowlist secret
        egress=host_configured_egress,
        queue_config=IngressQueuesConfig().feishu,
    )


def _card_button_values(node: object) -> list[dict[str, object]]:
    """Every button value a rendered Feishu card carries, in card order."""
    if isinstance(node, dict):
        found: list[dict[str, object]] = []
        value = node.get("value")
        if isinstance(value, dict) and "action" in value:
            found.append({str(key): item for key, item in value.items()})
        for child in node.values():
            found.extend(_card_button_values(child))
        return found
    if isinstance(node, list):
        return [value for child in node for value in _card_button_values(child)]
    return []


async def _feishu_card_for(
    runtime: NativeIMRuntime,
    operation: InteractionOperation,
    arguments: dict[str, object],
) -> tuple[MessageId, list[dict[str, object]]]:
    """Post one interaction request to an attached Feishu session and render it.

    The request is posted by the real executor and its card is built by the
    adapter's own builders from the production rendering of that request.
    """
    attached = await _channel(
        runtime,
        ChannelOperation.ATTACH_IM_SESSION.value,
        {
            "platform": _FEISHU,
            "name": "main",
            "chat_id": _CHAT,
            "title": "",
            "display_name": "",
        },
        suffix="attach",
    )
    assert isinstance(attached, dict)
    posted = await _interaction(
        runtime,
        operation,
        {"channel_id": attached["channel_id"], **arguments},
        suffix="ask",
    )
    assert isinstance(posted, dict)
    request_message_id = MessageId(str(posted["request_message_id"]))
    content = runtime.context.communication.posted_message(request_message_id).content
    assert isinstance(content, InteractionRequestContent)
    interaction = render_interaction_request(content.request)
    builder = (
        feishu_adapter.build_choice_card
        if isinstance(interaction, FormInteraction)
        else feishu_adapter.build_approval_card
    )
    card = builder(
        interaction,
        request_message_id=str(request_message_id),
        chat_id=_CHAT,
        platform=_FEISHU,
        connection_name="main",
    )
    return (request_message_id, _card_button_values(card))


def _card_action(value: dict[str, object], *, event_id: str) -> P2CardActionTrigger:
    return P2CardActionTrigger(
        {
            "schema": "2.0",
            "header": {"event_id": event_id, "event_type": "card.action.trigger"},
            "event": {"action": {"value": value, "tag": "button"}},
        }
    )


async def _click(
    runtime: NativeIMRuntime, clicks: tuple[P2CardActionTrigger, ...]
) -> tuple[_ProfileFailures, GatewayProfileRuntimeStatus, int]:
    """Deliver card actions through the real adapter, consumer and ingress.

    Returns what the runtime reported, the profile's status after the clicks,
    and how many distinct Context commands they committed.
    """
    adapter = _feishu_adapter_without_a_socket()
    failures = _ProfileFailures()
    committed_before = {command.command_id for _, command in runtime.context_commands}
    ingress = _ObservedIngress(
        runtime, approval_grants=HostApprovalGrants(), expected=len(clicks)
    )
    gateway = IMAdapterRuntime(
        builder=_OneAdapter(adapter), ingress=ingress, failure_reporter=failures
    )
    async with gateway:
        await gateway.connect(_feishu_profile())
        for click in clicks:
            try:
                await anyio.to_thread.run_sync(adapter.on_card_action, click)
            except concurrent.futures.CancelledError:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await failures.reported.wait()
                break
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await ingress.handled.wait()
        await anyio.lowlevel.checkpoint()
        status = gateway.profile_status(_feishu_profile().profile_id)
    if status is None:
        raise AssertionError("expected a profile status after the clicks")
    committed = {
        command.command_id for _, command in runtime.context_commands
    } - committed_before
    return (failures, status, len(committed))


_CHOICE_ARGUMENTS: dict[str, object] = {
    "title": "Drink",
    "body": "Choose a drink.",
    "question": "Which drink?",
    "options": [
        {"value": "tea", "label": "Tea"},
        {"value": "coffee", "label": "Coffee"},
    ],
    "allow_other": False,
}


@pytest.mark.anyio
async def test_an_option_click_on_a_feishu_card_answers_the_request(tmp_path) -> None:
    """IM-CARD-001: one click, one response Command, a connected profile."""
    async with native_im_run(
        tmp_path, delivery_policies=_card_delivery_policy
    ) as runtime:
        await runtime.configure(_feishu_profile(), chat_id=_CHAT)
        request_message_id, buttons = await _feishu_card_for(
            runtime, InteractionOperation.CHOOSE_ONE, _CHOICE_ARGUMENTS
        )
        chosen = buttons[1]
        failures, status, committed = await _click(
            runtime, (_card_action(chosen, event_id="event-click-1"),)
        )
        answer = interaction_response_for(
            runtime.context.communication, request_message_id
        )
        assert failures.failures == []
        assert status is GatewayProfileRuntimeStatus.READY
        assert committed == 1
        assert answer is not None
        assert isinstance(answer.content, InteractionResponseContent)
        assert answer.content.response == ChooseOneResponse(
            intent=InteractionIntent.CHOOSE_ONE, selected_value="coffee"
        )
        assert (
            _request_lifecycle(runtime, request_message_id)
            is InteractionRequestLifecycleState.ANSWERED
        )


@pytest.mark.anyio
async def test_a_confirmation_click_on_a_feishu_card_answers_the_request(
    tmp_path,
) -> None:
    """IM-CARD-003: a card answers in the intent of the request it renders."""
    async with native_im_run(
        tmp_path, delivery_policies=_card_delivery_policy
    ) as runtime:
        await runtime.configure(_feishu_profile(), chat_id=_CHAT)
        request_message_id, buttons = await _feishu_card_for(
            runtime,
            InteractionOperation.REQUEST_CONFIRMATION,
            {"title": "Delete record?", "body": "This cannot be undone."},
        )
        failures, status, committed = await _click(
            runtime, (_card_action(buttons[0], event_id="event-confirm-1"),)
        )
        answer = interaction_response_for(
            runtime.context.communication, request_message_id
        )
        assert failures.failures == []
        assert status is GatewayProfileRuntimeStatus.READY
        assert committed == 1
        assert answer is not None
        assert isinstance(answer.content, InteractionResponseContent)
        assert answer.content.response == ConfirmationResponse(
            intent=InteractionIntent.CONFIRMATION, confirmed=True
        )


@pytest.mark.anyio
async def test_a_redelivered_card_action_answers_once(tmp_path) -> None:
    """IM-CARD-002: the same provider event repeats one idempotency identity."""
    async with native_im_run(
        tmp_path, delivery_policies=_card_delivery_policy
    ) as runtime:
        await runtime.configure(_feishu_profile(), chat_id=_CHAT)
        request_message_id, buttons = await _feishu_card_for(
            runtime, InteractionOperation.CHOOSE_ONE, _CHOICE_ARGUMENTS
        )
        click = _card_action(buttons[0], event_id="event-redelivered")
        failures, status, committed = await _click(runtime, (click, click))
        assert failures.failures == []
        assert status is GatewayProfileRuntimeStatus.READY
        assert committed == 1
        assert (
            _request_lifecycle(runtime, request_message_id)
            is InteractionRequestLifecycleState.ANSWERED
        )


@pytest.mark.anyio
async def test_an_answer_in_another_intent_does_not_fail_its_profile(tmp_path) -> None:
    """IM-REFUSE-001: the event that disconnected its profile is refused alone."""
    async with native_im_run(
        tmp_path, delivery_policies=_card_delivery_policy
    ) as runtime:
        await runtime.configure(_feishu_profile(), chat_id=_CHAT)
        request_message_id, buttons = await _feishu_card_for(
            runtime, InteractionOperation.CHOOSE_ONE, _CHOICE_ARGUMENTS
        )
        in_another_intent = {
            **buttons[0],
            "response": {"intent": "approval", "decision": "approve"},
        }
        with _recorded_refusals() as refusals:
            failures, status, committed = await _click(
                runtime,
                (_card_action(in_another_intent, event_id="event-another-intent"),),
            )
        assert failures.failures == []
        assert status is GatewayProfileRuntimeStatus.READY
        assert committed == 0
        assert refusals == [InboundEventRefusalKind.MALFORMED_RESPONSE]
        assert (
            interaction_response_for(runtime.context.communication, request_message_id)
            is None
        )


@pytest.mark.anyio
async def test_a_refused_answer_is_dropped_and_the_connection_stays_up(
    tmp_path,
) -> None:
    """IM-REFUSE-001: an event ingress cannot admit is refused alone."""
    async with native_im_run(
        tmp_path, delivery_policies=_card_delivery_policy
    ) as runtime:
        await runtime.configure(_feishu_profile(), chat_id=_CHAT)
        request_message_id, buttons = await _feishu_card_for(
            runtime, InteractionOperation.CHOOSE_ONE, _CHOICE_ARGUMENTS
        )
        in_another_intent = {
            **buttons[0],
            "response": {"intent": "approval", "decision": "approve"},
        }
        outside_the_contract = {**buttons[0], "response": {"intent": "choose_one"}}
        with _recorded_refusals() as refusals:
            failures, status, committed = await _click(
                runtime,
                (
                    _card_action(in_another_intent, event_id="event-another-intent"),
                    _card_action(
                        outside_the_contract, event_id="event-outside-contract"
                    ),
                    _card_action(buttons[1], event_id="event-answer"),
                    _card_action(buttons[0], event_id="event-second-answer"),
                ),
            )
        answer = interaction_response_for(
            runtime.context.communication, request_message_id
        )
        assert failures.failures == []
        assert status is GatewayProfileRuntimeStatus.READY
        assert committed == 1
        assert answer is not None
        assert isinstance(answer.content, InteractionResponseContent)
        assert answer.content.response == ChooseOneResponse(
            intent=InteractionIntent.CHOOSE_ONE, selected_value="coffee"
        )
        assert refusals == [
            InboundEventRefusalKind.MALFORMED_RESPONSE,
            InboundEventRefusalKind.RESPONSE_CONTRACT,
            InboundEventRefusalKind.CONTEXT_REFUSED,
        ]

        owner_after_answer = runtime.context
        sibling = await runtime.opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "sibling-after-refusal"},
            json={
                "instructions": "Sibling owner remains writable",
                "spec": {"model_id": "model", "mcp_servers": []},
            },
        )
        assert sibling.status_code == 200, sibling.text
        sibling_id = ContextId(sibling.json()["context_id"])
        await runtime.opened.commands.submit(
            sibling_id,
            Command(
                command_id=CommandId("sibling-post"),
                name=POST_MESSAGE,
                data=PostCommunicationMessage(
                    channel_id=operator_channel_id(sibling_id),
                    sender_endpoint_id=dashboard_endpoint_id(sibling_id),
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text="still writable"
                    ),
                    attachments=(),
                    reply_to=None,
                    message_id=MessageId("sibling-alive"),
                    occurred_at=OccurredAt(20),
                    origin=None,
                ),
            ),
            deadline=actor_test_deadline(),
        )
        sibling_after = await runtime.opened.contexts.snapshot(sibling_id)
        assert sibling_after.communication.posted_message(
            MessageId("sibling-alive")
        ).content == TextMessageContent(
            kind=MessageContentKind.TEXT, text="still writable"
        )
        assert runtime.context == owner_after_answer


@pytest.mark.anyio
async def test_a_faulted_context_command_port_still_fails_the_profile(tmp_path) -> None:
    """IM-REFUSE-002: only an inadmissible event is refused alone."""
    async with native_im_run(
        tmp_path, delivery_policies=_card_delivery_policy
    ) as runtime:
        healthy = runtime
        await healthy.configure(_feishu_profile(), chat_id=_CHAT)
        _request_message_id, buttons = await _feishu_card_for(
            healthy, InteractionOperation.CHOOSE_ONE, _CHOICE_ARGUMENTS
        )
        faulted = healthy
        faulted.fail_submissions = True
        with _recorded_refusals() as refusals:
            failures, status, committed = await _click(
                faulted, (_card_action(buttons[0], event_id="event-answer"),)
            )
        assert [failure.stage for failure in failures.failures] == [
            GatewayProfileFailureStage.INGRESS
        ]
        assert [failure.error_type for failure in failures.failures] == [
            ActorFaultedError.__qualname__
        ]
        assert status is GatewayProfileRuntimeStatus.FAILED
        assert committed == 0
        assert refusals == []


@contextmanager
def _recorded_refusals() -> Iterator[list[str]]:
    """The refusal kinds the consumer wrote to the operator log, in order."""
    kinds: list[str] = []
    sink_id = logger.add(
        lambda message: kinds.append(message.record["extra"]["inbound_event_refusal"]),
        level="WARNING",
        filter=lambda record: "inbound_event_refusal" in record["extra"],
    )
    try:
        yield kinds
    finally:
        logger.remove(sink_id)


_TELEGRAM_CARD_MESSAGE_ID = 4242
_TELEGRAM_CALLBACK_DATA_LIMIT = 64


class _TelegramBotApi:
    """The Bot API below the adapter's HTTP client: the one doubled edge."""

    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []
        self.documents: list[bytes] = []
        self.pending_updates: list[dict[str, object]] = []
        self._next_update_id = 1

    def press(
        self,
        callback_data: str,
        *,
        callback_id: str,
        card_message_id: int = _TELEGRAM_CARD_MESSAGE_ID,
    ) -> None:
        self.pending_updates.append(
            {
                "update_id": self._next_update_id,
                "callback_query": {
                    "id": callback_id,
                    "data": callback_data,
                    "from": {"id": 42, "first_name": "Alice"},
                    "message": {"message_id": card_message_id, "chat": {"id": _CHAT}},
                },
            }
        )
        self._next_update_id += 1

    async def handle(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", maxsplit=1)[-1]
        result: object = True
        if method == "getMe":
            result = {"id": 1, "username": "perdura_bot"}
        elif method == "sendMessage":
            self.sent.append(json.loads(request.content.decode("utf-8")))
            result = {"message_id": _TELEGRAM_CARD_MESSAGE_ID}
        elif method == "sendDocument":
            self.documents.append(await request.aread())
            result = {"message_id": _TELEGRAM_CARD_MESSAGE_ID + 1}
        elif method == "getUpdates":
            result, self.pending_updates = (self.pending_updates, [])
            if not result:
                await anyio.sleep(0.01)
        return httpx.Response(200, json={"ok": True, "result": result})

    def callback_data(self) -> list[str]:
        """Every button of every card sent, in send order."""
        found: list[str] = []
        for payload in self.sent:
            markup = payload.get("reply_markup")
            assert isinstance(markup, dict)
            keyboard = markup["inline_keyboard"]
            assert isinstance(keyboard, list)
            for row in keyboard:
                assert isinstance(row, list)
                found.extend(str(button["callback_data"]) for button in row)
        return found


@dataclass(frozen=True)
class _OneTelegramAdapter:
    adapter: TelegramAdapter

    def build(self, profile: GatewayProfile) -> TelegramAdapter:
        del profile
        return self.adapter


@dataclass(frozen=True)
class _AuthorizedTelegramTransport:
    gateway: IMAdapterRuntime
    authorization: IMDeliveryUseCases

    def supports_idempotency(self, provider: str) -> bool:
        return self.gateway.supports_idempotency(provider)

    async def send_delivery(
        self,
        request: IMSendRequest,
        *,
        context_id: ContextId,
        endpoint_id: str,
        profile_id: GatewayProfileId,
        profile_owner: IMProfileOwner,
        expected_account: MessagingAccountPermissionObject | None,
        interaction: Interaction | None,
        request_message_id: str,
        native_delivery: NativeDeliveryReference | None = None,
    ) -> IMSendResult:
        assert native_delivery is not None
        return await self.gateway.send_delivery(
            request,
            context_id=context_id,
            endpoint_id=endpoint_id,
            profile_id=profile_id,
            profile_owner=profile_owner,
            expected_account=expected_account,
            interaction=interaction,
            request_message_id=request_message_id,
            native_delivery=native_delivery,
            authorize=self.authorization.authorize,
        )


@dataclass
class _TelegramConnection:
    gateway: _AuthorizedTelegramTransport
    ingress: _ObservedIngress
    failures: _ProfileFailures

    async def handled(self) -> GatewayProfileRuntimeStatus | None:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await self.ingress.handled.wait()
        await anyio.lowlevel.checkpoint()
        return self.gateway.gateway.profile_status(_profile("main").profile_id)


@asynccontextmanager
async def _telegram_connection(
    runtime: NativeIMRuntime,
    api: _TelegramBotApi,
    monkeypatch: pytest.MonkeyPatch,
    *,
    expected_events: int,
) -> AsyncIterator[_TelegramConnection]:
    """A real Telegram adapter on the real consumer and ingress.

    Each call is one process lifetime of the connection: a new adapter and a
    new runtime over the Context and Instance state that outlive it.
    """
    monkeypatch.setattr(
        "perdura.plugins.builtin.telegram.adapter.host_configured_client",
        lambda _egress, _url, **_kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(api.handle)
        ),
    )
    adapter = TelegramAdapter(
        egress=host_configured_egress, token="test-token", poll_timeout=0
    )
    failures = _ProfileFailures()
    ingress = _ObservedIngress(
        runtime, approval_grants=HostApprovalGrants(), expected=expected_events
    )
    gateway = IMAdapterRuntime(
        builder=_OneTelegramAdapter(adapter), ingress=ingress, failure_reporter=failures
    )
    async with gateway:
        await gateway.connect(_profile("main"))
        yield _TelegramConnection(
            gateway=_AuthorizedTelegramTransport(
                gateway, IMDeliveryUseCases(runtime.opened.configurations)
            ),
            ingress=ingress,
            failures=failures,
        )


async def _telegram_request(
    runtime: NativeIMRuntime,
    operation: InteractionOperation,
    arguments: dict[str, object],
) -> MessageId:
    """Post one interaction request to an attached Telegram session."""
    channel_id = await _attach_session(runtime, suffix="attach")
    posted = await _interaction(
        runtime, operation, {"channel_id": channel_id, **arguments}, suffix="ask"
    )
    assert isinstance(posted, dict)
    return MessageId(str(posted["request_message_id"]))


def _request_delivery_phases(
    runtime: NativeIMRuntime, request_message_id: MessageId
) -> tuple[DeliveryPhase, ...]:
    """The request's deliveries to the Telegram session, in record order."""
    session_endpoint = im_session_endpoint_id(_PLATFORM, "main", _CHAT)
    return tuple(
        record.phase
        for record in runtime.context.delivery.deliveries
        if record.message_id == request_message_id
        and record.endpoint_id == session_endpoint
    )


@pytest.mark.anyio
async def test_telegram_upload_uses_the_bytes_committed_on_the_message(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with native_im_run(
        tmp_path, delivery_policies=_card_delivery_policy
    ) as runtime:
        await runtime.configure(_profile("main"), chat_id=_CHAT)
        request_id = await _telegram_request(
            runtime, InteractionOperation.CHOOSE_ONE, _CHOICE_ARGUMENTS
        )
        target = next(
            record
            for record in runtime.context.delivery.deliveries
            if record.message_id == request_id
            and record.endpoint_id == im_session_endpoint_id(_PLATFORM, "main", _CHAT)
        )
        channel_id = runtime.context.communication.posted_message(request_id).channel_id
        owner = runtime.context_id
        registration = runtime.context_resource_service(owner)

        async def staged(key: str, body: bytes) -> ResourceAttachment:
            resource_id = await registration.register(
                idempotency_key=IdempotencyKey(key),
                data=body,
                media_type=MediaType("text/plain"),
                occurred_at=runtime.command_time(),
            )
            return ResourceAttachment(resource_id=resource_id, name="report.txt")

        original = b"the report given to Telegram"
        revised = b"the new report"
        message_id = MessageId("telegram-file-version")
        await runtime.submit(
            owner,
            Command(
                command_id=CommandId(str(message_id)),
                name=POST_MESSAGE,
                data=PostCommunicationMessage(
                    channel_id=channel_id,
                    sender_endpoint_id=runtime.context.run(
                        runtime.run_id
                    ).responsible_endpoint_id,
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text="Report attached."
                    ),
                    attachments=(await staged("original-report", original),),
                    message_id=message_id,
                    occurred_at=runtime.command_time(),
                    reply_to=None,
                    origin=CommunicationOrigin(
                        context_id=owner, run_id=runtime.run_id, step_id=runtime.step_id
                    ),
                    delivery_targets=(
                        DirectDeliveryTarget(
                            endpoint_id=target.endpoint_id,
                            provider_target=target.provider_target,
                        ),
                    ),
                ),
            ),
            deadline=runtime.new_deadline(),
        )
        await staged("revised-report", revised)
        api = _TelegramBotApi()
        async with _telegram_connection(
            runtime, api, monkeypatch, expected_events=0
        ) as connection:
            await _settle_deliveries(runtime, connection.gateway)
            outcome = next(
                record
                for record in runtime.context.delivery.deliveries
                if record.message_id == message_id
                and record.endpoint_id == target.endpoint_id
            )
            assert outcome.phase is DeliveryPhase.SUCCEEDED, outcome.last_error
        (upload,) = api.documents
        assert b'filename="report.txt"' in upload
        assert original in upload
        assert revised not in upload


@pytest.mark.anyio
async def test_a_telegram_choice_card_is_sent_and_answered_for_a_real_request(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """IM-TGCARD-001, IM-TGCARD-002: a real request id fits and its press answers."""
    async with native_im_run(
        tmp_path, delivery_policies=_card_delivery_policy
    ) as runtime:
        await runtime.configure(_profile("main"), chat_id=_CHAT)
        api = _TelegramBotApi()
        request_message_id = await _telegram_request(
            runtime, InteractionOperation.CHOOSE_ONE, _CHOICE_ARGUMENTS
        )
        async with _telegram_connection(
            runtime, api, monkeypatch, expected_events=1
        ) as connection:
            await _settle_deliveries(runtime, connection.gateway)
            buttons = api.callback_data()
            assert _request_delivery_phases(runtime, request_message_id) == (
                DeliveryPhase.SUCCEEDED,
            )
            assert len(buttons) == 2
            assert all(
                len(data.encode("utf-8")) <= _TELEGRAM_CALLBACK_DATA_LIMIT
                for data in buttons
            )
            api.press(buttons[1], callback_id="press-1")
            status = await connection.handled()
        answer = interaction_response_for(
            runtime.context.communication, request_message_id
        )
        assert is_short_object_id(str(request_message_id), ObjectKind.MESSAGE)
        assert connection.failures.failures == []
        assert status is GatewayProfileRuntimeStatus.READY
        assert answer is not None
        assert isinstance(answer.content, InteractionResponseContent)
        assert answer.content.response == ChooseOneResponse(
            intent=InteractionIntent.CHOOSE_ONE, selected_value="coffee"
        )
        assert (
            _request_lifecycle(runtime, request_message_id)
            is InteractionRequestLifecycleState.ANSWERED
        )


@pytest.mark.anyio
async def test_a_telegram_press_after_a_restart_answers_its_request(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """IM-TGCARD-002: the reference is Context state, not the adapter that sent it."""
    async with native_im_run(
        tmp_path, delivery_policies=_card_delivery_policy
    ) as runtime:
        await runtime.configure(_profile("main"), chat_id=_CHAT)
        api = _TelegramBotApi()
        request_message_id = await _telegram_request(
            runtime, InteractionOperation.CHOOSE_ONE, _CHOICE_ARGUMENTS
        )
        async with _telegram_connection(
            runtime, api, monkeypatch, expected_events=0
        ) as sending:
            await _settle_deliveries(runtime, sending.gateway)
        buttons = api.callback_data()
        async with _telegram_connection(
            runtime, api, monkeypatch, expected_events=1
        ) as restarted:
            api.press(buttons[0], callback_id="press-after-restart")
            status = await restarted.handled()
        answer = interaction_response_for(
            runtime.context.communication, request_message_id
        )
        assert restarted.failures.failures == []
        assert status is GatewayProfileRuntimeStatus.READY
        assert answer is not None
        assert isinstance(answer.content, InteractionResponseContent)
        assert answer.content.response == ChooseOneResponse(
            intent=InteractionIntent.CHOOSE_ONE, selected_value="tea"
        )


@pytest.mark.anyio
async def test_a_telegram_confirmation_card_answers_as_a_confirmation(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """IM-TGCARD-003: a card answers in the intent of the request it renders."""
    async with native_im_run(
        tmp_path, delivery_policies=_card_delivery_policy
    ) as runtime:
        await runtime.configure(_profile("main"), chat_id=_CHAT)
        api = _TelegramBotApi()
        request_message_id = await _telegram_request(
            runtime,
            InteractionOperation.REQUEST_CONFIRMATION,
            {"title": "Delete record?", "body": "This cannot be undone."},
        )
        async with _telegram_connection(
            runtime, api, monkeypatch, expected_events=1
        ) as connection:
            await _settle_deliveries(runtime, connection.gateway)
            buttons = api.callback_data()
            assert _request_delivery_phases(runtime, request_message_id) == (
                DeliveryPhase.SUCCEEDED,
            )
            assert all(
                len(data.encode("utf-8")) <= _TELEGRAM_CALLBACK_DATA_LIMIT
                for data in buttons
            )
            api.press(buttons[0], callback_id="press-confirm")
            status = await connection.handled()
        answer = interaction_response_for(
            runtime.context.communication, request_message_id
        )
        assert is_short_object_id(str(request_message_id), ObjectKind.MESSAGE)
        assert connection.failures.failures == []
        assert status is GatewayProfileRuntimeStatus.READY
        assert answer is not None
        assert isinstance(answer.content, InteractionResponseContent)
        assert answer.content.response == ConfirmationResponse(
            intent=InteractionIntent.CONFIRMATION, confirmed=True
        )


@pytest.mark.anyio
async def test_a_press_on_a_card_no_delivery_recorded_is_refused_alone(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """IM-TGCARD-004: an unresolvable press is dropped; the next one answers."""
    async with native_im_run(
        tmp_path, delivery_policies=_card_delivery_policy
    ) as runtime:
        await runtime.configure(_profile("main"), chat_id=_CHAT)
        api = _TelegramBotApi()
        request_message_id = await _telegram_request(
            runtime, InteractionOperation.CHOOSE_ONE, _CHOICE_ARGUMENTS
        )
        async with _telegram_connection(
            runtime, api, monkeypatch, expected_events=2
        ) as connection:
            await _settle_deliveries(runtime, connection.gateway)
            buttons = api.callback_data()
            with _recorded_refusals() as refusals:
                api.press(
                    buttons[0],
                    callback_id="press-unknown-card",
                    card_message_id=_TELEGRAM_CARD_MESSAGE_ID + 1,
                )
                api.press(buttons[1], callback_id="press-known-card")
                status = await connection.handled()
        answer = interaction_response_for(
            runtime.context.communication, request_message_id
        )
        assert connection.failures.failures == []
        assert status is GatewayProfileRuntimeStatus.READY
        assert refusals == [InboundEventRefusalKind.UNKNOWN_REQUEST]
        assert answer is not None
        assert isinstance(answer.content, InteractionResponseContent)
        assert answer.content.response == ChooseOneResponse(
            intent=InteractionIntent.CHOOSE_ONE, selected_value="coffee"
        )


def _request_lifecycle(
    runtime: NativeIMRuntime, request_message_id: MessageId
) -> InteractionRequestLifecycleState:
    state = runtime.context
    return interaction_request_lifecycle(
        communication=state.communication,
        delivery=state.delivery,
        request_message_id=request_message_id,
        owning_run_phase=RunPhase.WAITING,
    ).state


class _UnusedEmail:
    def __init__(self) -> None:
        self.calls: list[object] = []

    async def send_delivery(
        self,
        *,
        connection_id: EmailConnectionId,
        message: EmailOutboundMessage,
        attachments: tuple[ResolvedMessageAttachment, ...],
    ) -> object:
        del connection_id, attachments
        self.calls.append(message)
        raise AssertionError("dashboard delivery must not reach an Email provider")
