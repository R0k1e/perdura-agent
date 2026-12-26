"""One thing handed off is one workspace, through a real Host and scripted Agents.

Personal watches no timer, file or webhook and opens a workspace. No Agent
closes itself, and a workspace persists until the person archives it. Perdura
closes an idle child Agent once nothing in it still runs, holds open work,
subscribes, waits on the person or serves an app. A message reopens a child
Agent Perdura reclaimed, from the person or from its parent alike, and one that
meets the reclaim still closing waits for it; a workspace the person archived
stays closed until restored. A reclaim closes the browser sessions, pages and
shell processes its Agent left open, and a reopen restores none.
A workspace that returns or closes spends no turn of the Personal that opened it.
"""

import platform
import socket
from pathlib import Path
from typing import Literal

import anyio
import psutil
import pytest
from helpers.app_plugins import APP_PLUGIN, APP_VERSION, ship_app_plugin
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import (
    PARK_PROGRAM,
    parked,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.process_command_lines import command_line
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    ProviderRefusal,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.app import reclaimed_workspace_reopening
from perdura.app.context_close_completion import ContextCloseCompletion
from perdura.app.context_creation import WORKSPACE_AGENT_ROLE
from perdura.app.resting_contexts import ContextRest, RestingContexts
from perdura.infra.process.process_liveness import (
    capture_process_identity,
    process_identity_still_alive,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk._generated.models import Folder
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)


def _children(host: LaneHost, parent_id: str) -> list[str]:
    directory = host_server_state(host.app).services.runtime.state.contexts
    return [
        str(entry.intent.context_id)
        for entry in directory.entries
        if entry.intent.parent_context_id == ContextId(parent_id)
    ]


async def _state(host: LaneHost, context_id: str, predicate, what: str) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=predicate,
        what=what,
    )


def _closed(state: ContextView) -> bool:
    return state.record.lifecycle is ContextLifecycle.CLOSED


def _settled(state: ContextView) -> bool:
    """The Context's latest Run returned or finally failed."""

    return run_outcome(state).status is not RunOutcomeStatus.PENDING


def _inference_error(state: ContextView, inference_id: str) -> object:
    (fact,) = [
        item
        for item in state.inference_facts
        if str(item.inference_id) == str(inference_id)
    ]
    return fact.error


def _ended(state: ContextView) -> int:
    """How many inferences of the Context have ended."""

    return sum(
        item.lifecycle is not None and item.lifecycle.phase is not InferencePhase.QUEUED
        for item in state.inferences
    )


async def _eventually_children(host: LaneHost, parent_id: str) -> list[str]:
    """The children of `parent_id` once each is provisioned."""

    def ready() -> list[str]:
        directory = host_server_state(host.app).services.runtime.state.contexts
        entries = [
            entry
            for entry in directory.entries
            if entry.intent.parent_context_id == ContextId(parent_id)
        ]
        if not entries or any(
            entry.phase is not ContextProvisioningPhase.READY for entry in entries
        ):
            return []
        return [str(entry.intent.context_id) for entry in entries]

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not (children := ready()):
            await anyio.sleep(0.05)
    return children


async def _current(host: LaneHost, context_id: str) -> ContextView:
    return await view_context(
        host_server_state(host.app).services.runtime, ContextId(context_id)
    )


def _responsible(state: ContextView) -> ContextEndpointDescriptor:
    endpoint_id = state.record.responsible_endpoint_id
    assert endpoint_id is not None
    descriptor = state.endpoint(endpoint_id).endpoint.descriptor
    assert isinstance(descriptor, ContextEndpointDescriptor)
    return descriptor


async def _create(host: LaneHost, key: str) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions=f"Handle {key}",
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
                    "tick = await events.subscribe(source=events.source.timer.every(3600.0, max_fires=3))\nTrue  # perdura-test: report returned",
                )
            )
            await _state(
                host,
                operator_id,
                _settled,
                "operator workspace settled",
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Hand the reminder to its own workspace.",
                    """names = {row['module'] + '.' + row['name'] for row in (await me.capabilities())['tools']['tool_specs']}
assert not {name for name in names if name.startswith(('events.source.timer.', 'events.source.file.', 'events.webhook.'))}, names
try:
    await me.context.close()
except (AttributeError, OperationFailed):
    pass
else:
    raise RuntimeError("Personal closed itself")
reminder = await workspace.open("Remind the person, every hour.")
None  # perdura-test: report returned""",
                )
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Watch the time and the inbox, start a helper and wait.",
                    """for control in ("close", "pause"):
    try:
        await getattr(me.context, control)()
    except (AttributeError, OperationFailed):
        pass
    else:
        raise RuntimeError("A workspace Agent ended itself by a control")
await events.subscribe(source=events.source.timer.every(3600.0, max_fires=3))
await events.subscribe(source=events.source.file.watch(["inbox/*.txt"]))
helper = await agents.create("Park until closed.")
"""
                    + PARK_PROGRAM,
                )
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Park.",
                    """try:
    await me.context.close()
except (AttributeError, OperationFailed):
    pass
else:
    raise RuntimeError("A child closed itself")
# An idle child Agent is closed by Perdura; this one keeps watching.
await events.subscribe(source=events.source.timer.every(3600.0, max_fires=3))
"""
                    + PARK_PROGRAM,
                )
            )
            opened = await converse(host, personal_id, "Remind me every hour.")
            personal = await _current(host, personal_id)
            assert _inference_error(personal, opened) is None
            (workspace_id,) = [
                child for child in _children(host, personal_id) if child != operator_id
            ]
            parked_workspace = await _state(
                host,
                workspace_id,
                parked,
                "workspace parked after starting its helper",
            )
            # Each CodeRun the workspace ran succeeded.
            settled = parked_workspace.code_run_ends
            assert settled and all(
                item.outcome is CodeRunOutcome.SUCCEEDED for item in settled
            ), settled
            (helper_id,) = _children(host, workspace_id)
            await _state(host, helper_id, parked, "helper parked")
            workspace = await _current(host, workspace_id)
            assert workspace.record.lifecycle is ContextLifecycle.OPEN
            assert all(item.error is None for item in workspace.inference_facts), (
                workspace.inference_facts
            )
            assert (
                await _current(host, helper_id)
            ).record.lifecycle is ContextLifecycle.OPEN
            operator_state = await _current(host, operator_id)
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

            personal_runs = len((await _current(host, personal_id)).inferences)
            archived = await host.http.post(
                f"/api/v1/workspaces/{workspace_id}:archive",
                json={
                    "expected_revision": await _lifecycle_revision(host, workspace_id)
                },
                headers=headers("archive-reminder", "archive-reminder"),
            )
            assert archived.status_code == 200, archived.text
            await _state(host, workspace_id, _closed, "the person archived it")
            assert len((await _current(host, personal_id)).inferences) == personal_runs
            detail = await host.http.get(f"/ui-api/v1/contexts/{workspace_id}")
            assert detail.json()["reopens_on_message"] is False, detail.text
            refused = await host.http.post(
                f"/api/v1/contexts/{workspace_id}/channels/{operator_channel_id(ContextId(workspace_id))}/messages",
                json={"message": "Are you there?"},
                headers=headers("to-archived", "to-archived"),
            )
            assert refused.status_code >= 400, refused.text
            assert (await _current(host, workspace_id)).record.lifecycle is (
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
own = await type(reminder)(context_id={operator_id!r}).reopen()
assert own["lifecycle"] == "open", own
None  # perdura-test: report returned""",
                )
            )
            reopened = await converse(host, personal_id, "Bring the reminder back.")
            personal = await _current(host, personal_id)
            assert _inference_error(personal, reopened) is None
            for context_id in (workspace_id, helper_id):
                await _state(
                    host,
                    context_id,
                    lambda state: state.record.lifecycle is ContextLifecycle.OPEN,
                    "reopened with its archived helper",
                )


@pytest.mark.anyio
async def test_perdura_reclaims_a_fired_reminder_and_a_message_reopens_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "default-permission-reminder"
    turns = (
        execute_python_turn(
            "Hand the reminder to its own workspace.",
            'await workspace.open("Remind the person once.")\n' + PARK_PROGRAM,
        ),
        execute_python_turn(
            "Give the reminder to a helper.",
            'helper = await agents.create("Remind the person once.")\n' + PARK_PROGRAM,
        ),
        execute_python_turn(
            "Wait for the reminder time.",
            "await events.subscribe(source=events.source.timer.after(0.5))\n"
            + PARK_PROGRAM,
        ),
        "Reminded.",
    )
    async with scripted_inference(root, monkeypatch, turns) as inference:
        async with open_lane_host(root) as host:
            personal_id = await personal_context_id(host)
            await converse(host, personal_id, "Remind me once.")
            personal_inferences = len((await _current(host, personal_id)).inferences)
            (workspace_id,) = _children(host, personal_id)
            (helper_id,) = await _eventually_children(host, workspace_id)
            closed = await _state(
                host, helper_id, _closed, "Perdura reclaimed the fired reminder"
            )
            assert run_outcome(closed).status is RunOutcomeStatus.RETURNED
            # A workspace persists; only its idle child Agent was closed.
            assert (await _current(host, workspace_id)).record.lifecycle is (
                ContextLifecycle.OPEN
            )
            detail = await host.http.get(f"/ui-api/v1/contexts/{helper_id}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["reopens_on_message"] is True, detail.text

            inference.enqueue_response("Answered the follow-up.")
            ended = _ended(closed)
            await post_directed_message(host, helper_id, "Remind me again.")
            answered = await _state(
                host,
                helper_id,
                lambda state: _ended(state) > ended and _settled(state),
                "the message reopened and woke the reclaimed helper",
            )
            assert run_outcome(answered).status is RunOutcomeStatus.RETURNED
            await _state(host, helper_id, _closed, "reclaimed again once done")
            # Neither end spends a turn of Personal.
            assert (
                len((await _current(host, personal_id)).inferences)
                == personal_inferences
            )


@pytest.mark.parametrize("sender", ["parent", "person"])
@pytest.mark.anyio
async def test_a_message_meeting_a_reclaim_still_closing_waits_and_reopens_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sender: Literal["parent", "person"],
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
            "Hand it to a helper.",
            'helper = await agents.create("Answer when asked.")\n' + PARK_PROGRAM,
        ),
        "Answered.",
    )
    async with scripted_inference(root, monkeypatch, turns) as inference:
        async with open_lane_host(root) as host:
            personal_id = await personal_context_id(host)
            personal_inferences = len((await _current(host, personal_id)).inferences)
            workspace_id = await _create(host, f"mid-reclaim-{sender}")
            (helper_id,) = await _eventually_children(host, workspace_id)
            closing = await _state(
                host,
                helper_id,
                lambda state: state.record.lifecycle is ContextLifecycle.CLOSING,
                "Perdura began reclaiming the idle helper",
            )
            ended = _ended(closing)

            async def send() -> None:
                if sender == "parent":
                    inference.enqueue_response(
                        execute_python_turn(
                            "Ask it once more.",
                            'await helper.send("Once more.")\n' + PARK_PROGRAM,
                        )
                    )
                    inference.enqueue_response("Answered again.")
                    await post_directed_message(host, workspace_id, "Ask again.")
                else:
                    inference.enqueue_response("Answered again.")
                    await post_directed_message(host, helper_id, "Once more.")

            async with anyio.create_task_group() as group:
                group.start_soon(send)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await waiting.wait()
                assert (await _current(host, helper_id)).record.lifecycle is (
                    ContextLifecycle.CLOSING
                )
                finishing.set()
                await host_server_state(
                    host.app
                ).services.runtime.contexts.request_close_reconciliation(
                    ContextId(helper_id)
                )

            answered = await _state(
                host,
                helper_id,
                lambda state: _ended(state) > ended and _settled(state),
                "the message restored and woke the reclaimed helper",
            )
            assert run_outcome(answered).status is RunOutcomeStatus.RETURNED
            await _state(host, helper_id, _closed, "reclaimed again once done")
            # The workspace persists, and no end spends a turn of Personal.
            assert (await _current(host, workspace_id)).record.lifecycle is (
                ContextLifecycle.OPEN
            )
            assert (
                len((await _current(host, personal_id)).inferences)
                == personal_inferences
            )


@pytest.mark.anyio
async def test_failed_subscribed_and_app_workspaces_stay_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "kept"
    ship_app_plugin(tmp_path / "authored", monkeypatch)
    async with scripted_inference(root, monkeypatch, ()) as inference:
        async with open_lane_host(root) as host:
            await personal_context_id(host)
            # The provider refuses the inference: it fails.
            inference.enqueue_response(
                ProviderRefusal(status=400, body={"error": {"message": "refused"}})
            )
            failed_id = await _create(host, "failed")
            await _state(
                host,
                failed_id,
                _settled,
                "failed inference",
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Watch every hour.",
                    "tick = await events.subscribe(source=events.source.timer.every(3600.0, max_fires=3))\nTrue  # perdura-test: report returned",
                )
            )
            subscribed_id = await _create(host, "subscribed")
            await _state(
                host,
                subscribed_id,
                _settled,
                "subscribed inference ended",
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
                execute_python_turn(
                    "The tracker is built.", "None  # perdura-test: report returned"
                )
            )
            await converse(host, app_id, "Build me a habit tracker.")
            # A workspace whose child stopped with its work open.
            inference.enqueue_response(
                execute_python_turn(
                    "Handing it to a helper.",
                    'helper = await agents.create("Start the work.")\n' + PARK_PROGRAM,
                )
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Starting work, then stopping.",
                    'item = await work.create(goal="left open", refs=[opening_request], done_when=["never"])\n'
                    + PARK_PROGRAM,
                    opening_reference=True,
                )
            )
            # The idle reminder of the open item is answered and the work stays open.
            inference.enqueue_response("The work stays open for now.")
            worked_id = await _create(host, "worked")
            await _state(
                host,
                worked_id,
                _settled,
                "worked inference ended",
            )
            (helper_id,) = await _eventually_children(host, worked_id)
            await _state(
                host,
                helper_id,
                lambda state: _settled(state) and inference.unserved_turns == 0,
                "the helper stopped with its work open",
            )
            # A plain idle child Agent is what Perdura closes.
            inference.enqueue_response(
                execute_python_turn(
                    "Handing it to a helper.",
                    'helper = await agents.create("Finish at once.")\n' + PARK_PROGRAM,
                )
            )
            inference.enqueue_response("Done.")
            plain_id = await _create(host, "plain")
            (plain_helper_id,) = await _eventually_children(host, plain_id)
            # Every log advance asks about each open child Agent; once the last
            # one is reclaimed, the earlier ones were judged after they settled.
            await _state(
                host, plain_helper_id, _closed, "Perdura reclaimed the plain helper"
            )
            for context_id in (
                failed_id,
                subscribed_id,
                app_id,
                worked_id,
                helper_id,
                plain_id,
            ):
                state = await _current(host, context_id)
                assert state.record.lifecycle is ContextLifecycle.OPEN, context_id
                assert _settled(state), context_id
            assert run_outcome(await _current(host, failed_id)).status is (
                RunOutcomeStatus.FAILED
            )


@pytest.mark.anyio
async def test_an_idle_helper_is_reclaimed_at_host_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "restart"
    async with scripted_inference(
        root,
        monkeypatch,
        (
            execute_python_turn(
                "Hand it to a helper.",
                'helper = await agents.create("Finish once.")\n' + PARK_PROGRAM,
            ),
            execute_python_turn("Done.", "True  # perdura-test: report returned"),
        ),
    ):
        with monkeypatch.context() as held:

            async def keep(self: RestingContexts, context_id: ContextId) -> ContextRest:
                del self, context_id
                return ContextRest.BUSY

            # The first Host never reclaims, as a Host before this rule did.
            held.setattr(RestingContexts, "__call__", keep)
            async with open_lane_host(root) as host:
                await personal_context_id(host)
                workspace_id = await _create(host, "restart")
                (helper_id,) = await _eventually_children(host, workspace_id)
                await _state(host, helper_id, _settled, "the helper returned")
                assert (await _current(host, helper_id)).record.lifecycle is (
                    ContextLifecycle.OPEN
                )
        async with open_lane_host(root) as host:
            # A closed helper is not resident; its detail tells its lifecycle.
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while True:
                    detail = await host.http.get(f"/ui-api/v1/contexts/{helper_id}")
                    assert detail.status_code == 200, detail.text
                    if detail.json()["lifecycle"] == ContextLifecycle.CLOSED.value:
                        break
                    await anyio.sleep(0.05)
            assert detail.json()["reopens_on_message"] is True, detail.text
            assert (await _current(host, workspace_id)).record.lifecycle is (
                ContextLifecycle.OPEN
            )


def _browser_processes() -> frozenset[psutil.Process]:
    """Every Playwright driver or browser process this test process launched."""

    found: set[psutil.Process] = set()
    for process in psutil.Process().children(recursive=True):
        command = " ".join(command_line(process) or ()).lower()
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


def _returned(state: ContextView) -> object:
    outcome = run_outcome(state)
    assert outcome.status is RunOutcomeStatus.RETURNED, outcome
    return outcome.output


def _reclaimed_or_failed(state: ContextView) -> bool:
    return _closed(state) or any(
        item.phase is RunPhase.FAILED for item in state.inference_facts
    )


_SHELL_LISTENER_TURN = execute_python_turn(
    "Start a listener and exercise the requested shell lifecycle.",
    """stop = me.instructions.split()[-1]
session = await shell.new_session()
job = session.spawn([
    "bash", "-c",
    'python listener.py "$1" & '
    'if [ "$1" = reclaim ]; then '
    'while [ ! -f release ]; do sleep 0.05; done; '
    'else wait; fi',
    "listener", stop,
], timeout=None)
"finished"  # perdura-test: report returned
""",
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Inserts the scenario's stop word into a fixed agents.create hand-off program.",
)
def _hand_the_listener_off(stop: str) -> ExecutePythonTurn:
    return execute_python_turn(
        "Hand the listener to a helper.",
        f"helper = await agents.create('Run a local listener until {stop}')\n"
        + PARK_PROGRAM,
    )


_SHELL_CANCEL_TURN = execute_python_turn(
    "Cancel the listener and try the system process inspection program.",
    """await job.cancel()
pid = (me.workspace / "listening").read_text().split()[0]
inspection = session.spawn(["/bin/ps", "-p", pid, "-o", "pid=,command="])
"finished"  # perdura-test: report returned
""",
)


_SHELL_ENDED_TURN = execute_python_turn(
    "Report again, told that the command ended.",
    '"finished"  # perdura-test: report returned\n',
)


@pytest.mark.anyio
@pytest.mark.skipif(platform.system() != "Darwin", reason="macOS Seatbelt lifecycle")
@pytest.mark.parametrize("stop", ["cancel", "reclaim", "shutdown"])
async def test_a_helper_shell_lifecycle_releases_its_listener(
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
            root,
            monkeypatch,
            (
                _hand_the_listener_off(stop),
                _SHELL_LISTENER_TURN,
            ),
        ) as inference:
            async with open_lane_host(root) as host:
                await personal_context_id(host)
                created = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions=f"Run a local listener until {stop}",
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
                (helper_id,) = await _eventually_children(host, workspace_id)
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
                    # The listener is up before the code that started it
                    # settles; it is stopped once that code has ended, not
                    # while the helper's inference waits on it.
                    await _state(
                        host,
                        helper_id,
                        lambda state: bool(state.code_run_ends),
                        "the code that started the listener to settle",
                    )
                    if stop == "cancel":
                        inference.enqueue_response(_SHELL_CANCEL_TURN)
                        await post_directed_message(
                            host, helper_id, "Stop the listener."
                        )
                    else:
                        inference.enqueue_response(_SHELL_ENDED_TURN)
                        (workspace / "release").touch()
                    closed = await _state(
                        host, helper_id, _reclaimed_or_failed, "helper finished"
                    )
                    assert _closed(closed), closed.inference_facts
                    assert _returned(closed) == "finished"
                    assert not process_identity_still_alive(identity)
                    if stop == "cancel":
                        errors = {
                            str(operation.error.code): operation.error.details
                            for operation in closed.operations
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
        "opened  # perdura-test: report returned",
    )
    reopened = execute_python_turn(
        "Open what the follow-up needs again.",
        "was = (await session.state())['session']\n"
        "fresh = await browser.create()\n"
        "again = await fresh.new_page()\n"
        "now = (await fresh.state())['session']\n"
        'reopened = f"{was} {now} {again.url}"\n'
        "reopened  # perdura-test: report returned",
    )
    hand_off = execute_python_turn(
        "Hand the browsing to a helper.",
        'helper = await agents.create("Open a page.")\n' + PARK_PROGRAM,
    )
    async with scripted_inference(root, monkeypatch, (hand_off, opened)) as inference:
        async with open_lane_host(root) as host:
            await personal_context_id(host)
            before = _browser_processes()
            workspace_id = await _create(host, "browser")
            (helper_id,) = await _eventually_children(host, workspace_id)
            closed = await _state(
                host,
                helper_id,
                _reclaimed_or_failed,
                "the browsing helper reclaimed",
            )
            assert _closed(closed), closed.inference_facts
            # The helper's code ended while its session and page were open, and
            # the reclaim closed that browser with the helper.
            assert _returned(closed) == "open about:blank"
            assert _still_running(_browser_processes() - before) == []

            inference.enqueue_response(reopened)
            ended = _ended(closed)
            await post_directed_message(host, helper_id, "Look at it again.")
            again = await _state(
                host,
                helper_id,
                lambda state: _ended(state) > ended and _reclaimed_or_failed(state),
                "the reopened helper reclaimed again",
            )
            assert _closed(again), again.inference_facts
            # Reopening restored no page: the old session is no longer open, and
            # the Agent opened a new one, which the second reclaim closed too.
            returned = _returned(again)
            assert isinstance(returned, str), returned
            was, now, url = returned.split()
            assert was != "open"
            assert (now, url) == ("open", "about:blank")
            assert _still_running(_browser_processes() - before) == []
