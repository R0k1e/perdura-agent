"""Native Run communication keeps exact message ownership and validates inputs."""

from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from helpers.interaction_support import AcceptingInteractionSupport
from helpers.native_run_communication import FamilyKernelContext
from helpers.native_run_communication import families as canonical_families
from helpers.native_run_operation_boundary import (
    NativeProviderContext,
    NativeRunOperationBoundary,
)
from helpers.plugin_acquisition_context import CurrentLineage
from helpers.prepared_communication import prepared_channel
from helpers.run_operation_services import IsolatedPublication
from perdura.abi.context import ContextRevision
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.channel import ChannelOperation, IMSessionBindingStatus
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailDeliveryRoute,
    EmailExecutionOwner,
    EmailOutboundIntent,
)
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    dashboard_endpoint_id,
    email_endpoint_id,
    im_session_endpoint_id,
)
from perdura.abi.plugin.gateway import IMAccountPermissionIdentity, gateway_profile_id
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.infra.runtime.execution.run_communication_operations import (
    owned_message_command_id,
    required_text,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.channel_commands import ADD_MEMBER, AddChannelMember
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    RegisterEndpoint,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    EmailEndpointDescriptor,
    ImEndpointDescriptor,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.queries import ChannelHistoryResolution
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    MessageId,
    RunId,
)

_EMAIL_EXECUTION_OWNER = EmailExecutionOwner(
    context_id=ContextId("context"), run_id=RunId("run")
)


def _account(context):
    return MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.context(context.context_id),
        platform="telegram",
        profile_name="account",
        account_identity="synthetic-bot",
        service_identity="https://telegram.example.test",
    )


def families(root):
    context, communication, interactions = canonical_families(root)
    account = _account(context)
    peer = MessagingCounterpartPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        account=account,
        counterpart_kind=MessagingCounterpartKind.CHAT,
        counterpart_id="123",
    )
    source = CurrentLineage(context.state.record)
    source.grant(
        *(
            PermissionRequirement(object=target, level=PermissionLevel.READ_WRITE)
            for target in (account, peer)
        )
    )
    context.state = context.state.model_copy(update={"record": source.record})
    return context, communication, interactions


@dataclass
class _FamilyStep(NativeProviderContext):
    profile_name: str = "account"

    @property
    def im_operations(self):
        return self.run_owned_operations.services.im_admission

    async def resolve_runtime_config(self, plugin_name):
        if plugin_name != "telegram":
            return await super().resolve_runtime_config(plugin_name)
        return _telegram_configuration(self.context_id, self.profile_name)


def _telegram_configuration(context_id, profile_name):
    return ProjectedRuntimeConfigService(
        payload={
            "profiles": [
                {
                    "name": profile_name,
                    "enabled": True,
                    "account_identity": {
                        "principal": "synthetic-bot",
                        "service": "https://telegram.example.test",
                    },
                }
            ]
        },
        secret_value_reader=lambda: {},
        value_sources=(
            PluginConfigValueSource(
                field_name="profiles",
                entry_key=profile_name,
                owner_kind=OwnerScopeKind.CONTEXT,
                context_origin=ContextRevision(context_id=context_id, revision=0),
            ),
        ),
    )


class _FamilyInteractionStep(FamilyKernelContext):
    async def resolve_runtime_config(self, plugin_name):
        if plugin_name != "telegram":
            raise LookupError(
                "This interaction fixture did not configure that provider"
            )
        return _telegram_configuration(self.context_id, "account")


async def prepared_interaction(interactions, operation, arguments):
    context = _FamilyInteractionStep(interactions)
    prepared = await interactions.prepare(operation, arguments, context)
    try:
        await context.require_permissions(
            prepared.requirements,
            ownership=prepared.ownership,
            refusal_aliases=prepared.refusal_aliases,
        )
        return await prepared.invoke(context)
    finally:
        prepared.close()


class _ProjectionPublication(IsolatedPublication):
    """Exercise the real projection refusal without claiming a readable native view."""

    def __init__(self, projection):
        self.projection = projection

    async def read_held(self, caller, path):
        self.projection.resolve(Path(path), required_access=FileAccess.READ_ONLY)
        raise AssertionError("This metadata-only fixture cannot read publication bytes")


async def _channel(communication, operation, arguments):
    context = communication.context
    boundary = NativeRunOperationBoundary(communication.filesystem_projection.workdir)
    boundary.family = context
    boundary.template = replace(
        boundary.template,
        context_id=context.context_id,
        run_id=context.run_id,
        step_id=context.step_id,
        services=replace(
            boundary.template.services,
            filesystem_projection=communication.filesystem_projection,
            im_admission=communication.im_admission,
            channel_history=communication.channel_history,
            submission_files=_ProjectionPublication(
                communication.filesystem_projection
            ),
            live_permissions=ContextLivePermissions(context.context_id, context),
        ),
    )
    executor = boundary.executor(
        str(operation), arguments, operation_id=context.operation_id
    )
    return await prepared_channel(
        executor,
        operation,
        arguments,
        context=_FamilyStep(
            executor, profile_name=str(arguments.get("name", "account"))
        ),
    )


def test_owned_message_identity_includes_context_run_and_channel() -> None:
    baseline = owned_message_command_id(ContextId("a"), RunId("r"), ChannelId("c"), "i")
    identities = {
        baseline,
        owned_message_command_id(ContextId("b"), RunId("r"), ChannelId("c"), "i"),
        owned_message_command_id(ContextId("a"), RunId("s"), ChannelId("c"), "i"),
        owned_message_command_id(ContextId("a"), RunId("r"), ChannelId("d"), "i"),
    }
    assert len(identities) == 4


@pytest.mark.parametrize("value", [None, "", "  ", 42])
def test_required_channel_identity_refuses_missing_value(value) -> None:
    with pytest.raises(ValueError):
        required_text({"channel_id": value}, "channel_id")


async def test_send_history_reply_thread_and_exact_origin(tmp_path) -> None:
    context, communication, _ = families(tmp_path)
    channel_id = operator_channel_id(context.context_id)
    first = await _channel(
        communication,
        ChannelOperation.SEND,
        {"channel_id": channel_id, "text": "First"},
    )
    assert first["delivery_state"] == "queued"
    context.operation_id = type(context.operation_id)("second-send")
    second = await _channel(
        communication,
        ChannelOperation.SEND,
        {
            "channel_id": channel_id,
            "text": "Reply",
            "reply_to_message_id": first["message_id"],
        },
    )
    posted = context.state.communication.posted_message(second["message_id"])
    assert posted.origin == communication.origin
    assert (
        posted.sender_endpoint_id
        == context.state.run(context.run_id).responsible_endpoint_id
    )
    history = await _channel(
        communication, ChannelOperation.MESSAGES, {"channel_id": channel_id, "limit": 1}
    )
    assert len(history["messages"]) == 1
    assert history["has_more"] is True
    thread = await _channel(
        communication,
        ChannelOperation.THREAD,
        {"channel_id": channel_id, "reply_to_message_id": second["message_id"]},
    )
    assert thread["root"]["message_id"] == first["message_id"]
    assert [reply["message_id"] for reply in thread["replies"]] == [
        second["message_id"]
    ]


async def test_owned_send_retries_preserve_first_message(tmp_path) -> None:
    context, communication, _ = families(tmp_path)
    communication = replace(
        communication, im_admission=SessionAdmission(context.context_id)
    )
    attached = await _channel(
        communication,
        ChannelOperation.ATTACH_IM_SESSION,
        {"platform": "telegram", "name": "account", "chat_id": "123"},
    )
    channel_id = attached["channel_id"]
    command_count = len(context.commands)
    first = await communication.post_owned_message(
        channel_id=channel_id,
        identity="welcome",
        text="Original",
        account=_account(context),
    )
    replay = await communication.post_owned_message(
        channel_id=channel_id,
        identity="welcome",
        text="Changed",
        account=_account(context),
    )
    assert replay == first
    assert (
        context.state.communication.posted_message(first.message_id).content.text
        == "Original"
    )
    assert len(context.commands) == command_count + 1


async def test_im_attachment_requires_actual_admission(tmp_path) -> None:
    context, communication, _ = families(tmp_path)
    with pytest.raises(PermissionError):
        await _channel(
            communication,
            ChannelOperation.ATTACH_IM_SESSION,
            {"platform": "telegram", "name": "bot", "chat_id": "123"},
        )
    assert context.commands == []


async def test_email_intent_retains_recipient_roles_and_exact_origin(tmp_path):
    context, communication, _ = families(tmp_path)
    receipt = await communication.submit_outbound_email(
        EmailOutboundIntent(
            account=email_delivery_account("sender@example.test"),
            credential_selection=email_delivery_credentials(
                email_delivery_account("sender@example.test")
            ),
            route=EmailDeliveryRoute(
                owner=IMProfileOwner.instance(),
                name="main",
                execution=EmailExecutionOwner(
                    context_id=context.context_id, run_id=context.run_id
                ),
            ),
            sender=EmailAddress(address="sender@example.test"),
            to=(EmailAddress(address="to@example.test"),),
            cc=(EmailAddress(address="cc@example.test"),),
            bcc=(EmailAddress(address="bcc@example.test"),),
            subject="Report",
            text="Ready",
        )
    )
    posted = context.state.communication.posted_message(receipt.message_id)
    assert posted.origin == communication.origin
    delivery = next(
        record
        for record in context.state.delivery.deliveries
        if record.delivery_id == receipt.delivery_id
    )
    target = delivery.provider_target
    assert target.to_endpoint_ids == (email_endpoint_id("to@example.test"),)
    assert target.cc_endpoint_ids == (email_endpoint_id("cc@example.test"),)
    assert target.bcc_endpoint_ids == (email_endpoint_id("bcc@example.test"),)


async def test_a_reply_to_a_mail_is_refused_and_names_the_way_to_answer(tmp_path):
    context, communication, _ = families(tmp_path)
    channel_id = operator_channel_id(context.context_id)
    sender = email_endpoint_id("lin@example.test")
    mail = MessageId("arrived-mail")
    for name, data in (
        (
            REGISTER_ENDPOINT,
            RegisterEndpoint(
                endpoint=CommunicationEndpoint(
                    endpoint_id=sender,
                    descriptor=EmailEndpointDescriptor(
                        kind=EndpointKind.EMAIL, mailbox_address="lin@example.test"
                    ),
                ),
                message_id=MessageId("sender-known"),
                occurred_at=context.clock(),
            ),
        ),
        (
            ADD_MEMBER,
            AddChannelMember(
                channel_id=channel_id,
                endpoint_id=sender,
                message_id=MessageId("sender-joined"),
                occurred_at=context.clock(),
            ),
        ),
        (
            POST_MESSAGE,
            PostCommunicationMessage(
                channel_id=channel_id,
                sender_endpoint_id=sender,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text="Which day?"
                ),
                message_id=mail,
                occurred_at=context.clock(),
                reply_to=None,
                origin=None,
                attachments=(),
            ),
        ),
    ):
        await context.submit(
            Command(command_id=CommandId(f"arrival:{name}"), name=name, data=data)
        )
    arrived = len(context.commands)

    with pytest.raises(ValueError, match=r"lin@example\.test.*reply\(body=") as refused:
        await _channel(
            communication,
            ChannelOperation.SEND,
            {"channel_id": channel_id, "text": "Tuesday", "reply_to_message_id": mail},
        )
    assert "nothing was sent" in str(refused.value)
    assert len(context.commands) == arrived


async def test_channel_history_refuses_nonmember_and_withdrawal_keeps_watermark(
    tmp_path,
):
    context, communication, _ = families(tmp_path)
    channel_id = operator_channel_id(context.context_id)
    posted = await _channel(
        communication,
        ChannelOperation.SEND,
        {"channel_id": channel_id, "text": "Original"},
    )
    withdrawn = replace(
        communication, channel_history=ChannelHistoryResolution.WITHDRAWN
    )
    history = await _channel(
        withdrawn, ChannelOperation.MESSAGES, {"channel_id": channel_id}
    )
    assert history["messages"] == []
    assert history["has_more"] is False
    memberships = tuple(
        member
        for member in context.state.communication.memberships
        if member.endpoint_id != communication.sender_endpoint_id
    )
    context.state = context.state.model_copy(
        update={
            "communication": context.state.communication.model_copy(
                update={"memberships": memberships}
            )
        }
    )
    with pytest.raises(PermissionError):
        await _channel(
            communication, ChannelOperation.MESSAGES, {"channel_id": channel_id}
        )
    with pytest.raises(PermissionError):
        await _channel(
            communication,
            ChannelOperation.SEND,
            {"channel_id": channel_id, "text": "Refused"},
        )
    assert (
        context.state.communication.posted_message(posted["message_id"]).content.text
        == "Original"
    )


class SessionAdmission:
    def __init__(self, owner):
        self.owner = owner

    def bound_account_permission_identity(self, *, profile_id, owner):
        expected_owner = IMProfileOwner.context(self.owner)
        if owner != expected_owner or profile_id != gateway_profile_id(
            expected_owner, "telegram", "account"
        ):
            raise PermissionError("This SDK peer did not bind that account")
        return IMAccountPermissionIdentity(
            principal="synthetic-bot", service="https://telegram.example.test"
        )

    def session_descriptor(self, *, platform, name, chat_id):
        profile_owner = IMProfileOwner.context(self.owner)
        return ImEndpointDescriptor(
            kind=EndpointKind.IM,
            platform=platform,
            connection=name,
            session=chat_id,
            name="Actual provider session",
            owner_context_id=self.owner,
            profile_id=gateway_profile_id(profile_owner, platform, name),
            profile_owner=profile_owner,
        )


async def test_native_im_attachment_retains_profile_and_detach_revokes_membership(
    tmp_path,
):
    context, communication, _ = families(tmp_path)
    communication = replace(
        communication, im_admission=SessionAdmission(context.context_id)
    )
    arguments = {"platform": "telegram", "name": "account", "chat_id": "123"}
    attached = await _channel(
        communication, ChannelOperation.ATTACH_IM_SESSION, arguments
    )
    binding = communication.im_session_binding(
        platform="telegram", name="account", chat_id="123"
    )
    assert binding.status is IMSessionBindingStatus.ATTACHED
    assert binding.channel_id == attached["channel_id"]
    endpoint = context.state.communication.endpoint(
        im_session_endpoint_id("telegram", "account", "123")
    ).endpoint
    assert endpoint.descriptor.profile_owner == IMProfileOwner.context(
        context.context_id
    )
    context.operation_id = type(context.operation_id)("detach")
    await _channel(communication, ChannelOperation.DETACH_IM_SESSION, arguments)
    assert (
        communication.im_session_binding(
            platform="telegram", name="account", chat_id="123"
        ).status
        is IMSessionBindingStatus.DISCOVERED
    )


async def test_native_im_attachment_refuses_admission_for_another_context(tmp_path):
    context, communication, _ = families(tmp_path)
    communication = replace(
        communication, im_admission=SessionAdmission(ContextId("another-context"))
    )
    with pytest.raises(PermissionError):
        await _channel(
            communication,
            ChannelOperation.ATTACH_IM_SESSION,
            {"platform": "telegram", "name": "account", "chat_id": "123"},
        )
    assert context.commands == []


async def test_send_refuses_a_file_outside_its_actual_source(tmp_path):
    context, communication, _ = families(tmp_path)
    with pytest.raises(ValueError):
        await _channel(
            communication,
            ChannelOperation.SEND,
            {
                "channel_id": operator_channel_id(context.context_id),
                "text": "File",
                "files": ["/notes.md"],
            },
        )
    assert context.commands == []


async def test_interaction_on_provider_channel_adds_its_existing_operator_reader(
    tmp_path,
):
    context, communication, interactions = families(tmp_path)
    communication = replace(
        communication, im_admission=SessionAdmission(context.context_id)
    )
    attached = await _channel(
        communication,
        ChannelOperation.ATTACH_IM_SESSION,
        {"platform": "telegram", "name": "account", "chat_id": "123"},
    )
    channel_id = attached["channel_id"]
    interactions = replace(
        interactions,
        communication=communication,
        interaction_support=AcceptingInteractionSupport(),
    )
    context.operation_id = type(context.operation_id)("provider-confirmation")
    descriptor = await prepared_interaction(
        interactions,
        InteractionOperation.REQUEST_CONFIRMATION,
        {"channel_id": channel_id, "title": "Confirm report"},
    )
    posted = context.state.communication.posted_message(
        descriptor["request_message_id"]
    )
    assert posted.channel_id == channel_id
    assert context.state.communication.is_member(
        channel_id, dashboard_endpoint_id(context.context_id)
    )
    assert (
        sum(
            1
            for membership in context.state.communication.memberships
            if membership.channel_id == channel_id
            and membership.endpoint_id == dashboard_endpoint_id(context.context_id)
        )
        == 1
    )


async def test_interaction_requires_user_before_adding_operator_membership(tmp_path):
    context, communication, interactions = families(tmp_path)
    communication = replace(
        communication, im_admission=SessionAdmission(context.context_id)
    )
    attached = await _channel(
        communication,
        ChannelOperation.ATTACH_IM_SESSION,
        {"platform": "telegram", "name": "account", "chat_id": "123"},
    )
    channel_id = attached["channel_id"]
    context.state = context.state.model_copy(
        update={
            "communication": context.state.communication.model_copy(
                update={
                    "memberships": tuple(
                        member
                        for member in context.state.communication.memberships
                        if member.channel_id != channel_id
                        or member.endpoint_id == communication.sender_endpoint_id
                    )
                }
            )
        }
    )
    before = context.state.communication
    with pytest.raises(PermissionError):
        await prepared_interaction(
            interactions,
            InteractionOperation.REQUEST_CONFIRMATION,
            {"channel_id": channel_id, "title": "Confirm report"},
        )
    assert context.state.communication == before
