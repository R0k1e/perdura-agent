"""One thing handed off is one workspace, through a real Host and scripted Agents.

Personal subscribes nothing and opens a workspace. No Agent closes itself: an
Agent ends its goal with return, and Perdura archives a workspace whose goal
returned once nothing in it still runs, holds open work, subscribes, waits on
the person or serves an app. A message reopens a workspace Perdura reclaimed, from the person
or from Personal alike, and one that meets the reclaim still closing waits for
it; one the person archived stays closed until restored. A reclaim closes the
browser sessions and pages its Agents left open, and a reopen restores none.
Personal's own goal never settles, so a workspace's result still wakes it.
"""

import platform
import socket
from pathlib import Path
from typing import Literal

import anyio
import psutil
import pytest
from helpers.app_plugins import APP_PLUGIN, APP_VERSION, ship_app_plugin
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import read_test_context_step_context, read_test_context_steps
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextGoalStatus, ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.app import reclaimed_workspace_reopening
from perdura.app.context_close_completion import ContextCloseCompletion
from perdura.app.context_use_cases import WORKSPACE_AGENT_ROLE
from perdura.app.workspace_reclaim import WorkspaceReclaim
from perdura.infra.process.process_liveness import (
    capture_process_identity,
    process_identity_still_alive,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk._generated.models import Folder
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")


def _children(host: LaneHost, parent_id: str) -> list[str]:
    directory = host_server_state(host.app).services.runtime.state.contexts
    return [
        str(entry.intent.context_id)
        for entry in directory.entries
        if entry.intent.parent_context_id == ContextId(parent_id)
    ]


async def _state(host: LaneHost, context_id: str, predicate, what: str) -> ContextState:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=predicate,
        what=what,
    )


def _closed(state: ContextState) -> bool:
    return state.record.lifecycle is ContextLifecycle.CLOSED


def _current(host: LaneHost, context_id: str) -> ContextState:
    return host_server_state(host.app).services.runtime.resident_state(
        ContextId(context_id)
    )


def _responsible(state: ContextState) -> ContextEndpointDescriptor:
    endpoint_id = state.record.responsible_endpoint_id
    assert endpoint_id is not None
    descriptor = state.communication.endpoint(endpoint_id).endpoint.descriptor
    assert isinstance(descriptor, ContextEndpointDescriptor)
    return descriptor


async def _create(host: LaneHost, key: str) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal=f"Handle {key}",
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    return str(created.unwrap().context_id)


async def _lifecycle_revision(host: LaneHost, workspace_id: str) -> int:
    lifecycle = await host.http.get(f"/api/v1/workspaces/{workspace_id}/lifecycle")
    assert lifecycle.status_code == 200, lifecycle.text
    return int(lifecycle.json()["revision"])


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only already-created workspace identifiers are inserted into the fixed list/reopen/read programs.",
)
@pytest.mark.anyio
async def test_no_agent_closes_itself_and_personal_reopens_an_archived_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "handed-off"
    async with scripted_inference(root, monkeypatch, ()) as inference:
        async with open_lane_host(root) as host:
            personal_id = await permitted_personal_context(host)
            operator_id = await _create(host, "operator-workspace")
            inference.enqueue_response(
                execute_python_turn(
                    "Keep the operator workspace watching.",
                    'tick = await events.subscribe(source=events.source.timer.every(3600.0, max_fires=3), action=events.action.msg(text="tick"))\nreturn True',
                )
            )
            await _state(
                host,
                operator_id,
                lambda state: state.record.goal_outcome is not None,
                "operator workspace settled",
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Hand the reminder to its own workspace.",
                    """names = {row['module'] + '.' + row['name'] for row in (await me.context.capabilities())['tools']['tool_specs']}
assert not {name for name in names if name.startswith('events.')}, names
try:
    await me.context.close()
except OperationFailed:
    pass
else:
    raise RuntimeError("Personal closed itself")
reminder = await workspace.open("Remind the person, every hour.")
return""",
                )
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Watch the time and the inbox, start a helper and wait.",
                    """for control in (me.context.close(), me.context.pause()):
    try:
        await control
    except OperationFailed:
        pass
    else:
        raise RuntimeError("A workspace Agent ended itself by a control")
await events.subscribe(source=events.source.timer.every(3600.0, max_fires=3), action=events.action.msg(text="tick"))
await events.subscribe(source=events.source.file.watch(["inbox/*.txt"]), action=events.action.msg(text="files"))
helper = await agents.create("Park until closed.")
await suspend()""",
                )
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Park.",
                    """try:
    await me.context.close()
except OperationFailed:
    pass
else:
    raise RuntimeError("A child closed itself")
await suspend()""",
                )
            )
            opened = await converse(host, personal_id, "Remind me every hour.")
            personal = _current(host, personal_id)
            assert personal.run(opened).error is None
            # Personal's turn ended with return, which settles no goal.
            assert personal.record.goal_outcome is None
            (workspace_id,) = [
                child for child in _children(host, personal_id) if child != operator_id
            ]
            await _state(
                host,
                workspace_id,
                lambda state: any(run.phase is RunPhase.WAITING for run in state.runs),
                "workspace parked after starting its helper",
            )
            # WAITING is also how a failed Step recovers into another turn.
            # The parked Step itself has to have completed with no error.
            steps = await read_test_context_steps(root, ContextId(workspace_id))
            assert steps and all(
                step.status == "completed" and step.error is None for step in steps
            ), [(step.step_seq, step.status, step.error) for step in steps]
            (helper_id,) = _children(host, workspace_id)
            await _state(
                host,
                helper_id,
                lambda state: any(run.phase is RunPhase.WAITING for run in state.runs),
                "helper parked",
            )
            workspace = _current(host, workspace_id)
            assert workspace.record.lifecycle is ContextLifecycle.OPEN
            assert all(run.error is None for run in workspace.runs), workspace.runs
            assert _current(host, helper_id).record.lifecycle is ContextLifecycle.OPEN
            operator_state = _current(host, operator_id)
            assert operator_state.record.lifecycle is ContextLifecycle.OPEN
            assert _responsible(workspace).role == WORKSPACE_AGENT_ROLE
            assert (
                _responsible(workspace).role,
                _responsible(workspace).driver.description,
            ) == (
                _responsible(operator_state).role,
                _responsible(operator_state).driver.description,
            )
            assert _responsible(personal).role != WORKSPACE_AGENT_ROLE
            listed = await host.http.get("/ui-api/v1/workspaces")
            assert listed.status_code == 200, listed.text
            next_fire = {
                item["context_id"]: item["next_timer_fire_at"]
                for item in listed.json()["items"]
            }
            assert next_fire[workspace_id] is not None, next_fire
            # A parked helper that waits on a timer, not on a reply, is not idle.
            assert {
                item["waits_only_for_reply"] for item in listed.json()["items"]
            } == {False}

            # The archive ends the workspace before its goal had an outcome:
            # Personal, whose goal never settled, is woken and reads it closed.
            inference.enqueue_response(
                execute_python_turn(
                    "Read the archived reminder.",
                    """try:
    await reminder.result()
except OperationFailed as closed:
    assert closed.error.code == "context_closed", closed.error
else:
    raise RuntimeError("An archived workspace had a result")
return""",
                )
            )
            personal_runs = len(_current(host, personal_id).runs)
            archived = await host.http.post(
                f"/api/v1/workspaces/{workspace_id}:archive",
                json={
                    "expected_revision": await _lifecycle_revision(host, workspace_id)
                },
                headers=headers("archive-reminder", "archive-reminder"),
            )
            assert archived.status_code == 200, archived.text
            await _state(host, workspace_id, _closed, "the person archived it")
            woken = await _state(
                host,
                personal_id,
                lambda state: len(state.runs) > personal_runs
                and state.runs[-1].phase is RunPhase.SUCCEEDED,
                "Personal woken by the closed workspace",
            )
            assert woken.runs[-1].error is None, woken.runs[-1]
            assert woken.record.goal_outcome is None
            detail = await host.http.get(f"/ui-api/v1/contexts/{workspace_id}")
            assert detail.json()["reopens_on_message"] is False, detail.text
            refused = await host.http.post(
                f"/api/v1/contexts/{workspace_id}/channels/{operator_channel_id(ContextId(workspace_id))}/messages",
                json={"message": "Are you there?"},
                headers=headers("to-archived", "to-archived"),
            )
            assert refused.status_code >= 400, refused.text
            assert _current(host, workspace_id).record.lifecycle is (
                ContextLifecycle.CLOSED
            )

            inference.enqueue_response(
                execute_python_turn(
                    "Find the archived workspace and reopen it.",
                    f"""listed = {{handle.context_id for handle in await workspace.list()}}
assert {workspace_id!r} not in listed, listed
everything = {{handle.context_id: handle for handle in await workspace.list(include_archived=True)}}
reminder = everything[{workspace_id!r}]
assert (await reminder.state())["lifecycle"] == "closed"
reopened = await reminder.reopen()
assert reopened["lifecycle"] == "open", reopened
assert (await reminder.reopen())["lifecycle"] == "open"
try:
    await type(reminder)(context_id={operator_id!r}).reopen()
except OperationFailed:
    pass
else:
    raise RuntimeError("Personal reopened an operator-created workspace")
return""",
                )
            )
            reopened = await converse(host, personal_id, "Bring the reminder back.")
            personal = _current(host, personal_id)
            assert personal.run(reopened).error is None, personal.run(reopened)
            for context_id in (workspace_id, helper_id):
                await _state(
                    host,
                    context_id,
                    lambda state: state.record.lifecycle is ContextLifecycle.OPEN,
                    "reopened with its archived helper",
                )


@pytest.mark.anyio
async def test_a_returned_personal_is_woken_when_its_workspace_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "returned-personal-hears-its-workspace"
    async with scripted_inference(root, monkeypatch, ()) as inference:
        async with open_lane_host(root) as host:
            personal_id = await permitted_personal_context(host)
            inference.enqueue_response(
                execute_python_turn(
                    "Hand it off and end the turn.",
                    'await workspace.open("Finish when told.")\nreturn',
                )
            )
            inference.enqueue_response(
                execute_python_turn("Wait to be told.", "await suspend()")
            )
            await converse(host, personal_id, "Hand this off.")
            (workspace_id,) = _children(host, personal_id)
            await _state(
                host,
                workspace_id,
                lambda state: any(run.phase is RunPhase.WAITING for run in state.runs),
                "the workspace parked until it is told",
            )
            # Personal's turn returns without settling its goal.
            returned = await _state(
                host,
                personal_id,
                lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.SUCCEEDED,
                "Personal's turn returned",
            )
            assert returned.record.goal_outcome is None
            turns = len(returned.runs)

            inference.enqueue_response(execute_python_turn("Finish.", "return"))
            inference.enqueue_response(
                execute_python_turn("Tell the person it finished.", "return")
            )
            await post_directed_message(host, workspace_id, "Finish now.")
            woken = await _state(
                host,
                personal_id,
                lambda state: len(state.runs) > turns
                and state.runs[-1].phase in {RunPhase.SUCCEEDED, RunPhase.FAILED},
                "Personal woken by its finished workspace",
            )

            assert len(woken.runs) == turns + 1, woken.runs
            wake = woken.runs[-1].invocation.wake_message_id
            assert wake is not None
            assert str(woken.inbox.frame(wake).meta.name) == "handle.ready"
            steps = await read_test_context_steps(root, ContextId(personal_id))
            shown = await read_test_context_step_context(
                root, ContextId(personal_id), steps[-1].step_id
            )
            assert any(
                str(item.message.meta.name) == "handle.ready"
                for item in shown.mailbox_items
            )


@pytest.mark.anyio
async def test_perdura_reclaims_a_fired_reminder_and_a_message_reopens_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "default-permission-reminder"
    turns = (
        execute_python_turn(
            "Hand the reminder to its own workspace.",
            'await workspace.open("Remind the person once.")\nreturn',
        ),
        execute_python_turn(
            "Wait for the reminder time.",
            'await events.subscribe(source=events.source.timer.after(0.5), action=events.action.msg(text="time"))\nawait suspend()',
        ),
        execute_python_turn("Remind and finish.", "return"),
        execute_python_turn("The reminder went out.", "return"),
    )
    async with scripted_inference(root, monkeypatch, turns) as inference:
        async with open_lane_host(root) as host:
            personal_id = await personal_context_id(host)
            await converse(host, personal_id, "Remind me once.")
            (workspace_id,) = _children(host, personal_id)
            closed = await _state(
                host, workspace_id, _closed, "Perdura reclaimed the fired reminder"
            )
            assert closed.runs[-1].phase is RunPhase.SUCCEEDED, closed.runs[-1]
            assert closed.record.goal_outcome is not None
            assert closed.record.goal_outcome.kind is ContextGoalStatus.RETURNED
            # Personal's goal never settled, so the workspace's result woke it.
            personal = await _state(
                host,
                personal_id,
                lambda state: len(state.runs) == 2
                and state.runs[-1].phase is RunPhase.SUCCEEDED,
                "Personal woken by its workspace's result",
            )
            assert personal.record.goal_outcome is None
            listed = await host.http.get("/ui-api/v1/workspaces")
            assert listed.status_code == 200, listed.text
            assert workspace_id not in {
                item["context_id"]
                for item in listed.json()["items"]
                if item["lifecycle"] == "open"
            }
            detail = await host.http.get(f"/ui-api/v1/contexts/{workspace_id}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["reopens_on_message"] is True, detail.text

            inference.enqueue_response(
                execute_python_turn("Answer the follow-up.", "return")
            )
            inference.enqueue_response(
                execute_python_turn("The follow-up went out.", "return")
            )
            runs = len(closed.runs)
            await post_directed_message(host, workspace_id, "Remind me again.")
            answered = await _state(
                host,
                workspace_id,
                lambda state: len(state.runs) > runs
                and state.runs[-1].phase is RunPhase.SUCCEEDED,
                "the message reopened and woke the reclaimed workspace",
            )
            assert answered.runs[-1].error is None, answered.runs[-1]
            await _state(host, workspace_id, _closed, "reclaimed again once done")
            # The reopened workspace's second outcome wakes Personal too.
            told = await _state(
                host,
                personal_id,
                lambda state: len(state.runs) == 3
                and state.runs[-1].phase is RunPhase.SUCCEEDED,
                "Personal woken by the reopened workspace's second outcome",
            )
            wake = told.runs[-1].invocation.wake_message_id
            assert wake is not None
            assert str(told.inbox.frame(wake).meta.name) == "handle.ready"


_TOLD_AGAIN = execute_python_turn("It finished again.", "return")


@pytest.mark.parametrize("sender", ["personal", "person"])
@pytest.mark.anyio
async def test_a_message_meeting_a_reclaim_still_closing_waits_and_reopens_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sender: Literal["personal", "person"],
) -> None:
    root = tmp_path / f"mid-reclaim-{sender}"
    finishing = anyio.Event()
    waiting = anyio.Event()
    finalize = ContextCloseCompletion.finalize

    async def held_finalize(
        self: ContextCloseCompletion, context_id: ContextId, expected_revision: int
    ) -> None:
        # The reclaim stays closing until the test lets it finish.
        if finishing.is_set():
            await finalize(self, context_id, expected_revision)

    was_reclaimed = reclaimed_workspace_reopening.was_reclaimed

    async def observe_closing(state, receipt):
        reclaimed = await was_reclaimed(state, receipt)
        if reclaimed and state.record.lifecycle is ContextLifecycle.CLOSING:
            waiting.set()
        return reclaimed

    monkeypatch.setattr(ContextCloseCompletion, "finalize", held_finalize)
    monkeypatch.setattr(reclaimed_workspace_reopening, "was_reclaimed", observe_closing)
    turns = (
        execute_python_turn(
            "Hand it off.",
            'job = await workspace.open("Answer when asked.")\nreturn',
        ),
        execute_python_turn("Answered.", "return"),
        execute_python_turn("It finished.", "return"),
    )
    async with scripted_inference(root, monkeypatch, turns) as inference:
        async with open_lane_host(root) as host:
            personal_id = await personal_context_id(host)
            await converse(host, personal_id, "Hand this off.")
            (workspace_id,) = _children(host, personal_id)
            closing = await _state(
                host,
                workspace_id,
                lambda state: state.record.lifecycle is ContextLifecycle.CLOSING,
                "Perdura began reclaiming the returned workspace",
            )
            await _state(
                host,
                personal_id,
                lambda state: len(state.runs) == 2
                and state.runs[-1].phase is RunPhase.SUCCEEDED,
                "Personal woken by its workspace's result",
            )
            runs = len(closing.runs)
            outcome: dict[str, str] = {}

            async def send() -> None:
                if sender == "personal":
                    inference.enqueue_response(
                        execute_python_turn(
                            "Ask it once more.", 'await job.send("Once more.")\nreturn'
                        )
                    )
                    inference.enqueue_response(
                        execute_python_turn("Answered again.", "return")
                    )
                    inference.enqueue_response(_TOLD_AGAIN)
                    outcome["run"] = await converse(host, personal_id, "Ask again.")
                else:
                    inference.enqueue_response(
                        execute_python_turn("Answered again.", "return")
                    )
                    inference.enqueue_response(_TOLD_AGAIN)
                    await post_directed_message(host, workspace_id, "Once more.")

            async with anyio.create_task_group() as group:
                group.start_soon(send)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await waiting.wait()
                assert _current(host, workspace_id).record.lifecycle is (
                    ContextLifecycle.CLOSING
                )
                finishing.set()
                await host_server_state(
                    host.app
                ).services.runtime.contexts.request_close_reconciliation(
                    ContextId(workspace_id)
                )

            answered = await _state(
                host,
                workspace_id,
                lambda state: len(state.runs) > runs
                and state.runs[-1].phase is RunPhase.SUCCEEDED,
                "the message restored and woke the reclaimed workspace",
            )
            assert answered.runs[-1].error is None, answered.runs[-1]
            if sender == "personal":
                personal = _current(host, personal_id)
                assert personal.run(outcome["run"]).error is None, personal.run(
                    outcome["run"]
                )
            await _state(host, workspace_id, _closed, "reclaimed again once done")
            # The restored workspace's second outcome wakes Personal too.
            told = await _state(
                host,
                personal_id,
                lambda state: len(state.runs) == (4 if sender == "personal" else 3)
                and state.runs[-1].phase is RunPhase.SUCCEEDED,
                "Personal woken by the restored workspace's second outcome",
            )
            wake = told.runs[-1].invocation.wake_message_id
            assert wake is not None
            assert str(told.inbox.frame(wake).meta.name) == "handle.ready"


@pytest.mark.anyio
async def test_failed_subscribed_and_app_workspaces_stay_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "kept"
    ship_app_plugin(tmp_path / "authored", monkeypatch)
    async with scripted_inference(root, monkeypatch, ()) as inference:
        async with open_lane_host(root) as host:
            await personal_context_id(host)
            inference.enqueue_response(
                execute_python_turn(
                    "It cannot be done.", 'raise RunFailed("no such thing")'
                )
            )
            failed_id = await _create(host, "failed")
            await _state(
                host,
                failed_id,
                lambda state: state.record.goal_outcome is not None,
                "failed goal",
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Watch every hour.",
                    'tick = await events.subscribe(source=events.source.timer.every(3600.0, max_fires=3), action=events.action.msg(text="tick"))\nreturn True',
                )
            )
            subscribed_id = await _create(host, "subscribed")
            await _state(
                host,
                subscribed_id,
                lambda state: state.record.goal_outcome is not None,
                "subscribed goal returned",
            )
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"name": "Habits"},
                headers=headers("kept-app-workspace", "kept-app-workspace"),
            )
            assert created.status_code == 200, created.text
            app_id = created.json()["context_id"]
            plugins = await host.http.get(f"/ui-api/v1/contexts/{app_id}/plugins")
            assert plugins.status_code == 200, plugins.text
            bound = await host.http.patch(
                f"/ui-api/v1/contexts/{app_id}/plugins/{APP_PLUGIN}/binding",
                json={
                    "expected_revision": plugins.json()["revision"],
                    "decision": "bind",
                    "version": APP_VERSION,
                },
                headers=headers("kept-app-binding", "kept-app-binding"),
            )
            assert bound.status_code == 200, bound.text
            inference.enqueue_response(
                execute_python_turn("The tracker is built.", "return")
            )
            await converse(host, app_id, "Build me a habit tracker.")
            # A returned workspace whose child stopped with its work open.
            inference.enqueue_response(
                execute_python_turn(
                    "Handing it to a helper.",
                    'helper = await agents.create("Start the work.")\nreturn True',
                )
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Starting work, then stopping.",
                    'item = await work.create(goal="left open", refs=[me.mailbox[0][0]], done_when=["never"])\nawait item.start()\nraise RunFailed("stopped")',
                )
            )
            worked_id = await _create(host, "worked")
            await _state(
                host,
                worked_id,
                lambda state: state.record.goal_outcome is not None,
                "worked goal returned",
            )
            (helper_id,) = _children(host, worked_id)
            await _state(
                host,
                helper_id,
                lambda state: state.record.goal_outcome is not None,
                "the helper stopped with its work open",
            )
            inference.enqueue_response(execute_python_turn("Done.", "return True"))
            plain_id = await _create(host, "plain")
            # Every log advance asks about each open workspace; once the last
            # one is reclaimed, the earlier ones were judged after they settled.
            await _state(host, plain_id, _closed, "Perdura reclaimed the plain one")
            for context_id in (failed_id, subscribed_id, app_id, worked_id):
                state = _current(host, context_id)
                assert state.record.lifecycle is ContextLifecycle.OPEN, context_id
                assert state.record.goal_outcome is not None, context_id
            assert _current(host, failed_id).record.goal_outcome.kind is (
                ContextGoalStatus.FAILED
            )


@pytest.mark.anyio
async def test_a_settled_workspace_is_reclaimed_at_host_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "restart"
    async with scripted_inference(
        root, monkeypatch, (execute_python_turn("Done.", "return True"),)
    ):
        with monkeypatch.context() as held:

            async def keep(self: WorkspaceReclaim, context_id: ContextId) -> bool:
                del self, context_id
                return False

            # The first Host never reclaims, as a Host before this rule did.
            held.setattr(WorkspaceReclaim, "__call__", keep)
            async with open_lane_host(root) as host:
                await personal_context_id(host)
                workspace_id = await _create(host, "restart")
                await _state(
                    host,
                    workspace_id,
                    lambda state: state.record.goal_outcome is not None,
                    "goal returned",
                )
                assert _current(host, workspace_id).record.lifecycle is (
                    ContextLifecycle.OPEN
                )
        async with open_lane_host(root) as host:
            closed = await _state(
                host, workspace_id, _closed, "reclaimed when the Host started"
            )
            assert closed.record.goal_outcome is not None


def _browser_processes() -> frozenset[psutil.Process]:
    """Every Playwright driver or browser process this test process launched."""

    found: set[psutil.Process] = set()
    for process in psutil.Process().children(recursive=True):
        try:
            command = " ".join(process.cmdline()).lower()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if "playwright" in command or "chrom" in command:
            found.add(process)
    return frozenset(found)


def _still_running(launched: frozenset[psutil.Process]) -> list[psutil.Process]:
    _gone, alive = psutil.wait_procs(
        launched, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
    )
    running = []
    for process in alive:
        try:
            if process.status() != psutil.STATUS_ZOMBIE:
                running.append(process)
        except psutil.NoSuchProcess:
            continue
    return running


def _returned(state: ContextState) -> str:
    outcome = state.record.goal_outcome
    assert outcome is not None and outcome.kind is ContextGoalStatus.RETURNED, outcome
    return outcome.excerpt or ""


def _reclaimed_or_failed(state: ContextState) -> bool:
    return _closed(state) or any(run.phase is RunPhase.FAILED for run in state.runs)


_SHELL_LISTENER_TURN = execute_python_turn(
    "Start a listener and exercise the requested shell lifecycle.",
    """stop = me.context.args["stop"]
session = await shell.new_session()
job = await session.spawn([
    "bash", "-c",
    'python listener.py "$1" & '
    'if [ "$1" = reclaim ]; then '
    'while [ ! -f release ]; do sleep 0.05; done; '
    'else wait; fi',
    "listener", stop,
], timeout=None)
if stop != "reclaim":
    await suspend()
return "finished"
""",
)

_SHELL_CANCEL_TURN = execute_python_turn(
    "Cancel the listener and try the system process inspection program.",
    """await job.cancel()
pid = (me.workspace / "listening").read_text().split()[0]
inspection = await session.spawn(["/bin/ps", "-p", pid, "-o", "pid=,command="])
return "finished"
""",
)


@pytest.mark.anyio
@pytest.mark.skipif(platform.system() != "Darwin", reason="macOS Seatbelt lifecycle")
@pytest.mark.parametrize("stop", ["cancel", "reclaim", "shutdown"])
async def test_workspace_shell_lifecycle_releases_its_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    root = tmp_path / "instance"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "listener.py").write_text(
        """import os
from pathlib import Path
import signal
import socket
import sys

if sys.argv[1] == "reclaim":
    os.setpgid(0, 0)
else:
    os.setsid()
signal.signal(signal.SIGTERM, signal.SIG_IGN)
signal.signal(signal.SIGHUP, signal.SIG_IGN)
with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    Path("listener-address").write_text(f"{os.getpid()} {sock.getsockname()[1]}")
    Path("listener-address").rename("listening")
    signal.pause()
"""
    )
    listener: psutil.Process | None = None
    try:
        async with scripted_inference(
            root, monkeypatch, (_SHELL_LISTENER_TURN,)
        ) as inference:
            async with open_lane_host(root) as host:
                await personal_context_id(host)
                created = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        goal="Run a local listener",
                        args={"stop": stop},
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID,
                            mcp_servers=[],
                            folder=Folder(root=str(workspace)),
                        ),
                    ),
                    idempotency_key=IdempotencyKey(stop),
                )
                assert isinstance(created, Success), created
                workspace_id = str(created.unwrap().context_id)
                ready = workspace / "listening"
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not ready.exists():
                        await anyio.sleep(0.05)
                pid, port = map(int, ready.read_text().split())
                listener = psutil.Process(pid)
                identity = capture_process_identity(pid)
                assert identity is not None
                with socket.create_connection(
                    ("127.0.0.1", port), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
                ):
                    pass
                if stop != "shutdown":
                    if stop == "cancel":
                        inference.enqueue_response(_SHELL_CANCEL_TURN)
                        await post_directed_message(
                            host, workspace_id, "Stop the listener."
                        )
                    else:
                        (workspace / "release").touch()
                    closed = await _state(
                        host, workspace_id, _reclaimed_or_failed, "workspace finished"
                    )
                    assert _closed(closed), closed.runs
                    assert _returned(closed) == "'finished'"
                    assert not process_identity_still_alive(identity)
                    if stop == "cancel":
                        errors = {
                            str(operation.error.code): operation.error.details
                            for operation in closed.operations.operations
                            if operation.error is not None
                        }
                        assert "shell_invocation_cancelled" in errors
                        details = errors["shell_boundary_denied"]
                        assert details["exit_code"] == 126
                        assert details["denied_path"] is None
                        assert details["writable_roots"] == []
                        assert details["permission_refusals"] == []
            assert not process_identity_still_alive(identity)
            with (
                pytest.raises(ConnectionRefusedError),
                socket.create_connection(
                    ("127.0.0.1", port), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
                ),
            ):
                pass
    finally:
        if listener is not None:
            try:
                listener.kill()
            except psutil.NoSuchProcess:
                pass


@pytest.mark.xdist_group("browser-lifecycle")
@pytest.mark.anyio
async def test_a_reclaimed_workspace_closes_its_browser_and_reopens_without_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "browser"
    opened = execute_python_turn(
        "Open a page and finish.",
        "session = await browser.create()\n"
        "page = await session.new_page()\n"
        "held = (await session.state())['session']\n"
        'opened = f"{held} {page.url}"\n'
        "return opened",
    )
    reopened = execute_python_turn(
        "Open what the follow-up needs again.",
        "was = (await session.state())['session']\n"
        "fresh = await browser.create()\n"
        "again = await fresh.new_page()\n"
        "now = (await fresh.state())['session']\n"
        'reopened = f"{was} {now} {again.url}"\n'
        "return reopened",
    )
    async with scripted_inference(root, monkeypatch, (opened,)) as inference:
        async with open_lane_host(root) as host:
            await personal_context_id(host)
            before = _browser_processes()
            workspace_id = await _create(host, "browser")
            closed = await _state(
                host,
                workspace_id,
                _reclaimed_or_failed,
                "the browsing workspace reclaimed",
            )
            assert _closed(closed), closed.runs
            # The goal returned while its session and page were open, and the
            # reclaim closed that browser with the workspace.
            assert _returned(closed) == "'open about:blank'"
            assert _still_running(_browser_processes() - before) == []

            inference.enqueue_response(reopened)
            runs = len(closed.runs)
            await post_directed_message(host, workspace_id, "Look at it again.")
            again = await _state(
                host,
                workspace_id,
                lambda state: len(state.runs) > runs and _reclaimed_or_failed(state),
                "the reopened workspace reclaimed again",
            )
            assert _closed(again), again.runs
            # Reopening restored no page: the old session is no longer open, and
            # the Agent opened a new one, which the second reclaim closed too.
            was, now, url = _returned(again).strip("'").split()
            assert was != "open"
            assert (now, url) == ("open", "about:blank")
            assert _still_running(_browser_processes() - before) == []
