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
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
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
from perdura.app.interaction_use_cases import interaction_request_lifecycle
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    normalize_vfs_error,
)
from perdura.kernel.communication.attention_queries import (
    pending_requests_for_reader,
)
from perdura.kernel.communication.queries import channel_dashboard_reader_endpoint
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import OperationId


def _apply_settings(boundary: NativeRunOperationBoundary, **values: object) -> None:
    state = boundary.state
    run = state.runs[-1]
    boundary.state = state.with_execution(
        run.model_copy(
            update={
                "configuration": run.configuration.model_copy(
                    update={
                        "settings": run.configuration.settings.model_copy(update=values)
                    }
                )
            }
        )
    )


@pytest.mark.parametrize("mode", ("ask", "never", "noninteractive", "allowed"))
async def test_native_admission_exposes_only_an_effective_approval_route(
    tmp_path: Path, mode: str
):
    boundary = NativeRunOperationBoundary(tmp_path)
    requirement = PermissionRequirement(
        object=NetworkEndpointPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=NetworkNamespace.TASK,
            host="api.example.test",
            port=443,
        ),
        level=PermissionLevel.READ,
    )
    if mode == "never":
        _apply_settings(boundary, network=False, approval=ApprovalPolicy.NEVER)
    elif mode in {"ask", "noninteractive"}:
        _apply_settings(
            boundary,
            network=False,
            approval=ApprovalPolicy.ON_REQUEST,
            **(
                {"interaction_mode": RunInteractionMode.NON_INTERACTIVE}
                if mode == "noninteractive"
                else {}
            ),
        )
    operation_id = OperationId("admit-selected-endpoint")
    executor = boundary.executor("prepared.endpoint", {}, operation_id=operation_id)
    before = boundary.state.communication.all_messages()
    contacted = False

    async def effect():
        nonlocal contacted
        async with boundary.coordinator.hold():
            await executor.require_permissions(
                (requirement,), reason="Contact the selected API"
            )
        contacted = True

    if mode == "allowed":
        await effect()
        assert contacted
        assert boundary.state.communication.all_messages() == before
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
        posted = boundary.state.communication.posted_message(card_id)
        assert (
            posted.content.request.goal_epoch
            == boundary.state.record.permission_goal_epoch
        )
        assert posted.content.request.permissions[0].requirements == (requirement,)
    elif mode == "never":
        added = [
            message
            for message in boundary.state.communication.all_messages()
            if message not in before
        ]
        assert len(added) == 1
        posted = added[0]
        request = posted.content.request
        assert isinstance(request, ApprovalRequest)
        assert request.waits_for_decision is False
        assert request.always_allow[0].kind.value == "network"
        reader = channel_dashboard_reader_endpoint(
            boundary.state.communication, posted.channel_id
        )
        assert reader is not None
        pending = pending_requests_for_reader(
            boundary.state.communication,
            frozenset({reader}),
            unanswerable_runs=frozenset(),
        )
        assert posted.message_id not in {message.message_id for message in pending}
        lifecycle = interaction_request_lifecycle(
            communication=boundary.state.communication,
            delivery=boundary.state.delivery,
            request_message_id=posted.message_id,
            owning_run_phase=boundary.state.runs[-1].phase,
        )
        assert lifecycle.state is InteractionRequestLifecycleState.POLICY_REFUSED
        assert "pending_approvals" not in wire.details
    else:
        assert boundary.state.communication.all_messages() == before
        assert "pending_approvals" not in wire.details
