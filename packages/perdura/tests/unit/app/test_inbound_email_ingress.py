"""Where a watched mail goes, and what has to exist before it can go there.

An IM Endpoint is the conversation, so IM ingress finds its destination by
asking which Channel that Endpoint is a member of. Email cannot be routed that
way: a subscription to a folder is not a conversation, and the Endpoint is the
correspondent — so the first message from a new correspondent would resolve
nothing, which is exactly the case a monitored mailbox exists for.

The binding decides instead. These drive the shared commit path with
a destination already resolved, which is what the email consumer supplies.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from helpers.instance_rows import instance_rows
from helpers.instance_state import build_empty_instance_settings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailAttachmentMeta,
    EmailDeliveryRoute,
    EmailEvent,
    EmailExecutionOwner,
)
from perdura.abi.plugin.endpoint import email_endpoint_id
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.resource import MediaType
from perdura.abi.tool.availability import AgentRole
from perdura.app.gateway_ingress_use_cases import (
    CommunicationIngressService,
    normalize_email_event,
)
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.kernel.communication.channel_commands import ADD_MEMBER, AddChannelMember
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    RegisterEndpoint,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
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
    MessageAddressing,
    TextMessageContent,
)
from perdura.kernel.communication.reducer import (
    ChannelMembership,
    CommunicationState,
    EndpointProjection,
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
)
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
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

_EMAIL_EXECUTION_OWNER = EmailExecutionOwner(
    context_id=ContextId("context"), run_id=RunId("run")
)

_CONTEXT = ContextId("context-1")
_CHANNEL = ChannelId("channel-operator-1")
_SENDER = "correspondent@example.test"


@dataclass
class _Runtime:
    state: InstanceRows
    contexts: dict[ContextId, ContextState]
    instance_commands: list[Command] = field(default_factory=list)
    context_commands: list[tuple[ContextId, Command]] = field(default_factory=list)
    resources: _ResourceService = field(default_factory=lambda: _ResourceService())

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
        return _receipt()

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.instance_commands.append(command)
        return _receipt()

    def command_time(self) -> OccurredAt:
        return OccurredAt(10.0)

    def context_resource_service(
        self, context_id: ContextId
    ) -> ResourceApplicationService:
        assert context_id in self.contexts
        return self.resources


class _ResourceService(ResourceApplicationService):
    def __init__(self) -> None:
        """Never reached: inbound mail carries no attachments yet."""

    async def register(
        self,
        *,
        idempotency_key: IdempotencyKey,
        data: bytes,
        media_type: MediaType,
        occurred_at: OccurredAt,
    ) -> ResourceId:
        raise AssertionError("inbound mail carries no attachments yet")


def _receipt() -> AppendReceipt:
    return AppendReceipt(
        first_position=LogPosition(1),
        last_position=LogPosition(1),
        message_ids=(MessageId("message-1"),),
    )


def _profile() -> GatewayProfile:
    return GatewayProfile(
        profile_id=GatewayProfileId("email:work"),
        owner=IMProfileOwner.instance(),
        platform="email",
        connection_name="work",
    )


def _event(
    *, uid: str = "7", in_reply_to: str = "", uidvalidity: str = "1"
) -> EmailEvent:
    return EmailEvent(
        imap_uid=uid,
        uidvalidity=uidvalidity,
        folder="INBOX",
        subject="deploy window",
        sender=EmailAddress(address=_SENDER, name="Correspondent"),
        size_bytes=1_204_000,
        attachments=(
            EmailAttachmentMeta(
                index=0,
                name="window.pdf",
                content_type="application/pdf",
                encoded_size_bytes=1_200_000,
            ),
        ),
        in_reply_to=in_reply_to,
    )


def _runtime(*, known_correspondent: bool = False, agent_sent: str = "") -> _Runtime:
    endpoint_id = email_endpoint_id(_SENDER)
    endpoints: tuple[EndpointProjection, ...] = ()
    memberships: tuple[ChannelMembership, ...] = ()
    if known_correspondent:
        endpoints = (
            EndpointProjection(
                endpoint=CommunicationEndpoint(
                    endpoint_id=endpoint_id,
                    descriptor=EmailEndpointDescriptor(
                        kind=EndpointKind.EMAIL, mailbox_address=_SENDER
                    ),
                ),
                registered_at=OccurredAt(1.0),
            ),
        )
        memberships = (ChannelMembership(channel_id=_CHANNEL, endpoint_id=endpoint_id),)
    delivery = DeliveryState()
    if agent_sent:
        delivery = DeliveryState(
            deliveries=(
                DeliveryRecord(
                    delivery_id=DeliveryId("delivery-1"),
                    message_id=MessageId("canonical-parent-1"),
                    endpoint_id=endpoint_id,
                    provider_target=EmailDeliveryTarget(
                        account=email_delivery_account("sender@example.test"),
                        credential_selection=email_delivery_credentials(
                            email_delivery_account("sender@example.test")
                        ),
                        kind=DeliveryTargetKind.EMAIL,
                        route=EmailDeliveryRoute(
                            owner=IMProfileOwner.instance(),
                            name="main",
                            execution=_EMAIL_EXECUTION_OWNER,
                        ),
                        subject="deploy window",
                        to_endpoint_ids=(endpoint_id,),
                    ),
                    phase=DeliveryPhase.SUCCEEDED,
                    completed_attempts=1,
                    provider_receipt=ProviderReceipt(receipt_id=agent_sent),
                ),
            )
        )
    return _Runtime(
        state=instance_rows(
            settings=build_empty_instance_settings(),
            gateways=InstanceGatewayState(profiles=(_profile(),)),
        ),
        contexts={
            _CONTEXT: ContextState(
                record=ContextRecord(
                    context_id=_CONTEXT,
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    title="Inbound email",
                    instructions="Route watched email into its Context channel",
                ),
                communication=CommunicationState(
                    endpoints=endpoints, memberships=memberships
                ),
                delivery=delivery,
            )
        },
    )


async def _deliver(runtime: _Runtime, event: EmailEvent) -> None:
    envelope = normalize_email_event(
        _profile(),
        event,
        occurred_at=OccurredAt(10.0),
    )
    await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants()
    ).ingest_bound(envelope, context_id=_CONTEXT, channel_id=_CHANNEL)


def _named(runtime: _Runtime, name: object) -> list[Command]:
    return [
        command
        for _context, command in runtime.context_commands
        if command.name == name
    ]


@pytest.mark.anyio
async def test_a_first_contact_reaches_the_bound_channel() -> None:
    """Nobody has written from this address before; a mailbox exists for that."""

    runtime = _runtime()

    await _deliver(runtime, _event())

    posted = PostCommunicationMessage.model_validate(
        _named(runtime, POST_MESSAGE)[0].data
    )
    assert posted.channel_id == _CHANNEL
    assert posted.sender_endpoint_id == email_endpoint_id(_SENDER)
    assert posted.addressing is MessageAddressing.DIRECTED


@pytest.mark.anyio
async def test_a_watched_mail_message_states_what_deciding_to_read_needs() -> None:
    """The watch fetched no body, so the Message carries the locator and header facts."""

    runtime = _runtime()

    await _deliver(runtime, _event(uid="42"))

    posted = PostCommunicationMessage.model_validate(
        _named(runtime, POST_MESSAGE)[0].data
    )
    assert isinstance(posted.content, TextMessageContent)
    text = posted.content.text
    for fact in ("INBOX", "42", "deploy window", "1204000", "window.pdf", "1200000"):
        assert fact in text


@pytest.mark.anyio
async def test_a_recreated_mailbox_does_not_reuse_the_old_message_identity() -> None:
    runtime = _runtime()
    await _deliver(runtime, _event(uidvalidity="1"))
    await _deliver(runtime, _event(uidvalidity="2"))
    commands = _named(runtime, POST_MESSAGE)
    assert len({command.command_id for command in commands}) == 2


@pytest.mark.anyio
async def test_an_unknown_correspondent_is_established_before_the_message() -> None:
    """The reducer refuses a sender that is not a member, so ordering is the contract."""

    runtime = _runtime()

    await _deliver(runtime, _event())

    ordering = [command.name for _context, command in runtime.context_commands]
    assert ordering == [REGISTER_ENDPOINT, ADD_MEMBER, POST_MESSAGE]
    registered = RegisterEndpoint.model_validate(
        _named(runtime, REGISTER_ENDPOINT)[0].data
    )
    assert registered.endpoint.descriptor.mailbox_address == _SENDER
    member = AddChannelMember.model_validate(_named(runtime, ADD_MEMBER)[0].data)
    assert member.channel_id == _CHANNEL


@pytest.mark.anyio
async def test_a_known_correspondent_is_not_established_twice() -> None:
    """Re-registering an endpoint or membership is a transition error, not a no-op."""

    runtime = _runtime(known_correspondent=True)

    await _deliver(runtime, _event())

    assert [command.name for _context, command in runtime.context_commands] == [
        POST_MESSAGE
    ]


@pytest.mark.anyio
async def test_the_same_mail_delivered_twice_keeps_one_identity() -> None:
    """Stable profile, folder, generation and UID identify redelivery."""

    runtime = _runtime(known_correspondent=True)

    await _deliver(runtime, _event())
    await _deliver(runtime, _event())

    posts = _named(runtime, POST_MESSAGE)
    assert posts[0].command_id == posts[1].command_id
    first = PostCommunicationMessage.model_validate(posts[0].data)
    second = PostCommunicationMessage.model_validate(posts[1].data)
    assert first.message_id == second.message_id


@pytest.mark.anyio
async def test_a_different_message_in_the_same_folder_is_a_different_identity() -> None:
    runtime = _runtime(known_correspondent=True)

    await _deliver(runtime, _event(uid="7"))
    await _deliver(runtime, _event(uid="8"))

    posts = _named(runtime, POST_MESSAGE)
    assert posts[0].command_id != posts[1].command_id


@pytest.mark.anyio
async def test_a_reply_to_the_agents_own_mail_resolves_its_canonical_parent() -> None:
    """Outbound email records its RFC message id, which is what a reply names."""

    runtime = _runtime(known_correspondent=True, agent_sent="<sent-1@perdura.test>")

    await _deliver(runtime, _event(in_reply_to="<sent-1@perdura.test>"))

    posted = PostCommunicationMessage.model_validate(
        _named(runtime, POST_MESSAGE)[0].data
    )
    assert posted.reply_to == MessageId("canonical-parent-1")
