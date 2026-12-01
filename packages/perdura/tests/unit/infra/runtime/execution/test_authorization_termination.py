"""Negative operator decisions end a wait without waiting for another card."""

import pytest
from helpers.native_approval_contracts import resolve_native_approval
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalTermination,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    MessagingAccountPermissionObject,
    PermissionCancelledError,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.infra.runtime.execution.approval_wait import finish_posted_approvals
from perdura.primitive.identities import ContextId, InstanceId, MessageId


class UnansweredSubscription:
    async def receive(self):
        raise AssertionError("A negative decision must not wait for a second answer")

    async def aclose(self):
        pass


@pytest.mark.anyio
@pytest.mark.parametrize("termination", tuple(ApprovalTermination))
async def test_a_negative_answer_terminates_without_waiting_for_other_cards(
    termination,
):
    requirement = PermissionRequirement(
        object=MessagingAccountPermissionObject(
            instance_id=InstanceId("local"),
            owner=IMProfileOwner.context(ContextId("owner")),
            platform="email",
            profile_name="vendor",
            account_identity="vendor@example.test",
            service_identity="mailbox",
        ),
        level=PermissionLevel.READ,
    )
    answered = resolve_native_approval(
        ApprovalDecision.DENY,
        (PermissionRequest(requirements=(requirement,), reason="Read the mailbox"),),
        termination=termination,
    )

    async def snapshot():
        return answered.after

    expected = (
        PermissionCancelledError
        if termination is ApprovalTermination.CANCEL
        else PermissionDeniedError
    )
    with pytest.raises(expected) as refused:
        await finish_posted_approvals(
            coordinator=ContextAdmissionCoordinator(),
            snapshot=snapshot,
            validate_source=lambda state: None,
            subscription=UnansweredSubscription(),
            message_ids=(
                MessageId("approval-request"),
                MessageId("other-pending-card"),
            ),
            requirements=(requirement,),
            disclosure=PUBLIC_PERMISSION_DISCLOSURE,
        )
    assert isinstance(refused.value, PermissionCancelledError) is (
        termination is ApprovalTermination.CANCEL
    )
    assert answered.after.record.declarations.permissions.rules == ()
