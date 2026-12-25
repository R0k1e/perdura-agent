"""A network leaving asks, or is denied, from the sandbox policy.

Network defaults on, so the endpoint runs and posts no card. Turning the
network off makes it a leaving: on-request posts one waiting card, never
denies it and posts one non-waiting remediation, and a non-interactive run
cannot ask, so the leaving is unavailable and posts no card. A stored object
rule is not that decision. The check holds admission, so the ask raises
instead of waiting for an answer.
"""

from pathlib import Path

import pytest
from helpers.code_call_operations import (
    open_code_call_context,
    open_unattended_code_call_context,
)
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.channel import InteractionRequestLifecycleState
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionUnavailableError,
)
from perdura.app.card_lifecycle import card_lifecycle
from perdura.infra.runtime.effects.outcomes import (
    normalize_vfs_error,
)
from perdura.kernel.communication.pending_requests import unanswered_requests
from perdura.kernel.context.rows import MESSAGE, context_record
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID


async def _messages(context):
    return await context.rows(lambda rows: rows.all(MESSAGE))


@pytest.mark.parametrize("mode", ("ask", "never", "noninteractive", "allowed"))
async def test_native_admission_exposes_only_an_effective_approval_route(
    tmp_path: Path, mode: str
):
    opening = (
        open_unattended_code_call_context
        if mode == "noninteractive"
        else open_code_call_context
    )
    context = await opening(tmp_path)
    requirement = PermissionRequirement(
        object=NetworkEndpointPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=NetworkNamespace.TASK,
            host="api.example.test",
            port=443,
        ),
        level=PermissionLevel.READ,
    )
    context.network = mode == "allowed"
    if mode == "never":
        context.approval = ApprovalPolicy.NEVER
    call = await context.records_call(
        "prepared.endpoint", phase=OperationPhase.EXECUTING
    )
    operation_id, executor = call.operation_id, context.executor(call)
    before = await _messages(context)
    contacted = False

    async def effect():
        nonlocal contacted
        async with context.coordinator.hold():
            await executor.require_permissions(
                (requirement,), reason="Contact the selected API"
            )
        contacted = True

    if mode == "allowed":
        await effect()
        assert contacted
        assert await _messages(context) == before
        await context.held.close()
        return
    expected = {
        "ask": PermissionRequiredError,
        "never": PermissionDeniedError,
        "noninteractive": PermissionUnavailableError,
    }[mode]
    with pytest.raises(expected) as captured:
        await effect()
    assert not contacted
    wire = normalize_vfs_error(
        captured.value, "prepared.endpoint", operation_id=operation_id
    )
    assert isinstance(wire.details, dict)
    assert wire.details["requirements"] == [requirement.model_dump(mode="json")]
    if mode == "ask":
        error = captured.value
        assert isinstance(error, PermissionRequiredError)
        (card_id,) = error.request_message_ids
        posted = await context.rows(lambda rows: rows.get(MESSAGE, str(card_id)))
        assert (
            posted.content.request.goal_epoch
            == (await context.rows(context_record)).permission_goal_epoch
        )
        assert posted.content.request.permissions[0].requirements == (requirement,)
    elif mode == "never":
        added = [
            message for message in await _messages(context) if message not in before
        ]
        assert len(added) == 1
        posted = added[0]
        request = posted.content.request
        assert isinstance(request, ApprovalRequest)
        assert request.waits_for_decision is False
        assert request.always_allow[0].kind.value == "network"
        pending = await context.rows(unanswered_requests)
        assert posted.message_id not in {message.message_id for message in pending}
        lifecycle = await context.rows(
            lambda rows: card_lifecycle(rows, posted.content, posted.message_id)
        )
        assert lifecycle.state is InteractionRequestLifecycleState.POLICY_REFUSED
        assert "pending_approvals" not in wire.details
    else:
        assert await _messages(context) == before
        assert "pending_approvals" not in wire.details
    await context.held.close()
