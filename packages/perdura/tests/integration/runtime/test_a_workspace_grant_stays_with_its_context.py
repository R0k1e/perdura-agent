"""A workspace grant is durable state of the Context that received it.

It survives a Host restart. A child Agent starts with its parent's workspace
grants as they stand at its creation; a grant made later stays on the
Context that received it and reaches no parent, sibling or existing child.
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.counting_origin import CountingOrigin
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.api.http.deps import HostServerState
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.communication.queries import interaction_response_for
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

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
        json={
            "instructions": goal,
            "spec": {"model_id": "fake-model", "mcp_servers": []},
        },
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


class _ByAgentServer(QueuedInferenceServer):
    """Answers each Agent from its own script, told apart by a marker.

    A parent and its children run at once, so their turns have no order one
    queue could name. A parent's requests show its children's markers once
    it created them, and a child's never show its parent's, so a parent is
    tried before its children. The parent spells each marker in two pieces,
    so its code alone does not carry it.
    """

    def __init__(self, scripts: Mapping[str, Sequence[ScriptedTurn]]) -> None:
        super().__init__(())
        self._scripts = {marker: deque(turns) for marker, turns in scripts.items()}

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        asked = json.dumps(request.payload)
        for marker, turns in self._scripts.items():
            if marker in asked:
                return turns.popleft() if turns else None
        return None


_PARENT = "COORDINATOR-5d1"
_EARLY = "EARLY-READER-5d1"
_LATE = "LATE-READER-5d1"
_GRAND = "GRAND-READER-5d1"
_IDLE = tuple(execute_python_turn("Waiting.", "await suspend()") for _ in range(6))


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a fixed child marker split in two and a variable name are quoted into this agents.create producer.",
)
def _create(marker: str, variable: str) -> str:
    head, tail = marker.split("-", 1)
    return f"{variable} = await agents.create({head!r} + '-' + {tail!r} + ': read.')\n"


async def _child_of(state: HostServerState, parent_id: str) -> tuple[str, ...]:
    return tuple(
        str(entry.intent.context_id)
        for entry in state.services.runtime.state.contexts.entries
        if str(entry.intent.parent_context_id) == parent_id
    )


async def _children(
    state: HostServerState, parent_id: str, count: int
) -> tuple[str, ...]:
    """The parent's children once each has opened."""

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            found = await _child_of(state, parent_id)
            if len(found) >= count and all(_opened(state, child) for child in found):
                return found
            await anyio.sleep(0.01)


def _opened(state: HostServerState, context_id: str) -> bool:
    try:
        current = state.services.runtime.resident_state(ContextId(context_id))
    except ContextRuntimeUnavailableError:
        return False
    return current.record.opened_message_id is not None


@pytest.mark.anyio
async def test_a_child_starts_with_its_parents_workspace_grants_and_keeps_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "children"
    with CountingOrigin() as first, CountingOrigin() as second:
        scripts = {
            _PARENT: (
                execute_python_turn(
                    "Starting a reader, reading the page, starting another.",
                    _create(_EARLY, "early")
                    + _fetch(first.base_url, "/parent")
                    + _create(_LATE, "late")
                    + "await suspend()",
                ),
                *_IDLE,
            ),
            _EARLY: _IDLE,
            _LATE: (
                execute_python_turn(
                    "Reading both pages, then handing on.",
                    _fetch(first.base_url, "/late")
                    + _fetch(second.base_url, "/late")
                    + _create(_GRAND, "grand")
                    + "await suspend()",
                ),
                *_IDLE,
            ),
            _GRAND: (
                execute_python_turn(
                    "Reading both pages.",
                    _fetch(second.base_url, "/grand")
                    + _fetch(first.base_url, "/grand")
                    + "await suspend()",
                ),
                *_IDLE,
            ),
        }
        with _ByAgentServer(scripts) as server:
            await configure_local_provider(root, server.port, monkeypatch)
            async with open_lane_host(root) as host:
                await _restrict_network(host)
                await personal_context_id(host)
                state = host_server_state(host.app)
                parent_id = await _open_workspace(
                    host, f"{_PARENT}: coordinate the readers.", "children-parent"
                )
                asked = await wait_for_context_state(
                    state,
                    context_id=parent_id,
                    predicate=_unanswered,
                    what="the parent asking for the first host",
                )
                (early_id,) = await _children(state, parent_id, 1)
                await _answer_for_workspace(host, parent_id, asked)
                late_id = next(
                    child
                    for child in await _children(state, parent_id, 2)
                    if child != early_id
                )
                late_asked = await wait_for_context_state(
                    state,
                    context_id=late_id,
                    predicate=_unanswered,
                    what="the late reader asking for the second host only",
                )
                # The parent's grant reached the child created after it.
                assert late_asked.workspace_grants == (_network(first),)
                assert len(_cards(late_asked)) == 1
                assert first.paths == ["/parent", "/late"]
                await _answer_for_workspace(host, late_id, late_asked)
                (grand_id,) = await _children(state, late_id, 1)
                grand = await wait_for_context_state(
                    state,
                    context_id=grand_id,
                    predicate=lambda current: _unanswered(current)
                    or _waiting_after(1)(current),
                    what="the grandchild reading both pages",
                )
                # Every level starts with what its parent held.
                assert _cards(grand) == []
                assert set(grand.workspace_grants) == {
                    _network(first),
                    _network(second),
                }
                assert second.paths == ["/late", "/grand"]
                # A child's grant stays on it; a later grant of the parent
                # never reached the child that already existed.
                parent = state.services.runtime.resident_state(ContextId(parent_id))
                early = state.services.runtime.resident_state(ContextId(early_id))
                assert parent.workspace_grants == (_network(first),)
                assert early.workspace_grants == ()
