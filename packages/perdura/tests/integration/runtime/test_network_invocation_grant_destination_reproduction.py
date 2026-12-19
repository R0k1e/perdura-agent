"""A real pending network approval covers its target only for the current goal."""

from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.conversation_runs import post_directed_message
from helpers.grounded_work_prelude import grounded_programs
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.tool_sandbox_lane_support import create_agent_context
from helpers.wire_recording_origin import WireRecordingOrigin
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import NetworkEndpointPermissionObject
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.communication.queries import interaction_response_for
from perdura.kernel.context.state import ContextState

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.work")


def _pending(state: ContextState):
    return tuple(
        message
        for message in state.communication.messages
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
        and interaction_response_for(state.communication, message.message_id) is None
    )


async def _answer(host, context_id, state, *, decision, origin):
    (card,) = _pending(state)
    objects = tuple(
        requirement.object
        for group in card.content.request.permissions
        for requirement in group.requirements
    )
    assert len(objects) == 1
    assert isinstance(objects[0], NetworkEndpointPermissionObject)
    assert objects[0].host == origin.host
    assert objects[0].port == origin.port
    assert state.steps[-1].terminal is None
    answered = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/messages/respond",
        json={
            "channel_id": str(card.channel_id),
            "reply_to_message_id": str(card.message_id),
            "response": {"intent": "approval", "decision": decision},
        },
        headers=headers(f"answer-{card.message_id}", f"answer-{card.message_id}"),
    )
    assert answered.status_code == 200, answered.text


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Execute controlled endpoint programs in the prepared Task runtime.",
)
async def test_an_approved_network_grant_holds_its_destination_while_its_goal_lives(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    root = tmp_path / "instance"
    with WireRecordingOrigin() as origin, WireRecordingOrigin() as other:
        turns = grounded_programs(
            execute_python_turn(
                "Read the requested target through its actual pending approval.",
                f"first = web.request('GET', {origin.url('/first')!r})\n"
                "await suspend()",
            ),
            execute_python_turn(
                "Reuse the allowed target within the same task.",
                "await first\n"
                f"second = web.request('GET', {origin.url('/second')!r})\n"
                "await suspend()",
            ),
            execute_python_turn(
                "A different target still requires its own answer.",
                "await second\ntry:\n"
                f"    await web.request('GET', {other.url('/different')!r})\n"
                "except OperationFailed as error:\n"
                "    assert error.error.code == 'object_permission_denied'\n"
                "else:\n    raise AssertionError('Another target inherited the approval')\n"
                "await scenario_work.complete()\nreturn True",
            ),
            execute_python_turn(
                "The completed goal cannot grant its successor network access.",
                "try:\n"
                f"    await web.request('GET', {origin.url('/new-goal')!r})\n"
                "except OperationFailed as error:\n"
                "    assert error.error.code == 'object_permission_denied'\n"
                "else:\n    raise AssertionError('A completed goal retained its approval')\n"
                "return True",
            ),
        )
        async with scripted_inference(root, monkeypatch, turns):
            async with open_lane_host(root) as host:
                configured = await host.http.patch(
                    "/ui-api/v1/settings/instance",
                    json={"execution": {"network": False, "approval": "on-request"}},
                    headers=headers("network-off", "network-off"),
                )
                assert configured.status_code == 200, configured.text
                created = await create_agent_context(host.sdk, "Read the release API")
                state = host_server_state(host.app)
                first = await wait_for_context_state(
                    state,
                    context_id=created.context_id,
                    predicate=lambda current: bool(_pending(current)),
                    what="the first actual request to wait for approval",
                )
                assert origin.requests_for("/first") == ()
                first_call = next(
                    operation
                    for operation in first.operations.operations
                    if str(operation.request.name) == "web.request_start"
                )
                await _answer(
                    host, created.context_id, first, decision="for_task", origin=origin
                )
                different = await wait_for_context_state(
                    state,
                    context_id=created.context_id,
                    predicate=lambda current: bool(_pending(current)),
                    what="a different destination to require a separate answer",
                )
                assert len(origin.requests_for("/first")) == 1
                assert len(origin.requests_for("/second")) == 1
                assert other.requests_for("/different") == ()
                assert (
                    different.operations.require(first_call.operation_id).phase
                    is OperationPhase.SETTLED
                )
                await _answer(
                    host, created.context_id, different, decision="deny", origin=other
                )
                ended = await wait_for_context_state(
                    state,
                    context_id=created.context_id,
                    predicate=lambda current: run_outcome(current).status
                    is not RunOutcomeStatus.PENDING,
                    what="the approved goal to finish",
                )
                assert ended.record.declarations.permissions.rules == ()
                assert all(run.error is None for run in ended.runs)
                await post_directed_message(
                    host, created.context_id, "Read the same target in a new goal."
                )
                successor = await wait_for_context_state(
                    state,
                    context_id=created.context_id,
                    predicate=lambda current: bool(_pending(current)),
                    what="the successor goal to request its own network approval",
                )
                assert (
                    successor.record.permission_goal_epoch
                    > first.record.permission_goal_epoch
                )
                assert origin.requests_for("/new-goal") == ()
                await _answer(
                    host, created.context_id, successor, decision="deny", origin=origin
                )
                finished = await wait_for_context_state(
                    state,
                    context_id=created.context_id,
                    predicate=lambda current: run_outcome(current).status
                    is not RunOutcomeStatus.PENDING,
                    what="the successor goal to report its refusal",
                )
                assert all(run.error is None for run in finished.runs)
                assert origin.requests_for("/new-goal") == ()
