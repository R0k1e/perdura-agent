"""Whether an inbound Message is directed, separately from whether it exists.

Ingress answers two questions that used to be one. `ingress_rejection_reason`
decides whether a provider event may become a canonical Message at all, and one
`MessageAddressing` fact on the posted Message decides whether it addresses a
Context. A group message the Agent was not addressed in is recorded as Channel
history and does not interrupt the Agent; everything else behaves as before.

These drive `CommunicationIngressService` because that is where the decision is
made. Whether each provider reports a mention correctly is a separate contract,
owned by that provider's parser tests.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_execution import bind_responsible, read_responsible
from helpers.im_delivery import prepared_im_delivery_binding
from helpers.instance_state import build_empty_instance_settings
from loguru import logger
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.endpoint import EndpointKind, im_session_endpoint_id
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMChatType,
    IMEvent,
    IMRole,
    InboundEventRefusalKind,
    InboundEventRefused,
    gateway_profile_id,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.resource import MediaType
from perdura.abi.tool.availability import AgentRole
from perdura.app.gateway_ingress_use_cases import CommunicationIngressService
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.communication.message_commands import PostCommunicationMessage
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    ImDeliveryTarget,
    MessageAddressing,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
)
from perdura.kernel.communication.reducer import (
    ChannelMembership,
    CommunicationState,
    EndpointProjection,
)
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import GoalApprovalGrants
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import RECORD_REPLY_REFUSAL
from perdura.kernel.context.work.models import (
    WorkItemRecord,
    WorkPhase,
    WorkState,
    WorkWaitRegistration,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.reply_refusal import (
    InboundReplyRefusalReason,
    RecordInboundReplyRefusal,
)
from perdura.kernel.context.work.wait import MessageMatch, MessageWorkWait
from perdura.kernel.delivery.models import (
    DeliveryPhase,
    DeliveryRecord,
    DeliveryState,
    ProviderReceipt,
)
from perdura.kernel.instance.gateways import (
    GatewayProfile,
    InstanceGatewayState,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    DeliveryId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RunId,
    WorkItemId,
)

_CONTEXT = ContextId("context-1")
_RUN = RunId("run-1")
_CHANNEL = ChannelId("channel-1")
_ENDPOINT = im_session_endpoint_id("telegram", "main", "chat-1")


@dataclass
class _Runtime:
    state: InstanceState
    contexts: dict[ContextId, ContextState]
    instance_commands: list[Command] = field(default_factory=list)
    context_commands: list[tuple[ContextId, Command]] = field(default_factory=list)
    resources: _ResourceService = field(default_factory=lambda: _ResourceService())

    async def read_instance_command_receipt(self, command_id):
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
        profile_id=gateway_profile_id(
            IMProfileOwner.context(_CONTEXT), "telegram", "main"
        ),
        owner=IMProfileOwner.context(_CONTEXT),
        platform="telegram",
        connection_name="main",
    )


def _admitted_context() -> ContextState:
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=_CONTEXT,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Inbound addressing",
                goal="Route admitted Messages to a Context",
            ),
        )
    )
    lineage = ContextLineage(nodes=(state.record,))
    return admit_run(
        state,
        RunInvocation(
            context_id=_CONTEXT,
            run_id=_RUN,
            operation_id=OperationId("inbound-addressing-invocation"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )


def _runtime(
    *,
    agent_sent: MessageId | None = None,
    waiting: bool = False,
) -> _Runtime:
    """One Context whose IM Endpoint is a member of the chat's Channel.

    ``agent_sent`` records that the Agent already delivered that canonical
    Message into this chat and the provider acknowledged it as
    ``provider-parent-99``, which is what makes a reply to it resolvable.
    ``waiting`` registers a Message wait on that outbound id.
    """

    delivery = DeliveryState()
    if agent_sent is not None:
        delivery = DeliveryState(
            deliveries=(
                DeliveryRecord(
                    delivery_id=DeliveryId("delivery-1"),
                    message_id=agent_sent,
                    endpoint_id=_ENDPOINT,
                    provider_target=ImDeliveryTarget(
                        kind=DeliveryTargetKind.IM,
                        provider="telegram",
                        chat_id="chat-1",
                        profile_id=gateway_profile_id(
                            IMProfileOwner.instance(), "telegram", "main"
                        ),
                        profile_owner=IMProfileOwner.instance(),
                        binding=prepared_im_delivery_binding(
                            owner=IMProfileOwner.instance(),
                            platform="telegram",
                            name="main",
                            identity=IMAccountPermissionIdentity(
                                principal="addressing-fixture-bot",
                                service="https://telegram.example.test",
                            ),
                        ),
                    ),
                    phase=DeliveryPhase.SUCCEEDED,
                    completed_attempts=1,
                    provider_receipt=ProviderReceipt(receipt_id="provider-parent-99"),
                ),
            )
        )
    work = WorkState()
    if waiting:
        if agent_sent is None:
            raise ValueError("_runtime waiting requires agent_sent")
        work = WorkState(
            items=(
                WorkItemRecord(
                    work_item_id=WorkItemId("work-1"),
                    context_id=_CONTEXT,
                    goal="await the operator's reply",
                    phase=WorkPhase.ACTIVE,
                    origin=WorkItemOrigin.AGENT,
                    active_wait=WorkWaitRegistration(
                        run_id=_RUN,
                        registration_id=MessageId("wait-1"),
                        registration_position=LogPosition(1),
                        wait=MessageWorkWait(
                            matches=(MessageMatch(reply_to=agent_sent),),
                        ),
                    ),
                ),
            )
        )
    context = _admitted_context().model_copy(
        update={
            "communication": CommunicationState(
                endpoints=(
                    EndpointProjection(
                        endpoint=CommunicationEndpoint(
                            endpoint_id=_ENDPOINT,
                            descriptor=ImEndpointDescriptor(
                                kind=EndpointKind.IM,
                                platform="telegram",
                                connection="main",
                                name="main",
                                session="chat-1",
                                owner_context_id=_CONTEXT,
                                profile_id=_profile().profile_id,
                                profile_owner=_profile().owner,
                                setup_account=prepared_im_delivery_binding(
                                    owner=_profile().owner,
                                    platform="telegram",
                                    name="main",
                                    identity=IMAccountPermissionIdentity(
                                        principal="addressing-fixture-bot",
                                        service="https://telegram.example.test",
                                    ),
                                ).account,
                            ),
                        ),
                        registered_at=OccurredAt(1),
                    ),
                ),
                memberships=(
                    ChannelMembership(channel_id=_CHANNEL, endpoint_id=_ENDPOINT),
                ),
            ),
            "delivery": delivery,
            "work": work,
        }
    )
    return _Runtime(
        state=InstanceState(
            settings=build_empty_instance_settings(),
            gateways=InstanceGatewayState(profiles=(_profile(),)),
        ),
        contexts={_CONTEXT: context},
    )


def _event(
    *,
    chat_type: IMChatType = IMChatType.GROUP,
    mentions_agent: bool | None = False,
    reply_to_message_id: str = "",
    text: str = "when is the deploy window",
) -> IMEvent:
    return IMEvent(
        chat_id="chat-1",
        sender_id="user-1",
        sender_name="User",
        text=text,
        message_id="provider-message-1",
        chat_type=chat_type,
        mentions_agent=mentions_agent,
        reply_to_message_id=reply_to_message_id,
        source_account_identity=IMAccountPermissionIdentity(
            principal="addressing-fixture-bot", service="https://telegram.example.test"
        ),
        raw={},
    )


async def _ingest(runtime: _Runtime, event: IMEvent) -> None:
    await CommunicationIngressService(
        runtime, goal_grants=GoalApprovalGrants()
    ).ingest_provider_event(_profile(), event)


def _posted(runtime: _Runtime) -> PostCommunicationMessage:
    assert len(runtime.context_commands) == 1
    return PostCommunicationMessage.model_validate(runtime.context_commands[0][1].data)


@pytest.mark.anyio
async def test_a_group_message_addressed_to_nobody_is_recorded_without_waking() -> None:
    """The Channel keeps the conversation; the Agent is not interrupted by it."""

    runtime = _runtime()

    await _ingest(runtime, _event())

    assert _posted(runtime).addressing is MessageAddressing.AMBIENT


@pytest.mark.anyio
async def test_a_group_mention_of_the_agent_wakes_it() -> None:
    runtime = _runtime()

    await _ingest(runtime, _event(mentions_agent=True))

    assert _posted(runtime).addressing is MessageAddressing.DIRECTED


@pytest.mark.anyio
async def test_a_group_reply_to_the_agents_own_message_wakes_it() -> None:
    """Replying is how a human addresses an author; nobody mentions again."""

    parent = MessageId("canonical-parent-1")
    runtime = _runtime(agent_sent=parent)

    await _ingest(
        runtime,
        _event(mentions_agent=False, reply_to_message_id="provider-parent-99"),
    )

    posted = _posted(runtime)
    assert posted.reply_to == parent
    assert posted.addressing is MessageAddressing.DIRECTED


@pytest.mark.anyio
async def test_a_group_reply_to_a_third_party_does_not_wake_the_agent() -> None:
    """No delivery of the Agent's own carries that receipt, so it addresses someone else."""

    runtime = _runtime(agent_sent=MessageId("canonical-parent-1"))

    await _ingest(
        runtime,
        _event(mentions_agent=False, reply_to_message_id="provider-parent-other"),
    )

    posted = _posted(runtime)
    assert posted.reply_to is None
    assert posted.addressing is MessageAddressing.AMBIENT


@pytest.mark.anyio
async def test_a_direct_message_always_wakes_the_agent() -> None:
    runtime = _runtime()

    await _ingest(runtime, _event(chat_type=IMChatType.DIRECT, mentions_agent=False))

    assert _posted(runtime).addressing is MessageAddressing.DIRECTED


@pytest.mark.anyio
async def test_an_unclassifiable_chat_type_wakes_the_agent() -> None:
    """Never withhold a message because the conversation could not be classified."""

    runtime = _runtime()

    await _ingest(runtime, _event(chat_type=IMChatType.UNKNOWN, mentions_agent=False))

    assert _posted(runtime).addressing is MessageAddressing.DIRECTED


@pytest.mark.anyio
async def test_an_undetermined_mention_wakes_the_agent() -> None:
    """An adapter that could not resolve the Agent's own identity reports None."""

    runtime = _runtime()

    await _ingest(runtime, _event(mentions_agent=None))

    assert _posted(runtime).addressing is MessageAddressing.DIRECTED


@pytest.mark.anyio
async def test_unrouted_ingress_without_canonical_custody_is_explicitly_refused() -> (
    None
):
    """This routing fixture cannot claim custody without canonical configuration."""

    runtime = _Runtime(
        state=InstanceState(
            settings=build_empty_instance_settings(),
            gateways=InstanceGatewayState(profiles=(_profile(),)),
        ),
        contexts={_CONTEXT: _admitted_context()},
    )
    records: list[object] = []
    sink_id = logger.add(records.append)
    try:
        with pytest.raises(InboundEventRefused) as failure:
            await _ingest(runtime, _event(chat_type=IMChatType.DIRECT))
    finally:
        logger.remove(sink_id)

    assert runtime.context_commands == []
    assert failure.value.kind is InboundEventRefusalKind.DISCOVERY_PRESERVATION
    unrouted = [str(record) for record in records if "no destination" in str(record)]
    assert unrouted == []


@pytest.mark.anyio
async def test_a_refusal_leaves_a_record_naming_its_reason() -> None:
    runtime = _runtime()
    records: list[object] = []
    sink_id = logger.add(records.append)
    try:
        await _ingest(runtime, _event(text="/start", mentions_agent=True))
    finally:
        logger.remove(sink_id)

    assert runtime.context_commands == []
    refusals = [str(record) for record in records if "refused by policy" in str(record)]
    assert len(refusals) == 1
    assert "control_command" in refusals[0]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "event",
    (
        pytest.param(
            _event(mentions_agent=True).model_copy(update={"role": IMRole.AGENT}),
            id="self-authored",
        ),
        pytest.param(
            _event(text="/start", mentions_agent=True),
            id="control-command",
        ),
    ),
)
async def test_existence_refusals_are_unchanged(event: IMEvent) -> None:
    """Self-authored and control-command traffic still becomes no Message at all."""

    runtime = _runtime()

    await _ingest(runtime, event)

    assert runtime.context_commands == []


@pytest.mark.anyio
async def test_a_refused_reply_to_a_waited_on_send_mints_the_waiter_fact() -> None:
    """A control-command reply reaches the waiting Run as a refusal fact."""

    parent = MessageId("canonical-parent-1")
    runtime = _runtime(agent_sent=parent, waiting=True)

    await _ingest(
        runtime,
        _event(text="/ignore", reply_to_message_id="provider-parent-99"),
    )

    assert len(runtime.context_commands) == 1
    context_id, command = runtime.context_commands[0]
    assert context_id == _CONTEXT
    assert command.name == RECORD_REPLY_REFUSAL
    payload = RecordInboundReplyRefusal.model_validate(command.data)
    assert payload.outbound_message_id == parent
    assert payload.owner_context_id == _CONTEXT
    assert payload.reason is InboundReplyRefusalReason.CONTROL_COMMAND
    assert payload.cause


@pytest.mark.anyio
async def test_an_unrelated_control_command_mints_no_waiter_fact() -> None:
    """A refused inbound that is not a waited-on reply stays a Host log."""

    runtime = _runtime(
        agent_sent=MessageId("canonical-parent-1"),
        waiting=True,
    )

    await _ingest(runtime, _event(text="/help"))

    assert runtime.context_commands == []


@pytest.mark.anyio
async def test_an_admitted_reply_to_a_waited_on_send_still_posts() -> None:
    parent = MessageId("canonical-parent-1")
    runtime = _runtime(agent_sent=parent, waiting=True)

    await _ingest(
        runtime,
        _event(text="the window is Friday", reply_to_message_id="provider-parent-99"),
    )

    posted = _posted(runtime)
    assert posted.reply_to == parent
    assert posted.addressing is MessageAddressing.DIRECTED
