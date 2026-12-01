from __future__ import annotations

from dataclasses import dataclass

import pytest
from helpers.communication_state import context_endpoint, dashboard_endpoint
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.email import EmailDeliveryRoute, EmailExecutionOwner
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    ImportedSpeakerRole,
    context_endpoint_id,
    dashboard_endpoint_id,
    email_endpoint_id,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.communication.channel_commands import (
    AddChannelMember,
    CloseChannel,
    CreateChannel,
    RenameChannel,
    decide_add_member,
    decide_close_channel,
    decide_create_channel,
    decide_rename_channel,
)
from perdura.kernel.communication.endpoint_commands import (
    RegisterEndpoint,
    RemoveEndpoint,
    decide_register_endpoint,
    decide_remove_endpoint,
)
from perdura.kernel.communication.history_import_commands import (
    ImportChannelHistory,
    ImportedHistoryMessage,
    decide_import_channel_history,
)
from perdura.kernel.communication.message_commands import (
    DeliveryRequestDraft,
    DirectDeliveryTarget,
    PostCommunicationMessage,
    decide_post_message,
)
from perdura.kernel.communication.messages import (
    CHANNEL_CLOSED,
    CHANNEL_RENAMED,
    DELIVERY_REQUESTED,
    ENDPOINT_REMOVED,
    MEMBER_REMOVED,
    DeliveryTargetKind,
    EmailDeliveryTarget,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    EmailEndpointDescriptor,
    InteractionResponseContent,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.policy import (
    plan_provider_deliveries,
    validate_registered_context_resources,
)
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.resource.errors import ResourceNotRegistered
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
    ResourceState,
    ResourceStoreLocator,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    DeliveryId,
    EndpointId,
    MessageId,
    OccurredAt,
    ResourceId,
    RunId,
)

_EMAIL_EXECUTION_OWNER = EmailExecutionOwner(
    context_id=ContextId("context"), run_id=RunId("run")
)


@dataclass(frozen=True)
class _OneDelivery:
    draft: DeliveryRequestDraft

    def __call__(
        self, command: PostCommunicationMessage, state: CommunicationState
    ) -> tuple[DeliveryRequestDraft, ...]:
        return (self.draft,)


def _seed() -> tuple[
    CommunicationState,
    EndpointId,
    EndpointId,
    ChannelId,
]:
    sender = context_endpoint_id("context-1")
    recipient = dashboard_endpoint_id("context-1")
    channel_id = ChannelId("channel-1")
    state = CommunicationState()
    commands = (
        RegisterEndpoint(
            endpoint=context_endpoint("context-1").endpoint,
            message_id=MessageId("e1"),
            occurred_at=OccurredAt(1.0),
        ),
        RegisterEndpoint(
            endpoint=dashboard_endpoint("context-1").endpoint,
            message_id=MessageId("e2"),
            occurred_at=OccurredAt(2.0),
        ),
    )
    for command in commands:
        state = reduce_communication(state, decide_register_endpoint(command, state)[0])
    state = reduce_communication(
        state,
        decide_create_channel(
            CreateChannel(
                channel=ChannelDefinition(
                    channel_id=channel_id,
                    name=ChannelName("default"),
                ),
                message_id=MessageId("c1"),
                occurred_at=OccurredAt(3.0),
            ),
            state,
        )[0],
    )
    for endpoint_id, message_id in ((sender, "m1"), (recipient, "m2")):
        state = reduce_communication(
            state,
            decide_add_member(
                AddChannelMember(
                    channel_id=channel_id,
                    endpoint_id=endpoint_id,
                    message_id=MessageId(message_id),
                    occurred_at=OccurredAt(4.0),
                ),
                state,
            )[0],
        )
    return state, sender, recipient, channel_id


def _resource_state(*resource_ids: str) -> ResourceState:
    records: list[ResourceRecord] = []
    for index, resource_id in enumerate(resource_ids):
        digest = ResourceDigest(f"{index + 1:064x}")
        records.append(
            ResourceRecord(
                resource_id=ResourceId(resource_id),
                digest=digest,
                size=ByteCount(3),
                media_type=MediaType("image/svg+xml"),
                locator=ResourceStoreLocator(f"sha256/{str(digest)[:2]}/{digest}"),
            )
        )
    return ResourceState(scope=ResourceScope.CONTEXT, records=tuple(records))


def test_post_returns_one_posted_and_zero_or_more_delivery_requests() -> None:
    state, sender, recipient, channel_id = _seed()
    resources = _resource_state("r1")
    command = PostCommunicationMessage(
        origin=None,
        channel_id=channel_id,
        sender_endpoint_id=sender,
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="hello"),
        attachments=(ResourceAttachment(resource_id=ResourceId("r1"), name="r1.txt"),),
        message_id=MessageId("posted"),
        occurred_at=OccurredAt(5.0),
        reply_to=None,
    )
    planner = _OneDelivery(
        DeliveryRequestDraft(
            fact_message_id=MessageId("delivery-fact"),
            delivery_id=DeliveryId("delivery-1"),
            endpoint_id=recipient,
            provider_target=ImDeliveryTarget(
                kind=DeliveryTargetKind.IM,
                provider="dashboard",
                chat_id="context-1",
                profile_id=None,
                profile_owner=None,
                binding=HostControlDeliveryBinding(),
            ),
        )
    )

    batch = decide_post_message(
        command,
        state,
        resources=resources,
        resource_validator=validate_registered_context_resources,
        delivery_planner=planner,
    )

    assert tuple(message.meta.name for message in batch) == (
        MESSAGE_POSTED,
        DELIVERY_REQUESTED,
    )


def test_import_channel_history_emits_one_atomic_existing_fact_batch() -> None:
    state, _sender, _recipient, channel_id = _seed()
    command = ImportChannelHistory(
        channel_id=channel_id,
        source="external",
        conversation="conversation-1",
        messages=(
            ImportedHistoryMessage(
                role=ImportedSpeakerRole.USER,
                content="remember 7419",
            ),
            ImportedHistoryMessage(
                role=ImportedSpeakerRole.ASSISTANT,
                content="noted",
            ),
        ),
        fact_message_ids=tuple(
            MessageId(value)
            for value in (
                "import-user",
                "import-assistant",
                "member-user",
                "member-assistant",
                "history-1",
                "history-2",
            )
        ),
        occurred_at=OccurredAt(5.0),
    )

    batch = decide_import_channel_history(command, state)

    assert tuple(message.meta.name for message in batch) == (
        "communication.endpoint_registered",
        "communication.endpoint_registered",
        "communication.member_added",
        "communication.member_added",
        MESSAGE_POSTED,
        MESSAGE_POSTED,
    )
    posted = batch[-2:]
    assert tuple(message.data.content.text for message in posted) == (
        "remember 7419",
        "noted",
    )
    assert all(message.data.addressing.value == "ambient" for message in posted)
    assert all(message.meta.reply_to is None for message in posted)


def test_import_channel_history_validates_the_complete_identity_batch_first() -> None:
    state, _sender, _recipient, channel_id = _seed()

    with pytest.raises(ValueError, match="fact_message_ids"):
        ImportChannelHistory(
            channel_id=channel_id,
            source="external",
            conversation="conversation-1",
            messages=(
                ImportedHistoryMessage(
                    role=ImportedSpeakerRole.USER,
                    content="first",
                ),
                ImportedHistoryMessage(
                    role=ImportedSpeakerRole.ASSISTANT,
                    content="last",
                ),
            ),
            fact_message_ids=(MessageId("only-one"),),
            occurred_at=OccurredAt(5.0),
        )


def test_post_rejects_complete_batch_when_any_resource_is_unregistered() -> None:
    state, sender, _, channel_id = _seed()
    command = PostCommunicationMessage(
        channel_id=channel_id,
        sender_endpoint_id=sender,
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="QR"),
        attachments=(
            ResourceAttachment(resource_id=ResourceId("registered"), name="qr.svg"),
            ResourceAttachment(resource_id=ResourceId("missing"), name="missing.svg"),
        ),
        message_id=MessageId("posted"),
        occurred_at=OccurredAt(5.0),
        origin=None,
        reply_to=None,
    )

    with pytest.raises(
        ResourceNotRegistered,
        match=(
            r"resource_id='missing'.*sender_endpoint_id='context:context-1'.*"
            r"resource_ids=\('registered', 'missing'\)"
        ),
    ):
        decide_post_message(
            command,
            state,
            resources=_resource_state("registered"),
            resource_validator=validate_registered_context_resources,
            delivery_planner=lambda command, state: (),
        )


def test_one_email_envelope_mints_one_replay_stable_delivery_request() -> None:
    state, sender, _dashboard, channel_id = _seed()
    mailbox_ids = tuple(
        email_endpoint_id(address)
        for address in (
            "ops@example.com",
            "one@example.com",
            "two@example.com",
        )
    )
    for index, endpoint_id in enumerate(mailbox_ids):
        parsed_address = str(endpoint_id).removeprefix("email:")
        registered = decide_register_endpoint(
            RegisterEndpoint(
                endpoint=CommunicationEndpoint(
                    endpoint_id=endpoint_id,
                    descriptor=EmailEndpointDescriptor(
                        kind=EndpointKind.EMAIL,
                        mailbox_address=parsed_address,
                    ),
                ),
                message_id=MessageId(f"email-endpoint-{index}"),
                occurred_at=OccurredAt(5.0),
            ),
            state,
        )[0]
        state = reduce_communication(state, registered)
        member = decide_add_member(
            AddChannelMember(
                channel_id=channel_id,
                endpoint_id=endpoint_id,
                message_id=MessageId(f"email-member-{index}"),
                occurred_at=OccurredAt(5.0),
            ),
            state,
        )[0]
        state = reduce_communication(state, member)
    command = PostCommunicationMessage(
        origin=None,
        channel_id=channel_id,
        sender_endpoint_id=sender,
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="Ready"),
        attachments=(),
        message_id=MessageId("email-posted"),
        occurred_at=OccurredAt(6.0),
        reply_to=None,
        delivery_targets=(
            DirectDeliveryTarget(
                endpoint_id=mailbox_ids[0],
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
                    subject="Status",
                    to_endpoint_ids=mailbox_ids[1:],
                ),
            ),
        ),
    )

    first_plan = plan_provider_deliveries(command, state)
    replay_plan = plan_provider_deliveries(command, state)
    batch = decide_post_message(
        command,
        state,
        resources=_resource_state(),
        resource_validator=validate_registered_context_resources,
        delivery_planner=plan_provider_deliveries,
    )

    assert first_plan == replay_plan
    assert len(first_plan) == 1
    assert tuple(message.meta.name for message in batch) == (
        MESSAGE_POSTED,
        DELIVERY_REQUESTED,
    )


def test_post_rejects_non_member_and_invalid_reply_parent() -> None:
    state, sender, _, channel_id = _seed()
    outsider = context_endpoint_id("context-2")
    command = PostCommunicationMessage(
        origin=None,
        channel_id=channel_id,
        sender_endpoint_id=outsider,
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="hello"),
        attachments=(),
        message_id=MessageId("posted"),
        occurred_at=OccurredAt(5.0),
        reply_to=None,
    )
    with pytest.raises(ValueError, match="membership"):
        decide_post_message(
            command,
            state,
            resources=_resource_state(),
            resource_validator=validate_registered_context_resources,
            delivery_planner=lambda command, state: (),
        )

    response = command.model_copy(
        update={
            "sender_endpoint_id": sender,
            "content": InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL,
                    decision=ApprovalDecision.APPROVE,
                ),
            ),
            "reply_to": MessageId("missing"),
        }
    )
    with pytest.raises(ValueError, match="reply parent"):
        decide_post_message(
            response,
            state,
            resources=_resource_state(),
            resource_validator=validate_registered_context_resources,
            delivery_planner=lambda command, state: (),
        )


def test_remove_endpoint_and_close_channel_emit_membership_facts_first() -> None:
    state, sender, _, channel_id = _seed()
    endpoint_batch = decide_remove_endpoint(
        RemoveEndpoint(
            endpoint_id=sender,
            message_id=MessageId("endpoint-removed"),
            membership_message_ids=(MessageId("membership-removed"),),
            occurred_at=OccurredAt(6.0),
        ),
        state,
    )
    assert tuple(message.meta.name for message in endpoint_batch) == (
        MEMBER_REMOVED,
        ENDPOINT_REMOVED,
    )

    close_batch = decide_close_channel(
        CloseChannel(
            channel_id=channel_id,
            message_id=MessageId("channel-closed"),
            membership_message_ids=(MessageId("member-1"), MessageId("member-2")),
            occurred_at=OccurredAt(7.0),
        ),
        state,
    )
    assert tuple(message.meta.name for message in close_batch) == (
        MEMBER_REMOVED,
        MEMBER_REMOVED,
        CHANNEL_CLOSED,
    )


def test_rename_channel_emits_one_complete_internal_replacement() -> None:
    state, _, _, channel_id = _seed()

    [renamed] = decide_rename_channel(
        RenameChannel(
            channel_id=channel_id,
            name=ChannelName("Operations"),
            message_id=MessageId("channel-renamed"),
            occurred_at=OccurredAt(8.0),
        ),
        state,
    )

    assert renamed.meta.name == CHANNEL_RENAMED
    reduced = reduce_communication(state, renamed)
    assert reduced.channel(channel_id).definition.name == "Operations"

    closed = reduce_communication(
        state,
        decide_close_channel(
            CloseChannel(
                channel_id=channel_id,
                message_id=MessageId("closed-before-rename"),
                membership_message_ids=(
                    MessageId("closed-member-1"),
                    MessageId("closed-member-2"),
                ),
                occurred_at=OccurredAt(9.0),
            ),
            state,
        )[-1],
    )
    with pytest.raises(ValueError, match="open"):
        decide_rename_channel(
            RenameChannel(
                channel_id=channel_id,
                name=ChannelName("Forbidden"),
                message_id=MessageId("rename-closed"),
                occurred_at=OccurredAt(10.0),
            ),
            closed,
        )
