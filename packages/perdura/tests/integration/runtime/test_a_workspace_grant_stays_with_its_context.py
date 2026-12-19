"""A workspace grant is durable state of the Context that received it.

It survives a Host restart.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.counting_origin import CountingOrigin
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.communication.queries import interaction_response_for
from perdura.kernel.context.state import ContextState

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_FOR_WORKSPACE = {"response": {"intent": "approval", "decision": "for_task"}}


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the scripted loopback origin and request path are quoted into this fixed GET producer.",
)
def _fetch(base_url: str, path: str) -> str:
    """Read once: the same request waits for any necessary approval."""

    return f"""page = await (web.request("GET", {base_url!r} + {path!r}))
assert page["status_code"] == 200, page
"""


async def _restrict_network(host: LaneHost) -> None:
    response = await host.http.patch(
        "/ui-api/v1/settings/instance",
        json={"execution": {"network": False, "approval": "on-request"}},
        headers=headers("restrict-network", "restrict-network"),
    )
    assert response.status_code == 200, response.text


def _cards(state: ContextState) -> list[str]:
    return [
        str(message.message_id)
        for message in state.communication.messages
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    ]


def _unanswered(state: ContextState) -> bool:
    return any(
        interaction_response_for(state.communication, message_id) is None
        for message_id in _cards(state)
    )


def _waiting_after(steps: int) -> Callable[[ContextState], bool]:
    def waiting(state: ContextState) -> bool:
        return (
            len(state.steps) >= steps
            and state.steps[-1].terminal is not None
            and bool(state.runs)
            and state.runs[-1].phase is RunPhase.WAITING
        )

    return waiting


def _network(origin: CountingOrigin) -> AlwaysAllowEntry:
    return AlwaysAllowEntry(
        kind=EscalationKind.NETWORK, target=f"{origin.host}:{origin.port}"
    )


async def _answer_for_workspace(
    host: LaneHost, context_id: str, state: ContextState
) -> None:
    card = next(
        message
        for message in reversed(state.communication.messages)
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
        and interaction_response_for(state.communication, message.message_id) is None
    )
    answered = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/messages/respond",
        json={
            "channel_id": str(card.channel_id),
            "reply_to_message_id": str(card.message_id),
            **_FOR_WORKSPACE,
        },
        headers=headers(f"answer-{card.message_id}", f"answer-{card.message_id}"),
    )
    assert answered.status_code == 200, answered.text


async def _open_workspace(host: LaneHost, goal: str, key: str) -> str:
    created = await host.http.post(
        "/api/v1/contexts",
        json={"goal": goal, "spec": {"model_id": "fake-model", "mcp_servers": []}},
        headers=headers(key, key),
    )
    assert created.status_code == 200, created.text
    return str(created.json()["context_id"])


@pytest.mark.anyio
async def test_a_workspace_grant_holds_after_the_host_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "restarted"
    with CountingOrigin() as origin:
        turns = (
            execute_python_turn(
                "Reading the page, and asking for its host.",
                _fetch(origin.base_url, "/before") + "await suspend()",
            ),
            execute_python_turn(
                "Reading the page again.",
                _fetch(origin.base_url, "/after") + "await suspend()",
            ),
        )
        async with scripted_inference(root, monkeypatch, turns):
            async with open_lane_host(root) as host:
                await _restrict_network(host)
                await personal_context_id(host)
                state = host_server_state(host.app)
                workspace_id = await _open_workspace(
                    host, "Watch the price page.", "restart-workspace"
                )
                asked = await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=_unanswered,
                    what="the workspace asking for the host",
                )
                await _answer_for_workspace(host, workspace_id, asked)
                parked = await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=_waiting_after(1),
                    what="the workspace waiting after its first read",
                )
                assert origin.paths == ["/before"]
                assert _network(origin) in parked.workspace_grants
            async with open_lane_host(root) as host:
                state = host_server_state(host.app)
                reopened = await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=lambda current: True,
                    what="the workspace after the restart",
                )
                assert _network(origin) in reopened.workspace_grants
                await post_directed_message(host, workspace_id, "Read it again.")
                after = await wait_for_context_state(
                    state,
                    context_id=workspace_id,
                    predicate=lambda current: _unanswered(current)
                    or _waiting_after(2)(current),
                    what="the workspace reading again after the restart",
                )
                assert len(_cards(after)) == 1
                assert origin.paths == ["/before", "/after"]
