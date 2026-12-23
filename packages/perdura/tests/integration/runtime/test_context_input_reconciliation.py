"""Retained inputs and scheduling controls through the public Context boundary."""

import json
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
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.events import SubscriptionId
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.runtime.context_execution import ContextRunLoop
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.events.models import EventFired
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId, RunId

pytestmark = [
    pytest.mark.contract_family("runtime.context"),
    pytest.mark.no_dashboard_release_input,
]


@pytest.mark.anyio
async def test_resuming_an_idle_context_does_not_invent_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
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
            records = await restarted.http.get(
                f"/ui-api/v1/contexts/{owner}/inferences"
            )
            assert records.json()["items"] == []
            assert inference.request_count == 0


@pytest.mark.anyio
async def test_pausing_a_queued_execution_releases_its_input_for_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "queued-pause"
    starting, release = anyio.Event(), anyio.Event()
    initialize = ContextRunLoop.__init__
    held = False

    def initialize_loop(loop, *, execute_inference=None, **arguments):
        if execute_inference is None:
            initialize(loop, execute_inference=None, **arguments)
            return

        async def hold_first_inference(state, execution):
            nonlocal held
            if not held:
                held = True
                starting.set()
                await release.wait()
            await execute_inference(state, execution)

        initialize(loop, execute_inference=hold_first_inference, **arguments)

    monkeypatch.setattr(ContextRunLoop, "__init__", initialize_loop)
    turn = code_tool_turn(
        "Answering the retained input after resume.",
        """page = await me.dashboard.messages()
request = next(row for row in page["messages"] if row["data"].get("text") == "Hold until resumed")
await me.get(request["message_id"]).reply("retained input handled")""",
    )
    async with scripted_inference(
        root, monkeypatch, (turn, "The retained input is handled.")
    ) as inference:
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
                predicate=lambda state: bool(inference_read_facts(state))
                and inference_read_facts(state)[-1].phase is RunPhase.PAUSED,
                what="the queued inference paused before its first CodeRun",
            )
            assert snapshot.steps == ()
            assert not snapshot.code_runs.records
            assert inference.request_count == 0
            (pending,) = snapshot.conversation_inputs
            assert str(pending.message_id) == message_id
            assert pending.assigned_run_id is None
        assert inference.request_count == 0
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
                predicate=lambda state: len(inference_read_facts(state)) == 2
                and inference_read_facts(state)[-1].phase is RunPhase.SUCCEEDED,
                what="the fresh execution to consume the released input",
            )
            assert not settled.steps
            (code,) = settled.code_runs.settled
            assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback
            (note,) = settled.code_runs.notes
            assert note.input_message_id == pending.message_id
            assert inference.request_count == 2
            assert (
                settled.inbox.deliveries_of_message(pending.message_id)[-1].phase.value
                == "consumed"
            )
            assert inference_read_facts(settled)[0].phase is RunPhase.PAUSED


@pytest.mark.anyio
async def test_a_read_handle_notification_does_not_wake_a_settled_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "read-handle"
    turn = code_tool_turn(
        "Read the shell result and end this inference.",
        "session = await shell.new_session()\n"
        'job = session.spawn(["true"])\n'
        "value = await job\n"
        "await session.close()",
    )
    async with scripted_inference(
        root, monkeypatch, (turn, "The shell result was read.")
    ) as inference:
        async with open_lane_host(root) as host:
            owner = await permitted_workspace_context(host)
            await post_directed_message(host, owner, "Read the shell result once")
            snapshot = await wait_for_context_state(
                host_server_state(host.app),
                context_id=owner,
                predicate=lambda state: bool(inference_read_facts(state))
                and inference_read_facts(state)[-1].phase is RunPhase.SUCCEEDED,
                what="the execution that read its Handle result to settle",
            )
            assert len(inference_read_facts(snapshot)) == 1
            (code,) = snapshot.code_runs.settled
            assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback
        async with open_lane_host(root) as restarted:
            state = await restarted.http.get(f"/api/v1/contexts/{owner}/state")
            assert state.json()["status"] == "idle"
            records = await restarted.http.get(
                f"/ui-api/v1/contexts/{owner}/inferences"
            )
            assert len(records.json()["items"]) == 1
            assert inference.request_count == 2


@pytest.mark.anyio
async def test_a_paused_event_input_survives_restart_and_keeps_its_wake_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "retained-event"
    subscribe = code_tool_turn(
        "Subscribe to the file before ending the inference.",
        "subscription = await events.subscribe(\n"
        'source=events.source.file.watch(["signal.txt"], changes=["created"]),\n'
        ")",
    )
    async with scripted_inference(
        root,
        monkeypatch,
        (subscribe, "The file watch is active.", "The retained event arrived."),
    ) as inference:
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
            assert len(inference_read_facts(fired)) == 1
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
                predicate=lambda state: len(inference_read_facts(state)) >= 2
                and inference_read_facts(state)[-1].phase
                in {RunPhase.SUCCEEDED, RunPhase.FAILED},
                what="the fresh event execution to settle",
            )
            assert inference_read_facts(settled)[-1].phase is RunPhase.SUCCEEDED
            assert len(inference_read_facts(settled)) == 2
            assert settled.code_runs.admissions[-1].origin.input_message_id == fire_id
            assert not settled.steps
            assert settled.code_runs.notes[-1].input_message_id == fire_id
            payload = inference.received_payloads[-1]
            assert isinstance(payload, dict)
            (recorded,) = [
                json.JSONDecoder().raw_decode(
                    str(message["content"]).rsplit("[Input]\n", 1)[1].lstrip()
                )[0]
                for message in payload["messages"]
                if "[Input]\n" in str(message["content"])
            ]
            fact = recorded["input"]
            assert fact["kind"] == "event.fired"
            assert fact["message_id"] == str(fire_id)
            assert fact["body"]["source"]["path"] == "signal.txt"
            assert fact["body"]["subscription_id"] == subscription["event_id"]
            frame = settled.inbox.frame(fire_id)
            assert frame.meta.name == EVENT_FIRED
            wake = EventFired.model_validate(frame.payload)
            assert wake.subscription_id == subscription["event_id"]
            assert inference.request_count == 3


@pytest.mark.anyio
async def test_an_inspection_survives_a_concurrent_context_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "inspection"
    turn = code_tool_turn("Record one CodeRun before the inspection.", "None")
    async with scripted_inference(
        root, monkeypatch, (turn, "The CodeRun is recorded.")
    ):
        async with open_lane_host(root) as host:
            owner = await personal_context_id(host)
            await converse(host, owner, "Record one CodeRun")
            snapshot = await host_server_state(
                host.app
            ).services.runtime.context_snapshot(ContextId(owner))
            entered, release = anyio.Event(), anyio.Event()
            original = ContextRuntimeQueries.configuration_for
            held = False

            async def configuration_after_control(
                queries: ContextRuntimeQueries,
                state: ContextState,
                run_id: RunId | None = None,
            ) -> ResolvedContext:
                nonlocal held
                if state.record.context_id == owner and run_id is None and not held:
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
                    await host.http.get(f"/ui-api/v1/contexts/{owner}/applications")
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
