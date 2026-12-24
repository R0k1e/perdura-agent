"""Normalized app routing and interaction contracts; custody is exercised by Host tests."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from hashlib import sha256

import httpx
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.builtin_plugins import builtin_plugin_module
from helpers.communication_state import complete_communication, with_messages
from helpers.instance_state import build_empty_instance_settings
from helpers.long_context_history import long_context
from helpers.network_egress import configured_transport_egress
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport, card_values
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.endpoint import EndpointKind, im_session_endpoint_id
from perdura.abi.plugin.gateway import (
    IMEvent,
    InboundEventRefusalKind,
    InboundEventRefused,
    InboundMessageAttachment,
    IngressQueuesConfig,
    RefusedInboundItem,
)
from perdura.abi.plugin.interaction import FormInteraction
from perdura.abi.plugin.interaction_protocol import (
    ApprovalRequest,
    ChoiceOption,
    ChooseOneRequest,
    ChooseOneResponse,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    AuthorizationBlock,
    ContextPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.plugin.resource import MediaType
from perdura.abi.tool.availability import AgentRole
from perdura.app.gateway_ingress_use_cases import (
    CommunicationIngressService,
    normalize_im_event,
)
from perdura.app.interaction_rendering import render_interaction_request
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.communication.interaction_commands import ResolveInteraction
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.reducer import (
    ChannelMembership,
    CommunicationState,
    EndpointProjection,
)
from perdura.kernel.context.events.source_failure import (
    RECORD_SOURCE_FAILURE,
    RecordSourceFailure,
    SourceHandling,
    SourceKind,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.models import (
    DeliveryPhase,
    DeliveryRecord,
    DeliveryState,
    ProviderReceipt,
)
from perdura.kernel.instance.gateways import (
    GatewayProfile,
    GatewayProfileId,
    InstanceGatewayState,
    RegisterGatewaySession,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.plugins.builtin.telegram.adapter import (
    TelegramAdapter,
    parse_telegram_callback_query,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    DeliveryId,
    LogPosition,
    MessageId,
    OccurredAt,
    ResourceId,
    RunId,
)

_CONTEXT = ContextId("context-1")
_RUN = RunId("run-1")
_CHOICE_CONTEXT = ContextId("context-choice")
_CHOICE_RUN = RunId("run-choice")


@dataclass
class _Runtime:
    state: InstanceState
    contexts: dict[ContextId, ContextState]
    instance_commands: list[Command] = field(default_factory=list)
    context_commands: list[tuple[ContextId, Command]] = field(default_factory=list)
    resources: _ResourceService = field(default_factory=lambda: _ResourceService())

    async def read_instance_command_receipt(self, command_id):
        """The routing-only composition has never reserved an IM source."""
        return None

    def context_ids(self) -> tuple[ContextId, ...]:
        return tuple(self.contexts)

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return self.contexts[context_id]

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        self.context_commands.append((context_id, command))
        return _receipt("context-message")

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.instance_commands.append(command)
        return _receipt("instance-message")

    def command_time(self) -> OccurredAt:
        return OccurredAt(10.0)

    def context_resource_service(
        self, context_id: ContextId
    ) -> ResourceApplicationService:
        assert context_id in self.contexts
        return self.resources


class _ResourceService(ResourceApplicationService):
    def __init__(self) -> None:
        self.registered: list[tuple[IdempotencyKey, bytes, MediaType, OccurredAt]] = []

    async def register(
        self,
        *,
        idempotency_key: IdempotencyKey,
        data: bytes,
        media_type: MediaType,
        occurred_at: OccurredAt,
    ) -> ResourceId:
        self.registered.append((idempotency_key, data, media_type, occurred_at))
        return ResourceId(f"resource-{len(self.registered)}")


def _receipt(message_id: str) -> AppendReceipt:
    return AppendReceipt(
        first_position=LogPosition(1),
        last_position=LogPosition(1),
        message_ids=(MessageId(message_id),),
    )


def _profile() -> GatewayProfile:
    return GatewayProfile(
        profile_id=GatewayProfileId("telegram:main"),
        owner=IMProfileOwner.instance(),
        platform="telegram",
        connection_name="main",
    )


def _event() -> IMEvent:
    return IMEvent(
        chat_id="chat-1",
        sender_id="user-1",
        sender_name="User",
        title="Project Alpha",
        display_name="Alice Chen",
        text="hello",
        message_id="provider-message-1",
        raw={},
    )


def _runtime(*memberships: tuple[ContextId, ChannelId]) -> _Runtime:
    endpoint_id = im_session_endpoint_id("telegram", "main", "chat-1")
    contexts = {
        context_id: ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title=f"Context {context_id}",
                instructions="Route incoming gateway messages",
            ),
            communication=CommunicationState(
                memberships=(
                    ChannelMembership(channel_id=channel_id, endpoint_id=endpoint_id),
                )
            ),
        )
        for context_id, channel_id in memberships
    }
    return _Runtime(
        state=InstanceState(
            settings=build_empty_instance_settings(),
            gateways=InstanceGatewayState(profiles=(_profile(),)),
        ),
        contexts=contexts,
    )


@pytest.mark.anyio
async def test_im_ingress_discovers_session_without_automatic_job_attachment() -> None:
    runtime = _runtime()

    await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest(
        normalize_im_event(_profile(), _event(), occurred_at=runtime.command_time())
    )

    assert len(runtime.instance_commands) == 1
    assert runtime.context_commands == []
    discovered = RegisterGatewaySession.model_validate(
        runtime.instance_commands[0].data
    ).session
    assert str(discovered.session_id) == "im:telegram:main:chat-1"
    assert discovered.title == "Project Alpha"
    assert discovered.display_name == "Alice Chen"


@pytest.mark.anyio
async def test_im_ingress_posts_only_through_the_unique_existing_membership() -> None:
    runtime = _runtime((_CONTEXT, ChannelId("channel-1")))

    await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest(
        normalize_im_event(_profile(), _event(), occurred_at=runtime.command_time())
    )

    assert len(runtime.context_commands) == 1
    context_id, command = runtime.context_commands[0]
    assert context_id == _CONTEXT
    assert command.name == POST_MESSAGE
    posted = PostCommunicationMessage.model_validate(command.data)
    assert posted.channel_id == ChannelId("channel-1")
    assert posted.sender_endpoint_id == im_session_endpoint_id(
        "telegram", "main", "chat-1"
    )


@pytest.mark.anyio
async def test_im_ingress_redelivery_reuses_the_same_canonical_command_identity() -> (
    None
):
    """A provider replay may re-enter the app, but cannot mint a new Message identity."""

    runtime = _runtime((_CONTEXT, ChannelId("channel-1")))
    service = CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    )

    await service.ingest(
        normalize_im_event(_profile(), _event(), occurred_at=runtime.command_time())
    )
    await service.ingest(
        normalize_im_event(_profile(), _event(), occurred_at=runtime.command_time())
    )

    assert len(runtime.context_commands) == 2
    first = PostCommunicationMessage.model_validate(runtime.context_commands[0][1].data)
    second = PostCommunicationMessage.model_validate(
        runtime.context_commands[1][1].data
    )
    assert (
        runtime.context_commands[0][1].command_id
        == runtime.context_commands[1][1].command_id
    )
    assert first.message_id == second.message_id


@pytest.mark.anyio
async def test_im_ingress_rejects_ambiguous_cross_context_membership() -> None:
    runtime = _runtime(
        (_CONTEXT, ChannelId("channel-1")),
        (ContextId("context-2"), ChannelId("channel-2")),
    )

    result = await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest(
        normalize_im_event(_profile(), _event(), occurred_at=runtime.command_time())
    )
    assert result.route_count == 2
    assert result.submitted_effect_count == 0
    assert runtime.context_commands == []


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["ordinary", "review", "review_advanced", "unshown"])
async def test_im_ingress_maps_interaction_response_to_closed_content(
    action: str,
) -> None:
    review_action = action in {"review", "review_advanced"}
    native_action = action != "ordinary"
    runtime = _runtime((_CONTEXT, ChannelId("channel-1")))
    request_id = MessageId("request-message-1")
    current = runtime.contexts[_CONTEXT]
    owning_run = long_context(runs=1, steps_per_run=1, messages_per_run=0).state.runs[0]
    current = current.model_copy(
        update={
            "runs": (
                owning_run.model_copy(
                    update={
                        "invocation": owning_run.invocation.model_copy(
                            update={"context_id": _CONTEXT, "run_id": _RUN}
                        ),
                        "permission_goal_epoch": current.record.permission_goal_epoch,
                        "step_ids": (),
                    }
                ),
            )
        }
    )
    target = ContextPermissionObject(instance_id=LOCAL_INSTANCE_ID, context_id=_CONTEXT)
    rule = ObjectPermissionRule(
        id="recorded-rule",
        object=target,
        owner_context_id=_CONTEXT,
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    if review_action:
        current = current.model_copy(
            update={
                "record": current.record.model_copy(
                    update={
                        "declarations": current.record.declarations.model_copy(
                            update={
                                "permissions": PermissionConfiguration(rules=(rule,))
                            }
                        )
                    }
                )
            }
        )
    if action == "review_advanced":
        current = current.model_copy(
            update={"record": current.record.model_copy(update={"revision": 4})}
        )
    communication = with_messages(
        current.communication.model_copy(
            update={
                "endpoints": (
                    EndpointProjection(
                        endpoint=CommunicationEndpoint(
                            endpoint_id=im_session_endpoint_id(
                                "telegram", "main", "chat-1"
                            ),
                            descriptor=ImEndpointDescriptor(
                                kind=EndpointKind.IM,
                                platform="telegram",
                                connection="main",
                                session="chat-1",
                                name="Alice Chen",
                                owner_context_id=_CONTEXT,
                                profile_id=_profile().profile_id,
                                profile_owner=_profile().owner,
                            ),
                        ),
                        registered_at=OccurredAt(0.0),
                    ),
                )
            }
        ),
        (
            PostedCommunicationMessage(
                message_id=request_id,
                channel_id=ChannelId("channel-1"),
                sender_endpoint_id=im_session_endpoint_id("telegram", "main", "chat-1"),
                content=InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=_CONTEXT,
                    run_id=_RUN,
                    request=ApprovalRequest(
                        goal_epoch=current.record.permission_goal_epoch,
                        intent=InteractionIntent.APPROVAL,
                        title="Approve",
                        blocks=(
                            AuthorizationBlock(
                                rule_id=rule.id,
                                writer_context_id=_CONTEXT,
                                writer_revision=0
                                if action == "review_advanced"
                                else current.record.revision,
                                object=target,
                                level=PermissionLevel.NONE,
                                lifetime=PermissionRuleLifetime.CONTINUING,
                                broader=False,
                                requesting_context_id=_CONTEXT,
                            ),
                        )
                        if review_action
                        else (),
                        permissions=(
                            PermissionRequest(
                                requirements=(
                                    PermissionRequirement(
                                        object=ContextPermissionObject(
                                            instance_id=LOCAL_INSTANCE_ID,
                                            context_id=_CONTEXT,
                                        ),
                                        level=PermissionLevel.READ,
                                    ),
                                ),
                                reason="Inspect the participating Context",
                            ),
                        ),
                    ),
                ),
                attachments=(),
                reply_to=None,
                occurred_at=OccurredAt(1.0),
                origin=None,
            ),
        ),
    )
    runtime.contexts[_CONTEXT] = current.model_copy(
        update={"communication": communication}
    )
    event = _event().model_copy(
        update={
            "text": "",
            "raw": {
                "interaction_kind": "interaction_response",
                "request_message_id": str(request_id),
                "response": {
                    "intent": "approval",
                    "decision": "always" if native_action else "approve",
                },
                **({"review_shown_rules": True} if native_action else {}),
            },
        }
    )

    if action == "unshown":
        with pytest.raises(InboundEventRefused):
            await CommunicationIngressService(
                runtime, approval_grants=HostApprovalGrants(), always_allow=None
            ).ingest(
                normalize_im_event(
                    _profile(), event, occurred_at=runtime.command_time()
                )
            )
        assert runtime.context_commands == []
        return

    await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest(normalize_im_event(_profile(), event, occurred_at=runtime.command_time()))

    resolution = ResolveInteraction.model_validate(runtime.context_commands[0][1].data)
    assert resolution.request_message_id == request_id
    assert resolution.response.intent is InteractionIntent.APPROVAL

    if review_action:
        [change] = resolution.response.rule_changes
        assert change.rule_id == rule.id
        assert change.writer_context_id == _CONTEXT
        assert change.expected_revision == current.record.revision
        assert change.level is PermissionLevel.READ
        assert change.lifetime is PermissionRuleLifetime.CONTINUING


@pytest.mark.anyio
async def test_im_provider_reply_resolves_to_canonical_delivery_parent() -> None:
    runtime = _runtime((_CONTEXT, ChannelId("channel-1")))
    endpoint_id = im_session_endpoint_id("telegram", "main", "chat-1")
    canonical_parent = MessageId("canonical-parent-1")
    delivery = DeliveryRecord(
        delivery_id=DeliveryId("delivery-1"),
        message_id=canonical_parent,
        endpoint_id=endpoint_id,
        provider_target=ImDeliveryTarget(
            binding=HostControlDeliveryBinding(),
            kind=DeliveryTargetKind.IM,
            provider="telegram",
            chat_id="chat-1",
            profile_id=None,
            profile_owner=None,
        ),
        phase=DeliveryPhase.SUCCEEDED,
        completed_attempts=1,
        provider_receipt=ProviderReceipt(receipt_id="provider-parent-99"),
    )
    current = runtime.contexts[_CONTEXT]
    runtime.contexts[_CONTEXT] = current.model_copy(
        update={"delivery": DeliveryState(deliveries=(delivery,))}
    )
    event = _event().model_copy(update={"reply_to_message_id": "provider-parent-99"})

    await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest(normalize_im_event(_profile(), event, occurred_at=runtime.command_time()))

    posted = PostCommunicationMessage.model_validate(
        runtime.context_commands[0][1].data
    )
    assert posted.reply_to == canonical_parent


@pytest.mark.anyio
async def test_normalized_ingress_registers_media_before_message_commit() -> None:
    runtime = _runtime((_CONTEXT, ChannelId("channel-1")))
    event = _event().model_copy(
        update={
            "text": "photo",
            "attachments": (
                InboundMessageAttachment(
                    name="photo.jpg",
                    content_type=MediaType("image/jpeg"),
                    content=b"image-bytes",
                ),
            ),
        }
    )

    await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest(normalize_im_event(_profile(), event, occurred_at=runtime.command_time()))

    assert runtime.resources.registered[0][1:] == (
        b"image-bytes",
        MediaType("image/jpeg"),
        OccurredAt(10.0),
    )
    posted = PostCommunicationMessage.model_validate(
        runtime.context_commands[0][1].data
    )
    assert posted.attachments[0].resource_id == ResourceId("resource-1")


_AN_ANSWER = {"intent": "approval", "decision": "approve"}


@pytest.mark.parametrize(
    ("update", "kind"),
    [
        ({"message_id": ""}, InboundEventRefusalKind.NO_PROVIDER_KEY),
        ({"text": "  "}, InboundEventRefusalKind.NO_CONTENT),
        ({"text": "/start"}, InboundEventRefusalKind.INGRESS_POLICY),
        (
            {"raw": {"interaction_kind": "interaction_response", "response": "yes"}},
            InboundEventRefusalKind.MALFORMED_RESPONSE,
        ),
        (
            {
                "raw": {
                    "interaction_kind": "interaction_response",
                    "response": _AN_ANSWER,
                }
            },
            InboundEventRefusalKind.MALFORMED_RESPONSE,
        ),
        (
            {
                "raw": {
                    "interaction_kind": "interaction_response",
                    "request_message_id": "request-1",
                    "response": {"intent": "approval", "decision": "perhaps"},
                }
            },
            InboundEventRefusalKind.RESPONSE_CONTRACT,
        ),
    ],
)
def test_an_event_ingress_cannot_validate_is_refused_with_its_kind(
    update: dict[str, object], kind: InboundEventRefusalKind
) -> None:
    """IM-REFUSE-002: an inadmissible event is one exception type with a kind."""

    with pytest.raises(InboundEventRefused) as refused:
        normalize_im_event(
            _profile(), _event().model_copy(update=update), occurred_at=OccurredAt(1.0)
        )

    assert refused.value.kind is kind


@pytest.mark.anyio
async def test_a_response_that_names_no_request_of_the_job_is_refused() -> None:
    """IM-TGCARD-004: a press on a card no delivery recorded commits nothing."""

    runtime = _runtime((_CONTEXT, ChannelId("channel-1")))
    press = _event().model_copy(
        update={
            "text": "",
            "reply_to_message_id": "4242",
            "raw": {"interaction_kind": "interaction_response", "response": _AN_ANSWER},
        }
    )

    with pytest.raises(InboundEventRefused) as refused:
        await CommunicationIngressService(
            runtime, approval_grants=HostApprovalGrants(), always_allow=None
        ).ingest(
            normalize_im_event(_profile(), press, occurred_at=runtime.command_time())
        )

    assert refused.value.kind is InboundEventRefusalKind.UNKNOWN_REQUEST
    assert refused.value.request_reference == "4242"
    assert runtime.context_commands == []


# A canonical MessageId is a 64-character digest.
_CHOICE_REQUEST_ID = MessageId(sha256(b"a choice request").hexdigest())
_CHOICE_REQUEST = ChooseOneRequest(
    intent=InteractionIntent.CHOOSE_ONE,
    title="Drink",
    body="Choose a drink.",
    question="Which drink?",
    options=(
        ChoiceOption(value="tea", label="Tea"),
        ChoiceOption(value="coffee", label="Coffee"),
    ),
)


def _context_asking_a_choice(
    platform: str, chat_id: str, *, card_message_id: str | None = None
) -> tuple[_Runtime, GatewayProfile]:
    """One Context whose Run asked `_CHOICE_REQUEST` on a provider chat.

    `card_message_id` records the request's succeeded delivery as that provider
    message, which is how a press on the card finds its request.
    """

    profile = GatewayProfile(
        profile_id=GatewayProfileId(f"{platform}:main"),
        owner=IMProfileOwner.context(_CHOICE_CONTEXT),
        platform=platform,
        connection_name="main",
    )
    endpoint_id = im_session_endpoint_id(platform, "main", chat_id)
    communication = complete_communication(
        memberships=(
            ChannelMembership(
                channel_id=ChannelId("channel-1"), endpoint_id=endpoint_id
            ),
        ),
        messages=(
            PostedCommunicationMessage(
                message_id=_CHOICE_REQUEST_ID,
                channel_id=ChannelId("channel-1"),
                sender_endpoint_id=endpoint_id,
                content=InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=_CHOICE_CONTEXT,
                    run_id=_CHOICE_RUN,
                    request=_CHOICE_REQUEST,
                ),
                attachments=(),
                reply_to=None,
                occurred_at=OccurredAt(1.0),
                origin=None,
            ),
        ),
    )
    deliveries = (
        ()
        if card_message_id is None
        else (
            DeliveryRecord(
                delivery_id=DeliveryId("delivery-choice-1"),
                message_id=_CHOICE_REQUEST_ID,
                endpoint_id=endpoint_id,
                provider_target=ImDeliveryTarget(
                    binding=HostControlDeliveryBinding(),
                    kind=DeliveryTargetKind.IM,
                    provider=platform,
                    chat_id=chat_id,
                    profile_id=None,
                    profile_owner=None,
                ),
                phase=DeliveryPhase.SUCCEEDED,
                completed_attempts=1,
                provider_receipt=ProviderReceipt(receipt_id=card_message_id),
            ),
        )
    )
    runtime = _Runtime(
        state=InstanceState(
            settings=build_empty_instance_settings(),
            gateways=InstanceGatewayState(profiles=(profile,)),
        ),
        contexts={
            _CHOICE_CONTEXT: ContextState(
                record=ContextRecord(
                    context_id=_CHOICE_CONTEXT,
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    title="Gateway choice",
                    instructions="Answer a provider interaction request",
                ),
                communication=communication,
                delivery=DeliveryState(deliveries=deliveries),
            )
        },
    )
    return runtime, profile


def _committed_choice_answer(runtime: _Runtime) -> ChooseOneResponse:
    assert len(runtime.context_commands) == 1
    posted = PostCommunicationMessage.model_validate(
        runtime.context_commands[0][1].data
    )
    assert posted.reply_to == _CHOICE_REQUEST_ID
    assert isinstance(posted.content, InteractionResponseContent)
    response = posted.content.response
    assert isinstance(response, ChooseOneResponse)
    return response


@pytest.mark.anyio
async def test_text_typed_on_a_feishu_choice_card_reaches_the_run_as_its_answer(
    monkeypatch,
) -> None:
    """Card as built, action as the SDK hands it over, event as the adapter queued it."""

    runtime, profile = _context_asking_a_choice("feishu", "chat-1")
    interaction = render_interaction_request(_CHOICE_REQUEST)
    assert isinstance(interaction, FormInteraction)
    transport = ScriptedFeishuTransport(monkeypatch)
    adapter = builtin_plugin_module("feishu", "adapter").FeiShuAdapter(
        egress=host_configured_egress,
        app_id="app",
        app_secret="secret",  # pragma: allowlist secret
        connection_name="main",
        queue_config=IngressQueuesConfig().feishu,
    )
    await adapter.connect()
    try:
        await adapter.send_interaction("chat-1", str(_CHOICE_REQUEST_ID), interaction)
        values = card_values(transport.cards[-1])
        submit_value = next(
            value for value in values if value.get("action") == "form_response"
        )
        callback = asyncio.create_task(
            transport.click(submit_value, form_value={"custom_text": "Oat milk"})
        )
        event = await asyncio.wait_for(
            anext(adapter.events()), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        result = await CommunicationIngressService(
            runtime, approval_grants=HostApprovalGrants(), always_allow=None
        ).ingest(normalize_im_event(profile, event, occurred_at=runtime.command_time()))
        await adapter.acknowledge(event)
        await callback
    finally:
        transport.close()
        await adapter.disconnect()

    assert result is not None and result.submitted_effect_count == 1
    answer = _committed_choice_answer(runtime)
    assert answer.selected_value is None
    assert answer.custom_text == "Oat milk"


@pytest.mark.anyio
async def test_an_option_pressed_on_a_telegram_choice_reaches_the_run_as_its_answer() -> (
    None
):
    """Card as the adapter sent it, press as it parses, request found by its delivery."""

    card_message_id = 900
    runtime, profile = _context_asking_a_choice(
        "telegram", "777", card_message_id=str(card_message_id)
    )
    payloads = []

    def respond(request):
        payloads.append(
            json.loads(request.content) if request.content else dict(request.url.params)
        )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {
                    "id": 1,
                    "is_bot": True,
                    "username": "fixture",
                    "message_id": card_message_id,
                },
            },
        )

    adapter = TelegramAdapter(
        egress=configured_transport_egress(httpx.MockTransport(respond)),
        token="test-token",
    )
    await adapter.connect()
    try:
        sent = await adapter.send_interaction(
            "777", str(_CHOICE_REQUEST_ID), render_interaction_request(_CHOICE_REQUEST)
        )
    finally:
        await adapter.disconnect()
    assert sent.message_ref.message_id == str(card_message_id)
    payload = next(payload for payload in payloads if "reply_markup" in payload)
    buttons = [
        button for row in payload["reply_markup"]["inline_keyboard"] for button in row
    ]
    assert [button["text"] for button in buttons] == ["Tea", "Coffee"]

    event = parse_telegram_callback_query(
        {
            "id": "callback-1",
            "data": buttons[0]["callback_data"],
            "from": {"id": 42, "first_name": "Alice"},
            "message": {"message_id": card_message_id, "chat": {"id": 777}},
        }
    )
    assert event is not None
    result = await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest(normalize_im_event(profile, event, occurred_at=runtime.command_time()))

    assert result is not None and result.submitted_effect_count == 1
    answer = _committed_choice_answer(runtime)
    assert answer.selected_value == "tea"
    assert answer.custom_text == ""


@pytest.mark.anyio
async def test_a_refused_attachment_is_stated_to_the_routed_context_beside_its_message() -> (
    None
):
    approval_grants = HostApprovalGrants()
    runtime = _runtime((_CONTEXT, ChannelId("channel-1")))
    event = _event().model_copy(
        update={
            "refused_items": (
                RefusedInboundItem(name="video.mp4", reason="over the limit"),
            )
        }
    )

    await CommunicationIngressService(
        runtime, approval_grants=approval_grants, always_allow=None
    ).ingest(normalize_im_event(_profile(), event, occurred_at=runtime.command_time()))
    # A redelivery of the same event states the refusal under the same identity.
    await CommunicationIngressService(
        runtime, approval_grants=approval_grants, always_allow=None
    ).ingest(normalize_im_event(_profile(), event, occurred_at=runtime.command_time()))

    names = [command.name for _context_id, command in runtime.context_commands]
    assert names == [RECORD_SOURCE_FAILURE, POST_MESSAGE] * 2
    first, _post, again, _repost = runtime.context_commands
    assert first[0] == _CONTEXT
    refused = RecordSourceFailure.model_validate(first[1].data)
    assert refused.handling is SourceHandling.ITEM_REFUSED
    assert refused.owner_context_id == _CONTEXT
    assert refused.source.kind is SourceKind.IM
    assert refused.item == "video.mp4"
    assert again[1].command_id == first[1].command_id


@pytest.mark.anyio
async def test_an_event_whose_every_item_was_refused_still_reaches_its_context() -> (
    None
):
    runtime = _runtime((_CONTEXT, ChannelId("channel-1")))
    event = _event().model_copy(
        update={
            "text": "",
            "refused_items": (
                RefusedInboundItem(name="video.mp4", reason="over the limit"),
            ),
        }
    )

    await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest(normalize_im_event(_profile(), event, occurred_at=runtime.command_time()))

    assert [command.name for _context_id, command in runtime.context_commands] == [
        RECORD_SOURCE_FAILURE
    ]


@pytest.mark.anyio
async def test_a_dead_connection_is_stated_to_every_context_it_routes_to() -> None:
    runtime = _runtime(
        (_CONTEXT, ChannelId("channel-1")),
        (ContextId("context-2"), ChannelId("channel-2")),
    )
    other = _profile().model_copy(update={"connection_name": "other"})
    service = CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    )

    routed = await service.source_contexts(_profile())
    assert set(routed) == {_CONTEXT, ContextId("context-2")}
    assert await service.source_contexts(other) == ()

    await service.state_source(
        _profile(),
        routed,
        handling=SourceHandling.UNAVAILABLE,
        occurrence="episode-1",
        reason="provider websocket closed",
    )
    await service.state_source(
        _profile(), routed, handling=SourceHandling.UNAVAILABLE, occurrence="episode-1"
    )

    stated = [
        (context_id, RecordSourceFailure.model_validate(command.data), command)
        for context_id, command in runtime.context_commands
    ]
    assert {context_id for context_id, _fact, _command in stated} == set(routed)
    assert all(fact.owner_context_id == context_id for context_id, fact, _c in stated)
    assert all(fact.source.kind is SourceKind.IM for _c, fact, _cmd in stated)
    assert all(fact.source.name == "main" for _c, fact, _cmd in stated)
    # Stating the same episode again commits under the same identities.
    first, second = stated[:2], stated[2:]
    assert [c.command_id for _x, _f, c in first] == [
        c.command_id for _x, _f, c in second
    ]


@pytest.mark.anyio
async def test_a_context_scoped_connection_states_its_owner_before_any_message() -> (
    None
):
    runtime = _runtime()
    runtime.contexts[_CONTEXT] = _runtime((_CONTEXT, ChannelId("c"))).contexts[_CONTEXT]
    service = CommunicationIngressService(
        runtime,
        owner_context_id=_CONTEXT,
        approval_grants=HostApprovalGrants(),
        always_allow=None,
    )

    assert await service.source_contexts(
        _profile().model_copy(update={"connection_name": "unrouted"})
    ) == (_CONTEXT,)


@pytest.mark.anyio
async def test_live_ingress_without_authenticated_account_is_explicitly_refused() -> (
    None
):
    runtime = _runtime((_CONTEXT, ChannelId("channel-1")))
    with pytest.raises(InboundEventRefused) as failure:
        await CommunicationIngressService(
            runtime, approval_grants=HostApprovalGrants(), always_allow=None
        ).ingest_provider_event(_profile(), _event())
    assert failure.value.kind is InboundEventRefusalKind.DISCOVERY_PRESERVATION
    assert runtime.context_commands == []
