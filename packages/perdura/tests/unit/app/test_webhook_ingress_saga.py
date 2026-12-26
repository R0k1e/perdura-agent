from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import pytest
from helpers.instance_rows import after_commands, run_command, with_views
from helpers.instance_state import (
    build_empty_instance_state,
)
from helpers.instance_with_entries import InstanceWithEntries
from helpers.stored_ingress import (
    StoredIngress,
    agent_posts,
    agent_sent,
    open_ingress,
    routed,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.notice.message import Message
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    im_session_endpoint_id,
)
from perdura.abi.plugin.events import (
    RECORD_EXTERNAL_EVENT_FIRE,
    REGISTER_EVENT_SUBSCRIPTION,
    EventSubscription,
    EventSubscriptionOrigin,
    RegisterEventSubscription,
    WebhookEventSource,
)
from perdura.abi.plugin.gateway import (
    CommittedIMIngressIntent,
    GatewayProfile,
    IMEvent,
    IMIngressMechanism,
    gateway_profile_id,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest, InteractionIntent
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    MessagingAccountPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.abi.plugin.webhook import WebhookDeliveryReceived, WebhookIMSource
from perdura.app.always_allow_settings import AlwaysAllowSettings
from perdura.app.webhook_ingress_saga import (
    CommittedWebhookIngressSaga,
    WebhookIngressFailureKind,
)
from perdura.kernel.communication.interaction_commands import RESOLVE_INTERACTION
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
    InteractionRequestContent,
    MessageContentKind,
)
from perdura.kernel.context.events.firing_rows import subscription_row
from perdura.kernel.context.events.source_failure import (
    RECORD_SOURCE_FAILURE,
    RecordSourceFailure,
    SourceHandling,
)
from perdura.kernel.context.events.subscription_rows import SUBSCRIPTION_COMMANDS
from perdura.kernel.context.models import INITIAL_PERMISSION_GOAL_EPOCH
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.scheduling.models import SubscriptionId
from perdura.kernel.instance.gateways import InstanceGatewayState
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.webhooks import (
    ReceiveWebhookDelivery,
    RecordWebhookTargetOutcome,
    RegisterWebhookEndpoint,
    WebhookAuthKind,
    WebhookEndpointConfig,
    WebhookEndpointId,
    WebhookEventTarget,
    WebhookSecretRef,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    SecretBindingId,
)


async def _unchanged_event(profile: GatewayProfile, event: IMEvent) -> IMEvent:
    del profile
    return event


pytestmark = pytest.mark.anyio

_CONTEXT_ID = ContextId("context-1")


def _account():
    return MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.instance(),
        platform="chat_vendor",
        profile_name="main",
        account_identity="fixture-authenticated-principal",
        service_identity="fixture-configured-service",
    )


def _committed(
    targets: tuple[WebhookEventTarget, ...] = (),
    *,
    deliver_only: bool = False,
):
    profile_id = gateway_profile_id(IMProfileOwner.instance(), "chat_vendor", "main")
    profile = GatewayProfile(
        profile_id=profile_id,
        owner=IMProfileOwner.instance(),
        platform="chat_vendor",
        connection_name="main",
    )
    config = WebhookEndpointConfig(
        endpoint_id=WebhookEndpointId("chat_vendor-main"),
        provider="chat_vendor",
        targets=targets,
        public_base_url="https://perdura.example",
        enabled_mechanisms=frozenset({IMIngressMechanism.WEBHOOK}),
        profile_id=None if deliver_only else profile_id,
        **(
            {
                "deliver_only": True,
                "auth_kind": WebhookAuthKind.HMAC_SHA256,
                "credential_ref": WebhookSecretRef("secret-ref"),
                "credential_binding": SecretBindingMetadata(
                    name="secret-ref",
                    owner=IMProfileOwner.context(_CONTEXT_ID),
                    binding_identity=SecretBindingId("fixture-webhook-saga-binding"),
                ),
                "owner_context_id": _CONTEXT_ID,
                "name": "orders",
            }
            if deliver_only
            else {
                "auth_kind": WebhookAuthKind.HMAC_SHA256,
                "credential_ref": WebhookSecretRef("im-signing"),
                "credential_binding": SecretBindingMetadata(
                    name="im-signing",
                    owner=IMProfileOwner.instance(),
                    binding_identity=SecretBindingId("im-signing-lifetime"),
                ),
                "im_account": _account(),
            }
        ),
    )
    initial = with_views(
        build_empty_instance_state(), gateways=InstanceGatewayState(profiles=(profile,))
    )
    registered = after_commands(
        initial,
        RegisterWebhookEndpoint(
            config=config,
            message_id=MessageId("registered"),
            occurred_at=OccurredAt(1.0),
        ),
    )
    binding = config.credential_binding
    assert binding is not None
    delivered, (delivery_message,) = run_command(
        registered,
        ReceiveWebhookDelivery(
            endpoint_id=config.endpoint_id,
            im_source=None
            if deliver_only
            else WebhookIMSource(
                profile=profile,
                account=_account(),
                credential_binding=binding,
            ),
            delivery_id=None,
            event_name="chat_vendor.webhook",
            payload={
                "update_id": 1,
                "message": {
                    "message_id": 5,
                    "from": {"id": 9, "first_name": "Bob"},
                    "chat": {"id": 100},
                    "text": "hello",
                },
            },
            headers=(),
            message_id=MessageId("delivery"),
            occurred_at=OccurredAt(2.0),
        ),
    )
    return delivered, delivery_message


class _Runtime(StoredIngress):
    """An Instance whose webhook outcomes are kept, with one failing Context."""

    failing_contexts: frozenset[ContextId] = frozenset()
    committed: Message

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        if context_id in self.failing_contexts:
            raise RuntimeError("sentinel provider payload must not be persisted")
        return await super().submit(context_id, command, deadline=deadline)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        if isinstance(command.data, RecordWebhookTargetOutcome):
            self.state = after_commands(self.state, command.data)
        return await super().submit_instance(command)


def _person() -> CommunicationEndpoint:
    return CommunicationEndpoint(
        endpoint_id=im_session_endpoint_id("chat_vendor", "main", "100"),
        descriptor=ImEndpointDescriptor(
            kind=EndpointKind.IM,
            platform="chat_vendor",
            connection="main",
            session="100",
            name="Bob",
            owner_context_id=_CONTEXT_ID,
            profile_id=gateway_profile_id(
                IMProfileOwner.instance(), "chat_vendor", "main"
            ),
            profile_owner=IMProfileOwner.instance(),
            setup_account=_account(),
        ),
    )


@pytest.fixture
async def open_runtime(tmp_path: Path) -> AsyncIterator[Callable[..., Awaitable]]:
    """An Instance holding one committed delivery, and its stored Contexts.

    Each target's Context holds the webhook subscription the target names.
    """

    opened: list[_Runtime] = []

    async def open_one(
        *,
        bound: bool,
        targets: tuple[WebhookEventTarget, ...] = (),
        failing_contexts: frozenset[ContextId] = frozenset(),
        deliver_only: bool = False,
        drop_endpoint: bool = False,
    ) -> _Runtime:
        state, committed = _committed(targets, deliver_only=deliver_only)
        if drop_endpoint:
            state = with_views(
                state,
                webhooks=state.webhooks.model_copy(update={"endpoints": ()}),
            )
        contexts: dict[ContextId, tuple] = {
            _CONTEXT_ID: routed(_CONTEXT_ID, ChannelId("channel-1"), _person())
            if bound
            else ()
        }
        for target in targets:
            if target.context_id not in failing_contexts:
                contexts.setdefault(target.context_id, ())
        runtime = await open_ingress(
            tmp_path,
            GatewayProfile(
                profile_id=gateway_profile_id(
                    IMProfileOwner.instance(), "chat_vendor", "main"
                ),
                owner=IMProfileOwner.instance(),
                platform="chat_vendor",
                connection_name="main",
            ),
            contexts,
            runtime=_Runtime,
        )
        opened.append(runtime)
        runtime.state = state
        runtime.committed = committed
        runtime.failing_contexts = failing_contexts
        for target in targets:
            if target.context_id not in failing_contexts:
                await _subscribe(runtime, target)
        return runtime

    yield open_one
    for runtime in opened:
        await runtime.aclose()


async def _subscribe(runtime: _Runtime, target: WebhookEventTarget) -> None:
    await runtime.contexts[target.context_id].store.run(
        SUBSCRIPTION_COMMANDS,
        REGISTER_EVENT_SUBSCRIPTION,
        RegisterEventSubscription(
            subscription=EventSubscription(
                subscription_id=target.subscription_id,
                owner_context_id=target.context_id,
                source=WebhookEventSource(endpoint_id="chat_vendor-main"),
                filesystem_source=None,
                action=None,
                origin=EventSubscriptionOrigin.AGENT,
            ),
            event_message_id=MessageId(f"registered-{target.subscription_id}"),
            occurred_at=OccurredAt(1.0),
        ),
        command_id=f"register-{target.subscription_id}",
    )


async def _fired(runtime: _Runtime, target: WebhookEventTarget) -> int:
    record = await runtime.read(
        target.context_id,
        lambda rows: subscription_row(rows, target.subscription_id),
    )
    return record.fire_count


class _Planner:
    def plan(
        self,
        endpoint: WebhookEndpointConfig,
        committed,
        *,
        connection_name: str,
        agent_identity: str = "",
    ) -> tuple[CommittedIMIngressIntent, ...]:
        del agent_identity
        return (
            CommittedIMIngressIntent(
                connection_name="main",
                event=IMEvent(
                    chat_id="100",
                    sender_id="9",
                    sender_name="Bob",
                    text="hello",
                    message_id="5",
                    raw={},
                ),
            ),
        )


async def test_committed_provider_webhook_submits_one_communication_command(
    open_runtime,
) -> None:
    runtime = await open_runtime(bound=True)

    result = await CommittedWebhookIngressSaga(
        _Planner(), enrich=_unchanged_event, approval_grants=HostApprovalGrants()
    ).execute(runtime, runtime.committed)

    assert result.submitted_effect_count == 1
    assert result.failures == ()
    assert len(runtime.submitted) == 1
    assert runtime.submitted[0][0] == _CONTEXT_ID


async def test_historical_unverified_webhook_fails_closed_without_submit(
    open_runtime,
) -> None:
    runtime = await open_runtime(bound=False)
    historical = WebhookDeliveryReceived.model_validate(
        runtime.committed.data.model_dump(exclude={"im_source"})
    )
    committed = runtime.committed.model_copy(update={"data": historical})

    result = await CommittedWebhookIngressSaga(
        _Planner(), enrich=_unchanged_event, approval_grants=HostApprovalGrants()
    ).execute(runtime, committed)

    assert runtime.submitted == []
    assert result.failures[0].kind is WebhookIngressFailureKind.IM_SOURCE_UNVERIFIED


async def test_one_target_failure_does_not_block_sibling_and_is_terminal(
    open_runtime,
) -> None:
    targets = (
        WebhookEventTarget(
            context_id=ContextId("context-failed"),
            subscription_id=SubscriptionId("subscription-failed"),
        ),
        WebhookEventTarget(
            context_id=ContextId("context-healthy"),
            subscription_id=SubscriptionId("subscription-healthy"),
        ),
    )
    runtime = await open_runtime(
        bound=True,
        targets=targets,
        failing_contexts=frozenset({ContextId("context-failed")}),
    )
    saga = CommittedWebhookIngressSaga(
        _Planner(), enrich=_unchanged_event, approval_grants=HostApprovalGrants()
    )

    first = await saga.execute(runtime, runtime.committed)
    commands_after_first = tuple(runtime.submitted)
    second = await saga.execute(runtime, runtime.committed)

    assert first.failures[0].kind is WebhookIngressFailureKind.TARGET_EFFECT_FAILED
    assert first.failures[0].error_message == (
        "Downstream webhook target submission failed."
    )
    assert [context_id for context_id, _command in commands_after_first] == [
        ContextId("context-healthy"),
        _CONTEXT_ID,
    ]
    # The failed target is not tried again, and the Message that is already
    # posted is not posted twice.
    assert second.failures == ()
    assert second.submitted_effect_count == 0
    assert tuple(runtime.submitted) == commands_after_first
    assert await _fired(runtime, targets[1]) == 1


class _ControlCommandReplyPlanner:
    def plan(
        self,
        endpoint: WebhookEndpointConfig,
        committed,
        *,
        connection_name: str,
        agent_identity: str = "",
    ) -> tuple[CommittedIMIngressIntent, ...]:
        del agent_identity
        return (
            CommittedIMIngressIntent(
                connection_name="main",
                event=IMEvent(
                    chat_id="100",
                    sender_id="9",
                    sender_name="Bob",
                    text="/ignore",
                    message_id="5",
                    reply_to_message_id="provider-parent-99",
                    raw={},
                ),
            ),
        )


async def test_deliver_only_endpoint_skips_im_planning(open_runtime) -> None:
    runtime = await open_runtime(bound=True, deliver_only=True)

    result = await CommittedWebhookIngressSaga(
        _Planner(), enrich=_unchanged_event, approval_grants=HostApprovalGrants()
    ).execute(runtime, runtime.committed)

    assert result.submitted_effect_count == 0
    assert result.failures == ()
    assert runtime.submitted == []


async def test_deliver_only_endpoint_fires_attached_targets(open_runtime) -> None:
    targets = (
        WebhookEventTarget(
            context_id=_CONTEXT_ID,
            subscription_id=SubscriptionId("subscription-1"),
        ),
    )
    runtime = await open_runtime(bound=True, deliver_only=True, targets=targets)

    result = await CommittedWebhookIngressSaga(
        _Planner(), enrich=_unchanged_event, approval_grants=HostApprovalGrants()
    ).execute(runtime, runtime.committed)

    assert result.submitted_effect_count == 1
    assert result.failures == ()
    assert len(runtime.submitted) == 1
    assert runtime.submitted[0][0] == _CONTEXT_ID
    assert runtime.submitted[0][1].name == RECORD_EXTERNAL_EVENT_FIRE
    assert await _fired(runtime, targets[0]) == 1


async def test_removed_endpoint_is_routed_with_no_effect(open_runtime) -> None:
    runtime = await open_runtime(bound=True, drop_endpoint=True)

    result = await CommittedWebhookIngressSaga(
        _Planner(), enrich=_unchanged_event, approval_grants=HostApprovalGrants()
    ).execute(runtime, runtime.committed)

    assert result.submitted_effect_count == 0
    assert result.failures == ()
    assert runtime.submitted == []


class _AlwaysAllowPlanner:
    def plan(
        self,
        endpoint: WebhookEndpointConfig,
        committed,
        *,
        connection_name: str,
        agent_identity: str = "",
    ) -> tuple[CommittedIMIngressIntent, ...]:
        del agent_identity
        return (
            CommittedIMIngressIntent(
                connection_name="main",
                event=IMEvent(
                    chat_id="100",
                    sender_id="9",
                    sender_name="Bob",
                    text="",
                    event_id="callback_query:1",
                    reply_to_message_id="900",
                    raw={
                        "interaction_kind": "interaction_response",
                        "request_message_id": "asked",
                        "response": {"intent": "approval", "decision": "always"},
                    },
                ),
            ),
        )


_REPORTS = AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target="/srv/reports")
_WRITE_REPORTS = PermissionRequest(
    requirements=(
        PermissionRequirement(
            object=FilesystemPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                namespace=FilesystemNamespace.HOST,
                owner_context_id=None,
                path=_REPORTS.target,
                extent=FilesystemObjectExtent.DIRECTORY,
            ),
            level=PermissionLevel.READ_WRITE,
        ),
    ),
    reason="Write",
)


@pytest.mark.parametrize("asked", [True, False])
async def test_a_press_that_came_by_webhook_is_taken_or_told(
    open_runtime, asked: bool
) -> None:
    """A press that is refused ends its delivery; nothing tries it again."""

    runtime = await open_runtime(bound=True)
    if asked:
        await agent_posts(
            runtime,
            _CONTEXT_ID,
            ChannelId("channel-1"),
            "asked",
            content=InteractionRequestContent(
                kind=MessageContentKind.INTERACTION_REQUEST,
                context_id=_CONTEXT_ID,
                run_id=None,
                request=ApprovalRequest(
                    intent=InteractionIntent.APPROVAL,
                    title="Write",
                    permissions=(_WRITE_REPORTS,),
                    goal_epoch=INITIAL_PERMISSION_GOAL_EPOCH,
                    always_allow=(_REPORTS,),
                ),
            ),
        )
    settings = InstanceWithEntries()
    told: list[tuple[str, str]] = []

    result = await CommittedWebhookIngressSaga(
        _AlwaysAllowPlanner(),
        enrich=_unchanged_event,
        approval_grants=HostApprovalGrants(),
        always_allow=AlwaysAllowSettings(settings),
        tell_untaken=lambda _profile, chat_id, refusal: told.append(
            (chat_id, refusal.told)
        ),
    ).execute(runtime, runtime.committed)

    if asked:
        assert [command.name for _, command in runtime.submitted] == [
            RESOLVE_INTERACTION
        ]
        assert settings.state.settings.always_allow == (_REPORTS,)
        assert told == [] and result.failures == ()
    else:
        assert runtime.submitted == []
        assert [item.kind for item in result.failures] == [
            WebhookIngressFailureKind.INGRESS_REFUSED
        ]
        ((chat_id, text),) = told
        assert chat_id == "100" and "no longer in use" in text


async def test_a_refused_reply_is_told_to_the_context_it_answered(open_runtime) -> None:
    runtime = await open_runtime(bound=True)
    await agent_posts(runtime, _CONTEXT_ID, ChannelId("channel-1"), "our-question")
    await agent_sent(
        runtime,
        _CONTEXT_ID,
        _person().endpoint_id,
        "provider-parent-99",
        MessageId("our-question"),
    )
    saga = CommittedWebhookIngressSaga(
        _ControlCommandReplyPlanner(),
        enrich=_unchanged_event,
        approval_grants=HostApprovalGrants(),
    )

    result = await saga.execute(runtime, runtime.committed)
    await saga.execute(runtime, runtime.committed)

    assert [item.kind for item in result.failures] == [
        WebhookIngressFailureKind.INGRESS_POLICY_REJECTED
    ]
    (context_id, told), (_again, repeated) = runtime.submitted
    assert context_id == _CONTEXT_ID
    assert told.name == RECORD_SOURCE_FAILURE
    refused = RecordSourceFailure.model_validate(told.data)
    assert refused.handling is SourceHandling.ITEM_REFUSED
    assert "our-question" in refused.item
    assert repeated.command_id == told.command_id


async def test_an_unrelated_webhook_control_command_mints_no_waiter_fact(
    open_runtime,
) -> None:
    runtime = await open_runtime(bound=True)
    await agent_posts(runtime, _CONTEXT_ID, ChannelId("channel-1"), "our-question")
    await agent_sent(
        runtime,
        _CONTEXT_ID,
        _person().endpoint_id,
        "provider-parent-different",
        MessageId("our-question"),
    )
    saga = CommittedWebhookIngressSaga(
        _ControlCommandReplyPlanner(),
        enrich=_unchanged_event,
        approval_grants=HostApprovalGrants(),
    )

    result = await saga.execute(runtime, runtime.committed)

    assert [item.kind for item in result.failures] == [
        WebhookIngressFailureKind.INGRESS_POLICY_REJECTED
    ]
    assert runtime.submitted == []
