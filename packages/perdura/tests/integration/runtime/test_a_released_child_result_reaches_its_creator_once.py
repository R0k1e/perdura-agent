"""A result a released build's workspace published reaches Personal once.

The released v0.1.4 told the Agent that opened a workspace of a completed
WorkItem once the workspace's Run parked or ended. A Host stopped while that
Run went on had not told it; at a plain restart v0.1.4 took that Run up
again and told Personal when it ended. After the upgrade the workspace's
Inference goes on, and opening the workspace tells Personal, which wakes and
reads it: one request each, as v0.1.4 made beside its idle Maintenance round.
A restart tells it nothing again, and it does not matter which store was
upgraded first. Results the build told and Personal read wake nothing again.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import request_text, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.api.http.deps import HostServerState
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.kernel.context.code_run_state import InferenceAdmission, InferencePhase
from perdura.kernel.context.delegation import WORK_IDLE_REMINDED
from perdura.kernel.context.result_delivered import (
    CONTEXT_RESULT_DELIVERED,
    ContextResultDelivered,
)
from perdura.kernel.context.rows import DELEGATION
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_RELEASED = Path(__file__).parents[2] / "fixtures/persisted/released_step_work_1"


def _released(tmp_path: Path, scenario: str) -> tuple[Path, ContextId, ContextId]:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / scenario / "instance", root)
    identities = json.loads((_RELEASED / scenario / "identities.json").read_text())
    return (
        root,
        ContextId(identities["personal_id"]),
        ContextId(identities["workspace_id"]),
    )


async def _reached(
    server: HostServerState,
    *,
    context_id: str,
    predicate: Callable[[ContextView], bool],
    what: str,
) -> ContextView:
    """The Context's state once `predicate` holds, opening it first.

    An upgraded store opens its Contexts when something asks for one.
    """

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await view_context(server.services.runtime, ContextId(context_id))
    return await wait_for_context_state(
        server, context_id=context_id, predicate=predicate, what=what
    )


def _inferences(state: ContextView) -> tuple[InferenceAdmission, ...]:
    return tuple(item for item in state.inferences if item.lifecycle is not None)


def _settled(state: ContextView) -> bool:
    return all(
        item.lifecycle is not None and item.lifecycle.terminal_message_id is not None
        for item in _inferences(state)
    )


def _delivered(state: ContextView) -> list[ContextResultDelivered]:
    return [
        ContextResultDelivered.model_validate(entry.body)
        for entry in state.inputs
        if entry.name == CONTEXT_RESULT_DELIVERED
    ]


async def _told_once(
    root: Path, personal: ContextId, workspace: ContextId, inference
) -> ContextView:
    async with open_lane_host(root) as host:
        # The workspace tells Personal what it owes once it is open.
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await view_context(host_server_state(host.app).services.runtime, workspace)
        woken = await _reached(
            host_server_state(host.app),
            context_id=personal,
            predicate=lambda state: len(_inferences(state)) == 2 and parked(state),
            what="Personal woken by the workspace's result",
        )
        await _reached(
            host_server_state(host.app),
            context_id=workspace,
            predicate=lambda state: len(_inferences(state)) == 2
            and _settled(state)
            and parked(state),
            what="the workspace to go on, end and be reminded of its work",
        )
    (delivered,) = _delivered(woken)
    assert delivered.context_id == workspace
    assert delivered.title == "Tracker app"
    assert [item.name for item in delivered.files] == ["tracker.html"]
    # The workspace goes on, is reminded of the work Personal handed it, and
    # Personal reads the result: three requests.
    assert inference.request_count == 3
    assert any(
        "tracker.html" in json.dumps(request) for request in inference.received_payloads
    )
    return woken


async def test_a_result_the_host_stopped_before_telling_is_told_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, personal, workspace = _released(tmp_path, "child_published")
    async with scripted_inference(root, monkeypatch, ["Seen."] * 4) as inference:
        woken = await _told_once(root, personal, workspace, inference)
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            child = await _reached(
                server,
                context_id=workspace,
                predicate=lambda state: _settled(state) and parked(state),
                what="the workspace to open again",
            )
            again = await _reached(
                server,
                context_id=personal,
                predicate=parked,
                what="Personal after a restart",
            )
        assert inference.request_count == 3
    resumed, _reminded = _inferences(child)
    assert resumed.lifecycle is not None
    assert resumed.lifecycle.phase is InferencePhase.SUCCEEDED
    assert _delivered(again) == _delivered(woken)
    assert len(_inferences(again)) == len(_inferences(woken))


@pytest.mark.parametrize("first", ["creator", "child"])
async def test_the_upgrade_order_of_the_two_stores_tells_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    root, personal, workspace = _released(tmp_path, "child_published")
    instance = root / "_instance/db/domain.db"
    creator = context_store_path(root, personal)
    child = context_store_path(root, workspace)
    for store in (creator, child) if first == "creator" else (child, creator):
        await run_message_log_generation_upgrades(root, (instance, store))
    async with scripted_inference(root, monkeypatch, ["Seen."] * 4) as inference:
        await _told_once(root, personal, workspace, inference)


@pytest.mark.parametrize(
    "scenario", ["child_published", "child_unpublished", "children_told"]
)
async def test_an_open_workspace_stays_among_the_work_under_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / scenario / "instance", root)
    identities = json.loads((_RELEASED / scenario / "identities.json").read_text())
    personal = ContextId(identities["personal_id"])
    workspaces = identities.get("workspace_ids") or [identities["workspace_id"]]
    async with scripted_inference(root, monkeypatch, ["Seen."] * 4) as inference:
        async with open_lane_host(root) as host:
            await post_directed_message(host, personal, "What is under way?")
            await _reached(
                host_server_state(host.app),
                context_id=personal,
                predicate=lambda state: _native(state) >= 1 and parked(state),
                what="Personal to answer",
            )
        first = json.dumps(inference.received_payloads[0])
    state = first[first.index("[Current state]") :]
    for workspace in workspaces:
        assert f"[workspace:{workspace}]" in state


async def test_a_helper_that_had_not_begun_is_given_its_task_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The Host was killed before the helper's first Run started.
    released = _RELEASED.parent / "released_open_calls_1/opened_helper"
    root = tmp_path / "instance"
    shutil.copytree(released / "instance", root)
    creator = ContextId(
        json.loads((released / "identities.json").read_text())["context_id"]
    )
    async with scripted_inference(root, monkeypatch, ["Seen."] * 6) as inference:
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            opened = await _reached(
                server, context_id=creator, predicate=parked, what="the creator to open"
            )
            (delegation,) = opened.ask(lambda rows: rows.all(DELEGATION))
            helper = await _reached(
                server,
                context_id=delegation.receiver_context_id,
                predicate=lambda state: _was_reminded(state) and parked(state),
                what="the helper to answer and be reminded of its open work",
            )
    # It answers the task, and the reminder that the work is still open.
    assert len(_inferences(helper)) == 2
    asked = [
        request_text(request).rpartition("[Input]")
        for request in inference.received_payloads
    ]
    (told,) = (
        content
        for content, _, answers in asked
        if delegation.request_message_id in content and "idle_reminded" not in answers
    )
    _, *entries = told.split(delegation.request_message_id)
    (message,) = entries
    assert message.splitlines()[1] == delegation.task


def _was_reminded(state: ContextView) -> bool:
    return any(
        entry.name == WORK_IDLE_REMINDED and entry.claimed_by is not None
        for entry in state.inputs
    )


def _native(state: ContextView) -> int:
    """How many Inferences this build ran; converted ones asked nothing."""

    return sum(1 for item in _inferences(state) if item.origin.run_id is None)


async def test_results_the_build_already_told_wake_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Personal read each told result before the Host stopped; the upgrade
    # keeps those notices as read, so neither opening nor a restart wakes it.
    # Each workspace owes Personal nothing more, so none becomes a delegation.
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "children_told/instance", root)
    identities = json.loads((_RELEASED / "children_told/identities.json").read_text())
    personal = ContextId(identities["personal_id"])
    workspaces = [ContextId(item) for item in identities["workspace_ids"]]
    async with scripted_inference(root, monkeypatch, ["Seen."] * 8) as inference:
        for asked, text in enumerate(("Anything new?", "And now?"), start=1):
            async with open_lane_host(root) as host:
                server = host_server_state(host.app)
                for workspace in workspaces:
                    await _reached(
                        server,
                        context_id=workspace,
                        predicate=parked,
                        what="a told workspace to open",
                    )
                await _reached(
                    server,
                    context_id=personal,
                    predicate=parked,
                    what="Personal to open",
                )
                await post_directed_message(host, personal, text)
                answered = await wait_for_context_state(
                    server,
                    context_id=personal,
                    # Each native Inference asks once, so a state that holds
                    # one for every request is not older than the last one.
                    predicate=lambda state, asked=asked: _native(state) == asked
                    and inference.request_count == asked
                    and parked(state),
                    what="Personal to answer",
                )
            assert inference.request_count == asked
            assert answered.delegations == ()
            told = answered.inputs_named(CONTEXT_RESULT_DELIVERED)
            assert len(told) == len(workspaces)
            assert not {item.message_id for item in told} & {
                item.message_id for item in answered.open_inputs
            }
