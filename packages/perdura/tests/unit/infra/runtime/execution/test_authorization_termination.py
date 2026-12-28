"""Negative operator decisions end a wait without waiting for another card."""

from pathlib import Path

import pytest
from helpers.code_call_cards import answer, call_of
from helpers.code_call_operations import open_code_call_context
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalResponse,
    ApprovalTermination,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    MessagingAccountPermissionObject,
    PermissionCancelledError,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
)
from perdura.infra.runtime.execution.approval_wait import finish_posted_approvals
from perdura.kernel.context.rows import context_record
from perdura.primitive.identities import InstanceId


class UnansweredSubscription:
    async def receive(self):
        raise AssertionError("A negative decision must not wait for a second answer")

    async def aclose(self):
        pass


@pytest.mark.anyio
@pytest.mark.parametrize("termination", tuple(ApprovalTermination))
async def test_a_negative_answer_terminates_without_waiting_for_other_cards(
    tmp_path: Path,
    termination,
):
    context = await open_code_call_context(tmp_path)
    try:
        requirement = PermissionRequirement(
            object=MessagingAccountPermissionObject(
                instance_id=InstanceId("local"),
                owner=IMProfileOwner.context(context.context_id),
                platform="email",
                profile_name="vendor",
                account_identity="vendor@example.test",
                service_identity="mailbox",
            ),
            level=PermissionLevel.READ,
        )
        executor = await call_of(context, "deployment.start")
        async with context.coordinator.hold():
            with pytest.raises(PermissionRequiredError) as asked:
                await executor.require_permissions(
                    (requirement,), reason="Read the mailbox"
                )
        [card] = asked.value.request_message_ids
        second = requirement.model_copy(
            update={
                "object": requirement.object.model_copy(
                    update={"profile_name": "other"}
                )
            }
        )
        async with context.coordinator.hold():
            with pytest.raises(PermissionRequiredError) as another:
                await executor.require_permissions(
                    (second,), reason="Read the other mailbox"
                )
        [pending] = another.value.request_message_ids
        assert pending != card
        await answer(
            context,
            card,
            ApprovalResponse(
                intent=InteractionIntent.APPROVAL,
                decision=ApprovalDecision.DENY,
                termination=termination,
            ),
        )
        expected = (
            PermissionCancelledError
            if termination is ApprovalTermination.CANCEL
            else PermissionDeniedError
        )
        with pytest.raises(expected) as refused:
            await finish_posted_approvals(
                coordinator=context.coordinator,
                contexts=context,
                context_id=context.context_id,
                validate_source=lambda rows: None,
                subscription=UnansweredSubscription(),
                message_ids=(card, pending),
                requirements=(requirement, second),
                disclosure=PUBLIC_PERMISSION_DISCLOSURE,
            )
        assert isinstance(refused.value, PermissionCancelledError) is (
            termination is ApprovalTermination.CANCEL
        )
        record = await context.rows(context_record)
        assert record.declarations.permissions.rules == ()
    finally:
        await context.held.close()
