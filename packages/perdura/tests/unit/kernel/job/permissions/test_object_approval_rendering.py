"""Native approval rendering carries exact object authority instead of a preset."""

from perdura.abi.plugin.interaction import ApprovalInteraction
from perdura.abi.plugin.interaction_protocol import ApprovalRequest, InteractionIntent
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.app.interaction_rendering import render_interaction_request
from perdura.primitive.identities import ContextId, InstanceId


def test_native_card_keeps_the_exact_counterpart_account_and_level() -> None:
    account = MessagingAccountPermissionObject(
        instance_id=InstanceId("local"),
        owner=IMProfileOwner.context(ContextId("owner")),
        platform="email",
        profile_name="purchasing",
        account_identity="buyer@example.test",
        service_identity="mail.example.test",
    )
    requirement = PermissionRequirement(
        object=MessagingCounterpartPermissionObject(
            instance_id=account.instance_id,
            account=account,
            counterpart_kind=MessagingCounterpartKind.EMAIL,
            counterpart_id="supplier@example.test",
        ),
        level=PermissionLevel.READ_WRITE,
    )
    request = ApprovalRequest(
        intent=InteractionIntent.APPROVAL,
        goal_epoch=4,
        permissions=(
            PermissionRequest(
                requirements=(requirement,), reason="Send the reviewed purchase request"
            ),
        ),
    )
    rendered = render_interaction_request(request)
    assert isinstance(rendered, ApprovalInteraction)
    assert rendered.permissions == request.permissions
    assert "supplier@example.test" in rendered.body
    assert "buyer@example.test" in rendered.body
    assert "mail.example.test" in rendered.body
    assert "Read-write" in rendered.body
    assert rendered.permission_kind_label == "MESSAGING COUNTERPART"
