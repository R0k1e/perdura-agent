"""A Channel effect names every actual counterpart and freezes its membership."""

from types import SimpleNamespace

import pytest
from helpers.communication_state import (
    channel_with_members,
    context_endpoint,
    dashboard_endpoint,
)
from perdura.abi.plugin.endpoint import EndpointKind, im_session_endpoint_id
from perdura.abi.plugin.gateway import IMAccountPermissionIdentity, gateway_profile_id
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    MessagingCounterpartPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.prepared_communication_targets import (
    StepChannelTargetAuthority,
    channel_target_requirements,
)
from perdura.kernel.communication.message_commands import (
    PostCommunicationMessage,
    decide_post_message,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.policy import (
    plan_provider_deliveries,
    validate_registered_context_resources,
)
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.resource.models import ResourceScope, ResourceState
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    InstanceId,
    MessageId,
    OccurredAt,
)


def _endpoint(session):
    owner = IMProfileOwner.context(ContextId("parent"))
    return CommunicationEndpoint(
        endpoint_id=im_session_endpoint_id("example", "main", session),
        descriptor=ImEndpointDescriptor(
            kind=EndpointKind.IM,
            platform="example",
            connection="main",
            session=session,
            name=session,
            owner_context_id=ContextId("caller"),
            profile_id=gateway_profile_id(owner, "example", "main"),
            profile_owner=owner,
        ),
    )


class BoundAccounts:
    def bound_account_permission_identity(self, *, profile_id, owner):
        assert owner == IMProfileOwner.context(ContextId("parent"))
        return IMAccountPermissionIdentity(
            principal="actual-bound-account", service="https://actual.example.test"
        )


@pytest.mark.anyio
async def test_a_referenced_channel_uses_its_actual_bound_account_and_every_recipient() -> (
    None
):
    context = SimpleNamespace(
        instance_id=InstanceId("local"),
        context_id=ContextId("caller"),
        im_operations=BoundAccounts(),
    )
    requirements, ownership, targets, members = await channel_target_requirements(
        StepChannelTargetAuthority(context),
        channel_owner=ContextId("parent"),
        channel_id=ChannelId("referenced-channel"),
        sender_endpoint_id=EndpointId("context:caller"),
        endpoints=(_endpoint("first"), _endpoint("second")),
        level=PermissionLevel.READ_WRITE,
    )
    counterparts = tuple(
        item
        for item in requirements
        if isinstance(item.object, MessagingCounterpartPermissionObject)
    )
    assert {item.object.counterpart_id for item in counterparts} == {"first", "second"}
    assert all(
        item.object.account.account_identity == "actual-bound-account"
        for item in counterparts
    )
    assert len(targets) == 2
    assert len(members) == 2
    first, second = counterparts
    rule = ObjectPermissionRule(
        id="first-only",
        object=first.object,
        level=PermissionLevel.READ_WRITE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=ContextId("caller"),
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    lineage = ContextLineage(
        nodes=(
            ContextRecord(
                context_id=ContextId("caller"),
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                instructions="",
                declarations=ContextDeclarations(
                    permissions=PermissionConfiguration(rules=(rule,))
                ),
            ),
        )
    )
    decision = resolve_context_permissions(
        lineage, requirements, goal_epoch=0, ownership=ownership
    )
    channel = next(
        item
        for item in requirements
        if not isinstance(item.object, MessagingCounterpartPermissionObject)
    )
    assert decision.allowed == (channel, first)
    assert decision.missing == (second,)
    assert decision.denied == decision.asks == ()
    assert not decision.permits_effect


def test_membership_changes_refuse_the_frozen_post_before_any_delivery() -> None:
    state = channel_with_members(
        ChannelId("channel"),
        "Prepared conversation",
        (context_endpoint("sender"), dashboard_endpoint("sender")),
    )
    command = PostCommunicationMessage(
        channel_id=ChannelId("channel"),
        sender_endpoint_id=EndpointId("context:sender"),
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="Hello"),
        attachments=(),
        message_id=MessageId("message"),
        occurred_at=OccurredAt(1),
        reply_to=None,
        origin=None,
        expected_members=(EndpointId("context:previous-member"),),
    )
    with pytest.raises(ValueError):
        decide_post_message(
            command,
            state,
            resources=ResourceState(scope=ResourceScope.CONTEXT),
            resource_validator=validate_registered_context_resources,
            delivery_planner=plan_provider_deliveries,
        )
    assert state.all_messages() == ()
