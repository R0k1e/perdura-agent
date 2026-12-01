"""Retained inputs and scheduling controls through the public Context boundary."""

from pathlib import Path

import anyio
import httpx
import pytest
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.events import SubscriptionId
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.runtime.context_execution import ContextRunLoop
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.invocation_boundary import InvocationTriggerKind
from perdura.kernel.run.invocation_boundary import invocation_trigger
from perdura.primitive.identities import ContextId, RunId

pytestmark = [
    pytest.mark.contract_family("runtime.context"),
    pytest.mark.no_dashboard_release_input,
]


@pytest.mark.anyio
async def test_resuming_an_idle_context_does_not_invent_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "idle-resume"
    async with scripted_inference(root, monkeypatch, ()) as inference:
        async with open_lane_host(root) as host:
            owner = await personal_context_id(host)
            initial = await host.http.get(f"/api/v1/contexts/{owner}/state")
            paused = await host.http.post(
                f"/api/v1/contexts/{owner}:pause",
                json={"expected_revision": initial.json()["control_revision"]},
                headers=headers("idle-pause", "idle-pause"),
            )
            assert paused.status_code == 200, paused.text
            resumed = await host.http.post(
                f"/api/v1/contexts/{owner}:resume",
                json={"expected_revision": paused.json()["control_revision"]},
                headers=headers("idle-resume", "idle-resume"),
            )
            assert resumed.status_code == 200, resumed.text
            assert resumed.json()["status"] == "idle"
            # Closing and reopening runs the recovered dispatcher to quiescence.
        async with open_lane_host(root) as restarted:
            observed = await restarted.http.get(f"/api/v1/contexts/{owner}/state")
            assert observed.json()["status"] == "idle"
            records = await restarted.http.get(f"/ui-api/v1/contexts/{owner}/runs")
            assert records.json()["items"] == []
            assert inference.request_count == 0


@pytest.mark.anyio
async def test_pausing_a_queued_execution_releases_its_input_for_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "queued-pause"
    starting, release = anyio.Event(), anyio.Event()
    initialize = ContextRunLoop.__init__
    held = False

    def initialize_loop(loop, *, opening_facts, **arguments):
        async def hold_first_start(**inputs):
            nonlocal held
            if not held:
                held = True
                starting.set()
                await release.wait()
            return await opening_facts(**inputs)

        initialize(loop, opening_facts=hold_first_start, **arguments)

    monkeypatch.setattr(ContextRunLoop, "__init__", initialize_loop)
    turn = execute_python_turn(
        "Answering the retained input after resume.",
        'await me.mailbox[me.step][0].reply("retained input handled")\nreturn',
    )
    async with scripted_inference(root, monkeypatch, (turn,)):
        async with open_lane_host(root) as host:
            owner = await personal_context_id(host)
            message_id = await post_directed_message(host, owner, "Hold until resumed")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await starting.wait()
            try:
                current = await host.http.get(f"/api/v1/contexts/{owner}/state")
                paused = await host.http.post(
                    f"/api/v1/contexts/{owner}:pause",
                    json={"expected_revision": current.json()["control_revision"]},
                    headers=headers("queued-pause", "queued-pause"),
                )
                assert paused.status_code == 200, paused.text
            finally:
                release.set()
            snapshot = await wait_for_context_state(
                host_server_state(host.app),
                context_id=owner,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.PAUSED,
                what="the execution paused before its first Step",
            )
            assert snapshot.steps == ()
            (pending,) = snapshot.conversation_inputs
            assert str(pending.message_id) == message_id
            assert pending.assigned_run_id is None
        async with open_lane_host(root) as restarted:
            state = await restarted.http.get(f"/api/v1/contexts/{owner}/state")
            resumed = await restarted.http.post(
                f"/api/v1/contexts/{owner}:resume",
                json={"expected_revision": state.json()["control_revision"]},
                headers=headers("queued-resume", "queued-resume"),
            )
            assert resumed.status_code == 200, resumed.text
            settled = await wait_for_context_state(
                host_server_state(restarted.app),
                context_id=owner,
                predicate=lambda state: len(state.runs) == 2
                and state.runs[-1].phase is RunPhase.SUCCEEDED,
                what="the fresh execution to consume the released input",
            )
            assert len(settled.steps) == 1
            assert settled.steps[0].inbox_message_ids.count(pending.message_id) == 1
            assert (
                settled.inbox.deliveries_of_message(pending.message_id)[-1].phase.value
                == "consumed"
            )
            assert settled.runs[0].phase is RunPhase.PAUSED


@pytest.mark.anyio
async def test_a_read_handle_notification_does_not_wake_a_settled_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "read-handle"
    turn = execute_python_turn(
        "Read the shell result and end this work.",
        "session = await shell.new_session()\n"
        'job = await session.spawn(["true"])\n'
        "value = await job.get()\n"
        "await session.close()\nreturn",
    )
    async with scripted_inference(root, monkeypatch, (turn,)) as inference:
        async with open_lane_host(root) as host:
            owner = await permitted_workspace_context(host)
            await post_directed_message(host, owner, "Read the shell result once")
            snapshot = await wait_for_context_state(
                host_server_state(host.app),
                context_id=owner,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.SUCCEEDED,
                what="the execution that read its Handle result to settle",
            )
            assert len(snapshot.runs) == 1
        async with open_lane_host(root) as restarted:
            state = await restarted.http.get(f"/api/v1/contexts/{owner}/state")
            assert state.json()["status"] == "idle"
            records = await restarted.http.get(f"/ui-api/v1/contexts/{owner}/runs")
            assert len(records.json()["items"]) == 1
            assert inference.request_count == 1


@pytest.mark.anyio
async def test_a_paused_event_input_survives_restart_and_keeps_its_wake_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "retained-event"
    subscribe = execute_python_turn(
        "Subscribe before parking the current work.",
        "subscription = await events.subscribe(\n"
        'source=events.source.file.watch(["signal.txt"], changes=["created"]),\n'
        'action=events.action.msg(text="Retained event input"))\nawait suspend()',
    )
    consume = execute_python_turn(
        "Read the retained event in its fresh execution.",
        'firing = next(item for item in me.mailbox[me.step] if item.meta["name"] == "event.fired")\n'
        'assert firing.gist["text"] == "Retained event input"\nreturn',
    )
    async with scripted_inference(root, monkeypatch, (subscribe, consume)) as inference:
        async with open_lane_host(root) as host:
            owner = await permitted_workspace_context(host)
            await converse(host, owner, "Watch a signal, then wait for it")
            listed = await host.http.get(f"/api/v1/contexts/{owner}/events")
            (subscription,) = [row for row in listed.json() if row["origin"] == "agent"]
            current = await host.http.get(f"/api/v1/contexts/{owner}/state")
            paused = await host.http.post(
                f"/api/v1/contexts/{owner}:pause",
                json={"expected_revision": current.json()["control_revision"]},
                headers=headers("event-input-pause", "event-input-pause"),
            )
            assert paused.status_code == 200, paused.text
            (context_workspace_root(root, ContextId(owner)) / "signal.txt").write_text(
                "signal\n", encoding="utf-8"
            )
            fired = await wait_for_context_state(
                host_server_state(host.app),
                context_id=owner,
                predicate=lambda state: state.events.require(
                    SubscriptionId(subscription["event_id"])
                ).fire_count
                == 1,
                what="the event input to commit while its Context is paused",
            )
            fire_id = fired.events.require(
                SubscriptionId(subscription["event_id"])
            ).last_fired_message_id
            assert fire_id is not None
            assert len(fired.runs) == 1
            pending = next(
                item for item in fired.conversation_inputs if item.message_id == fire_id
            )
            assert pending.assigned_run_id is None
        async with open_lane_host(root) as restarted:
            current = await restarted.http.get(f"/api/v1/contexts/{owner}/state")
            resumed = await restarted.http.post(
                f"/api/v1/contexts/{owner}:resume",
                json={"expected_revision": current.json()["control_revision"]},
                headers=headers("event-input-resume", "event-input-resume"),
            )
            assert resumed.status_code == 200, resumed.text
            settled = await wait_for_context_state(
                host_server_state(restarted.app),
                context_id=owner,
                predicate=lambda state: len(state.runs) >= 2
                and state.runs[-1].phase in {RunPhase.SUCCEEDED, RunPhase.FAILED},
                what="the fresh event execution to settle",
            )
            assert settled.runs[-1].phase is RunPhase.SUCCEEDED
            assert len(settled.runs) == 2
            assert settled.runs[-1].invocation.wake_message_id == fire_id
            assert fire_id in settled.steps[-1].inbox_message_ids
            trigger = invocation_trigger(settled, settled.runs[-1])
            assert trigger.kind is InvocationTriggerKind.EVENT
            assert trigger.message_id == fire_id
            assert trigger.subscription_id == subscription["event_id"]
            assert inference.request_count == 2


@pytest.mark.anyio
@pytest.mark.parametrize("recorded_step", [True, False], ids=["step", "applications"])
async def test_recorded_step_inspection_survives_a_concurrent_context_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded_step: bool
) -> None:
    root = tmp_path / "recorded-step-read"
    turn = execute_python_turn(
        "End this execution before inspecting its Step.", "return"
    )
    async with scripted_inference(root, monkeypatch, (turn,)):
        async with open_lane_host(root) as host:
            owner = await personal_context_id(host)
            await converse(host, owner, "Record one Step")
            snapshot = await host_server_state(
                host.app
            ).services.runtime.context_snapshot(ContextId(owner))
            (step,) = snapshot.steps
            entered, release = anyio.Event(), anyio.Event()
            original = ContextRuntimeQueries.configuration_for
            held = False

            async def configuration_after_control(
                queries: ContextRuntimeQueries,
                state: ContextState,
                run_id: RunId | None = None,
            ) -> ResolvedContext:
                nonlocal held
                if (
                    state.record.context_id == owner
                    and run_id == (step.run_id if recorded_step else None)
                    and not held
                ):
                    held = True
                    entered.set()
                    await release.wait()
                return await original(queries, state, run_id)

            monkeypatch.setattr(
                ContextRuntimeQueries, "configuration_for", configuration_after_control
            )
            responses: list[httpx.Response] = []

            async def inspect() -> None:
                responses.append(
                    await host.http.get(
                        f"/ui-api/v1/contexts/{owner}/runs/{step.run_id}/steps/{step.step_id}/full-context"
                        if recorded_step
                        else f"/ui-api/v1/contexts/{owner}/applications"
                    )
                )

            async with anyio.create_task_group() as group:
                group.start_soon(inspect)
                try:
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await entered.wait()
                    paused = await host.http.post(
                        f"/api/v1/contexts/{owner}:pause",
                        json={"expected_revision": snapshot.record.control_revision},
                        headers=headers("inspection-pause", "inspection-pause"),
                    )
                    assert paused.status_code == 200, paused.text
                finally:
                    release.set()

            (response,) = responses
            assert response.status_code == 200, response.text
            if recorded_step:
                assert response.json()["step_id"] == str(step.step_id)


@pytest.mark.anyio
async def test_an_event_after_return_waits_for_a_real_message_to_reopen_the_goal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "settled-event"
    subscribe = execute_python_turn(
        "Subscribe and return the current goal.",
        "subscription = await events.subscribe(\n"
        'source=events.source.file.watch(["signal.txt"], changes=["created"]),\n'
        'action=events.action.msg(text="Retained event input"))\nreturn',
    )
    consume = execute_python_turn(
        "Read the retained event after the real message.",
        'firing = next(item for item in me.mailbox[me.step] if item.meta["name"] == "event.fired")\n'
        'assert firing.gist["text"] == "Retained event input"\nreturn',
    )
    async with scripted_inference(root, monkeypatch, (subscribe, consume)) as inference:
        async with open_lane_host(root) as host:
            owner = await permitted_workspace_context(host)
            await converse(host, owner, "Watch a signal and return")
            runtime = host_server_state(host.app)
            before = runtime.services.runtime.resident_state(ContextId(owner))
            assert before.record.goal_outcome is not None
            (context_workspace_root(root, ContextId(owner)) / "signal.txt").write_text(
                "signal\n", encoding="utf-8"
            )
            fired = await wait_for_context_state(
                runtime,
                context_id=owner,
                predicate=lambda state: any(
                    item.fire_count == 1
                    for item in state.events.subscriptions
                    if item.subscription.origin.value == "agent"
                ),
                what="the settled goal's retained event",
            )
            assert fired.record.goal_outcome == before.record.goal_outcome
            assert len(fired.runs) == 1
            execution_id = await converse(host, owner, "Read the retained event")
            after = runtime.services.runtime.resident_state(ContextId(owner))
            assert len(after.runs) == 2
            assert (
                after.run(RunId(execution_id)).invocation.communication_origin
                is not None
            )
            result = await host.http.get(f"/api/v1/contexts/{owner}/result")
            assert result.status_code == 200, result.text
            assert result.json()["status"] == "returned"
            assert after.run(RunId(execution_id)).phase is RunPhase.SUCCEEDED
            event_id = next(
                item.last_fired_message_id
                for item in after.events.subscriptions
                if item.subscription.origin.value == "agent"
            )
            assert event_id in after.steps[-1].inbox_message_ids
            assert inference.request_count == 2
