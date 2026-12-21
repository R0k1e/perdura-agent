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
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.events import EventSourceKind, SubscriptionId
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.runtime.context_execution import (
    ContextRunLoop,
    ExecutionConfigurations,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.events.models import EventFired
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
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
            records = await restarted.http.get(
                f"/ui-api/v1/contexts/{owner}/inferences"
            )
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

    class HeldConfigurations:
        def __init__(self, delegate: ExecutionConfigurations) -> None:
            self.delegate = delegate

        def __getattr__(self, name: str):
            return getattr(self.delegate, name)

        async def prepare_configuration(self, configuration: ResolvedContext) -> None:
            nonlocal held
            if not held:
                held = True
                starting.set()
                await release.wait()
            await self.delegate.prepare_configuration(configuration)

    def initialize_loop(loop, *, configurations, **arguments):
        initialize(loop, configurations=HeldConfigurations(configurations), **arguments)

    monkeypatch.setattr(ContextRunLoop, "__init__", initialize_loop)
    turn = code_tool_turn(
        "Answering the retained input after resume.",
        "page = await me.dashboard.messages()\n"
        'request = next(row for row in page["messages"] if row["data"]["text"] == "Hold until resumed")\n'
        'await me.dashboard.send("retained input handled", reply_to=request["message_id"])\nNone',
    )
    async with scripted_inference(root, monkeypatch, (turn, "Done.")) as inference:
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
                what="the execution paused before its first native request",
            )
            assert snapshot.steps == ()
            (pending,) = snapshot.conversation_inputs
            assert str(pending.message_id) == message_id
            assert pending.unowned
            assert not snapshot.inbox.has_consumed(pending.message_id)
            await anyio.wait_all_tasks_blocked()
            assert inference.request_count == 0
            configuration = await host.http.get(f"/ui-api/v1/contexts/{owner}/settings")
            changed = await host.http.patch(
                f"/ui-api/v1/contexts/{owner}/settings",
                json={
                    "expected_revision": configuration.json()["revision"],
                    "patch": {"profile": {"user_timezone": "Asia/Tokyo"}},
                },
                headers=headers("queued-configuration", "queued-configuration"),
            )
            assert changed.status_code == 200, changed.text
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
                predicate=lambda state: len(state.runs) == 2
                and state.runs[-1].phase in SETTLED_RUN_PHASES,
                what="the fresh execution to consume the released input",
            )
            assert not settled.steps
            assert settled.runs[0].phase is RunPhase.PAUSED
            resumed_run = settled.runs[-1]
            assert resumed_run.phase is RunPhase.SUCCEEDED, resumed_run.error
            assert resumed_run.configuration.settings.user_timezone == "Asia/Tokyo"
            assert resumed_run.invocation.input_message_id == pending.message_id
            assert (
                resumed_run.invocation.wake_message_id
                == settled.record.control_message_id
            )
            (claimed,) = tuple(
                item
                for item in settled.conversation_inputs
                if item.message_id == pending.message_id
            )
            assert claimed.assigned_run_id == resumed_run.invocation.run_id
            (record,) = settled.code_runs.records
            assert record.run_id == resumed_run.invocation.run_id
            (code,) = settled.code_runs.settled
            assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback
            (reply,) = tuple(
                message
                for message in settled.communication.messages
                if getattr(message.content, "text", None) == "retained input handled"
            )
            assert reply.reply_to == pending.message_id
            assert inference.request_count == 2
        async with open_lane_host(root) as restarted:
            recovered = await host_server_state(
                restarted.app
            ).services.runtime.context_snapshot(ContextId(owner))
            assert [run.invocation.run_id for run in recovered.runs] == [
                run.invocation.run_id for run in settled.runs
            ]
            assert recovered.conversation_input(pending.message_id) == claimed
            assert inference.request_count == 2


@pytest.mark.anyio
async def test_a_read_handle_notification_does_not_wake_a_settled_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "read-handle"
    turn = code_tool_turn(
        "Read the shell result and end this work.",
        "session = await shell.new_session()\n"
        'job = session.spawn(["true"])\n'
        "value = await job\n"
        "await session.close()\nvalue",
    )
    async with scripted_inference(root, monkeypatch, (turn, "Done.")) as inference:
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
            (code,) = snapshot.code_runs.settled
            assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback
            recorded = await host.http.get(f"/ui-api/v1/contexts/{owner}/inferences")
            assert inference.request_count == 2
        async with open_lane_host(root) as restarted:
            state = await restarted.http.get(f"/api/v1/contexts/{owner}/state")
            assert state.json()["status"] == "idle"
            records = await restarted.http.get(
                f"/ui-api/v1/contexts/{owner}/inferences"
            )
            assert records.json()["items"] == recorded.json()["items"]
            assert inference.request_count == 2


@pytest.mark.anyio
async def test_a_paused_event_input_survives_restart_and_keeps_its_wake_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "retained-event"
    subscribe = code_tool_turn(
        "Subscribe for the next signal.",
        "subscription = await events.subscribe(\n"
        'source=events.source.file.watch(["signal.txt"], changes=["created"]),\n'
        ")\nNone",
    )
    async with scripted_inference(
        root, monkeypatch, (subscribe, "Subscribed.", "Saw the signal.")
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
            assert not settled.steps
            assert settled.runs[-1].invocation.input_message_id == fire_id
            requests = inference.received_payloads
            assert "signal.txt" in str(requests[-1])
            assert str(fire_id) in str(requests[-1])
            frame = settled.inbox.frame(fire_id)
            assert frame.message_id == fire_id
            assert frame.meta.name == EVENT_FIRED
            wake = EventFired.model_validate(frame.payload)
            assert wake.subscription_id == subscription["event_id"]
            assert wake.source.kind is EventSourceKind.FILE
            assert wake.action is None
            assert inference.request_count == 3


@pytest.mark.anyio
async def test_an_inspection_survives_a_concurrent_context_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "inspection"
    async with scripted_inference(root, monkeypatch, ("Done.",)):
        async with open_lane_host(root) as host:
            owner = await personal_context_id(host)
            await converse(host, owner, "Record one inference")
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
