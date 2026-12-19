"""A subscription's action is an async function that runs as a CodeRun.

A real Host runs a Workspace on the CodeRun path; the model's turns are
scripted. The Workspace subscribes a timer, and the test fires the timer by
command. A function action runs as a subscription CodeRun whose success stays
quiet and whose failure wakes the model once; a subscription without an
action wakes the model with the event itself.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.events import FIRE_EVENT_TIMER, FireEventTimer
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.scheduling.models import SchedulePhase
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import CommandId, ContextId, MessageId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.execution")

_TALLY = """async def tally(event):
    if event["fire_ordinal"] == 2:
        raise ValueError("the second tick has no ledger")
    return event["fire_ordinal"] * 10

await events.subscribe(
    events.source.timer.every(3600.0, max_fires=2),
    tally,
    name="Hourly tally",
)"""

_WAKE = """await events.subscribe(
    events.source.timer.every(3600.0, max_fires=1),
    name="Hourly check-in",
)"""


async def _open_workspace(host, key: str) -> tuple[ContextHostRuntime, ContextId]:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Keep the hourly ledger",
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    runtime = host_server_state(host.app).services.runtime
    assert isinstance(runtime, ContextHostRuntime)
    return runtime, ContextId(str(created.unwrap().context_id))


async def _subscribed(host, context: ContextId) -> ContextState:
    opened = await wait_for_context_state(
        host_server_state(host.app),
        context_id=str(context),
        predicate=lambda state: bool(state.code_runs.settled)
        and bool(state.runs)
        and state.runs[-1].phase in SETTLED_RUN_PHASES
        and not state.code_runs.pending,
        what="the Workspace to subscribe its timer",
    )
    (registration,) = opened.code_runs.settled
    assert registration.outcome is CodeRunOutcome.SUCCEEDED, (
        registration.detail,
        registration.traceback,
    )
    assert opened.schedules.schedules
    return opened


async def _fire(
    runtime: ContextHostRuntime, context: ContextId, ordinal: int, *, last: bool
) -> None:
    (schedule,) = (
        item
        for item in runtime.resident_state(context).schedules.schedules
        if item.phase is SchedulePhase.PENDING
    )
    await runtime.commands.submit(
        context,
        Command(
            command_id=CommandId(f"fire-tick-{ordinal}"),
            name=FIRE_EVENT_TIMER,
            data=FireEventTimer(
                schedule_id=schedule.schedule_id,
                fired_at=schedule.due_at,
                schedule_message_id=MessageId(f"tick-{ordinal}-schedule-fired"),
                event_message_id=MessageId(f"tick-{ordinal}-fired"),
                next_schedule_message_id=None
                if last
                else MessageId(f"tick-{ordinal + 1}-scheduled"),
            ),
        ),
        deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
    )


def _subscription_runs(state: ContextState, opened: ContextState):
    """The CodeRuns settled after the Workspace subscribed."""

    return state.code_runs.settled[len(opened.code_runs.settled) :]


async def _firings(host, context: ContextId) -> list[dict[str, object]]:
    response = await host.http.get(f"/ui-api/v1/contexts/{context}/events/activity")
    assert response.status_code == 200, response.text
    return response.json()


async def _requests_settle(inference: QueuedInferenceServer) -> int:
    assert await anyio.to_thread.run_sync(
        inference.all_scripted_responses_sent.wait,
        RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )
    await anyio.sleep(1)
    return inference.request_count


@pytest.mark.anyio
async def test_a_function_action_runs_quietly_and_its_failure_wakes_the_model_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn("Subscribe the hourly tally.", _TALLY),
            "The tally is subscribed.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            runtime, context = await _open_workspace(host, "hourly-tally")
            opened = await _subscribed(host, context)
            requests = await _requests_settle(inference)

            await _fire(runtime, context, 1, last=False)
            first = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(context),
                predicate=lambda state: len(_subscription_runs(state, opened)) == 1,
                what="the first tick's subscription CodeRun to settle",
            )
            (succeeded,) = _subscription_runs(first, opened)
            assert succeeded.outcome is CodeRunOutcome.SUCCEEDED, succeeded.traceback
            assert succeeded.value_excerpt == "10"
            await anyio.sleep(1)
            assert inference.request_count == requests
            (firing,) = await _firings(host, context)
            assert firing["outcome"] == "succeeded"
            assert firing["execution"]["kind"] == "code"

            inference.enqueue_response("The second tick failed; I will look.")
            await _fire(runtime, context, 2, last=True)
            second = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(context),
                predicate=lambda state: len(_subscription_runs(state, opened)) == 2,
                what="the second tick's subscription CodeRun to settle",
            )
            failed = _subscription_runs(second, opened)[-1]
            assert failed.outcome is CodeRunOutcome.FAILED
            assert await _requests_settle(inference) == requests + 1
            assert "the second tick has no ledger" in str(
                inference.received_payloads[-1]["messages"]
            )
            assert [item["outcome"] for item in await _firings(host, context)] == [
                "failed",
                "succeeded",
            ]


@pytest.mark.anyio
async def test_a_subscription_without_an_action_wakes_the_model_with_the_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn("Subscribe the hourly check-in.", _WAKE),
            "The check-in is subscribed.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            runtime, context = await _open_workspace(host, "hourly-check-in")
            opened = await _subscribed(host, context)
            requests = await _requests_settle(inference)

            inference.enqueue_response("The hour passed.")
            await _fire(runtime, context, 1, last=True)
            assert await _requests_settle(inference) == requests + 1
            woken = str(inference.received_payloads[-1]["messages"])
            assert '"fire_ordinal": 1' in woken
            assert '"action": null' in woken
            assert not _subscription_runs(runtime.resident_state(context), opened)
            (firing,) = await _firings(host, context)
            assert firing["execution"]["kind"] == "wake"
