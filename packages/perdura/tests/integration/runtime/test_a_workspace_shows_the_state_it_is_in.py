"""A workspace's Dashboard reads state the state it is actually in.

An acceptance run found workspaces whose work failed listed as idle, a
recurring workspace whose failed goal held every firing still stating its next
firing, a workspace whose folder was moved away called an internal error, and
a workspace retrying an unreachable provider stating only that it worked. The
reads now carry each fact: the failure attention counts, what the held firings
wait for, the missing folder as the cause, and the provider retry with its
attempts.
"""

from __future__ import annotations

import json
from pathlib import Path
from time import time

import anyio
import pytest
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    ProviderRefusal,
    configure_local_provider,
    execute_python_turn,
    reserve_local_port,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.events import EventSubscriptionOrigin
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import ErrorCategory
from perdura.primitive.identities import OccurredAt
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.execution"),
]

_OVERLOADED = ProviderRefusal(
    status=503,
    body={"error": {"message": "The model is overloaded.", "type": "overloaded"}},
)


async def _create(host: LaneHost, goal: str) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal=goal,
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(goal.replace(" ", "-")),
    )
    assert isinstance(created, Success), created
    return str(created.unwrap().context_id)


async def _read(host: LaneHost, path: str) -> dict[str, object]:
    response = await host.http.get(path)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert isinstance(payload, dict)
    return payload


async def _progress(host: LaneHost, context_id: str) -> dict[str, object]:
    return await _read(host, f"/ui-api/v1/contexts/{context_id}/progress")


async def _listed(host: LaneHost, context_id: str) -> dict[str, object]:
    directory = await _read(host, "/ui-api/v1/workspaces?include_home=true")
    items = directory["items"]
    assert isinstance(items, list)
    (item,) = (entry for entry in items if entry["context_id"] == context_id)
    return item


async def _retry(host: LaneHost, context_id: str, key: str) -> None:
    state = await _read(host, f"/ui-api/v1/contexts/{context_id}/state")
    retried = await host.http.post(
        f"/ui-api/v1/contexts/{context_id}:retry",
        json={"expected_revision": state["control_revision"]},
        headers={"Idempotency-Key": key},
    )
    assert retried.status_code == 200, retried.text


def _tick(state: ContextState) -> EventSubscriptionRecord:
    (record,) = (
        record
        for record in state.events.subscriptions
        if record.subscription.origin is EventSubscriptionOrigin.AGENT
    )
    return record


async def test_a_failed_recurring_workspace_holds_its_firings_until_try_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "failed-recurring"
    # The schedule clock is held and moved one due instant at a time; the
    # Host scheduler still owns every firing and its admission.
    now = OccurredAt(time())
    changed = anyio.Event()

    async def wait_until(_clock: SystemScheduleClock, _due_at: OccurredAt) -> None:
        nonlocal changed
        await changed.wait()
        changed = anyio.Event()

    monkeypatch.setattr(SystemScheduleClock, "wait_until", wait_until)
    monkeypatch.setattr(ContextHostRuntime, "command_time", lambda _runtime: now)

    async def fire_next(host: LaneHost, context_id: str) -> None:
        nonlocal now
        progress = await _progress(host, context_id)
        conditions = progress["continuation_conditions"]
        assert isinstance(conditions, list)
        (condition,) = (
            item for item in conditions if item["source"]["kind"] == "timer"
        )
        assert condition["next_fire_at"] is not None
        now = OccurredAt(condition["next_fire_at"])
        changed.set()

    register = execute_python_turn(
        "Tick every hour and park.",
        "await events.subscribe(\n"
        "    source=events.source.timer.every(3600.0, max_fires=10),\n"
        '    action=events.action.msg(text="tick"),\n'
        ")\n"
        "await suspend()",
    )
    park = execute_python_turn("Wait for the next tick.", "await suspend()")
    async with scripted_inference(root, monkeypatch, (register, _OVERLOADED, park)):
        await set_instance_settings(root, ("--retry", json.dumps({"max_attempts": 1})))
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            context_id = await _create(host, "Tick every hour")
            await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: bool(state.events.subscriptions)
                and bool(state.runs)
                and state.runs[-1].phase is RunPhase.WAITING,
                what="the registering Run to park with its timer",
            )
            await fire_next(host, context_id)
            failed = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: state.runs[-1].phase is RunPhase.FAILED,
                what="the first firing's Run to fail on its model request",
            )
            failed_run = str(failed.runs[-1].invocation.run_id)

            progress = await _progress(host, context_id)
            assert progress["attention_run_id"] == failed_run
            assert progress["firings_held_until"] == "retry"
            listed = await _listed(host, context_id)
            assert listed["failed_run_count"] == 1
            assert listed["firings_held_until"] == "retry"
            attention = await _read(host, "/ui-api/v1/attention")
            failed_runs = attention["failed_runs"]
            assert isinstance(failed_runs, list)
            assert [run["run_id"] for run in failed_runs] == [failed_run]

            await fire_next(host, context_id)
            held = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: _tick(state).fire_count == 2,
                what="the second firing to arrive",
            )
            held_firing = _tick(held).last_fired_message_id
            assert held_firing is not None
            assert (await _progress(host, context_id))["firings_held_until"] == "retry"

            await _retry(host, context_id, "try-again-recurring")
            delivered = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: any(
                    held_firing in step.inbox_message_ids for step in state.steps
                ),
                what="the held firing to reach the retried execution",
            )
            assert len(delivered.runs) == len(failed.runs) + 1
            await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: state.runs[-1].phase is RunPhase.WAITING,
                what="the retried execution to park again",
            )
            progress = await _progress(host, context_id)
            assert progress["firings_held_until"] is None
            assert progress["attention_run_id"] is None


async def test_a_moved_workspace_folder_is_named_as_the_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "moved-folder"
    folder = (tmp_path / "folder-a").resolve()
    folder.mkdir()
    moved = tmp_path / "folder-b"
    done = execute_python_turn("Done.", "return")
    async with scripted_inference(root, monkeypatch, (done,)):
        async with open_lane_host(root) as host:
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"name": "Folder work", "folder": str(folder)},
                headers={"Idempotency-Key": "folder-work"},
            )
            assert created.status_code == 200, created.text
            context_id = str(created.json()["context_id"])
        folder.rename(moved)
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            await post_directed_message(host, context_id, "Are you still there?")
            failed = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.FAILED,
                what="the Run to fail on the missing folder",
            )
            # The boundary records what stopped the start as its own category.
            error = failed.runs[-1].error
            assert error is not None
            assert error.category is ErrorCategory.WORKSPACE_FOLDER_MISSING
            progress = await _progress(host, context_id)
            runs = progress["runs"]
            assert isinstance(runs, list)
            assert runs[0]["failure_cause"] == "workspace_folder_missing"
            assert progress["attention_run_id"] == runs[0]["run_id"]
            listed = await _listed(host, context_id)
            latest = listed["latest_run"]
            assert isinstance(latest, dict)
            assert latest["failure_cause"] == "workspace_folder_missing"

            # Putting the folder back is the remedy: Try again then completes
            # the work.
            moved.rename(folder)
            await _retry(host, context_id, "try-again-folder")
            await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: state.runs[-1].phase is RunPhase.SUCCEEDED,
                what="the retried Run to complete in the restored folder",
            )


async def test_a_run_retrying_an_unreachable_provider_states_its_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "provider-down"
    # Nothing listens on this port: every attempt is refused at once. The
    # wait before the next attempt is long enough to read the retry in, and
    # stopping the Host ends it.
    await configure_local_provider(root, reserve_local_port(), monkeypatch)
    await set_instance_settings(
        root,
        (
            "--retry",
            json.dumps({"max_attempts": 5, "wait_min": 50.0, "wait_max": 50.0}),
        ),
    )
    async with open_lane_host(root) as host:
        context_id = await _create(host, "Work while the provider is down")
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                progress = await _progress(host, context_id)
                if progress.get("provider_retry") is not None:
                    break
                await anyio.sleep(0.05)
        retry = progress["provider_retry"]
        assert isinstance(retry, dict)
        assert retry["attempts"] == 1
        assert retry["next_attempt_at"] > progress["observed_at"]
        runs = progress["runs"]
        assert isinstance(runs, list)
        assert runs[0]["phase"] == "running"


async def test_a_paused_workspace_reads_as_paused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "paused"
    park = execute_python_turn("Wait for the person.", "await suspend()")
    async with scripted_inference(root, monkeypatch, (park,)):
        async with open_lane_host(root) as host:
            context_id = await _create(host, "Wait for the person")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.WAITING,
                what="the Run to park",
            )
            assert (await _progress(host, context_id))["paused"] is False
            state = await _read(host, f"/ui-api/v1/contexts/{context_id}/state")
            paused = await host.http.post(
                f"/api/v1/contexts/{context_id}:pause",
                json={"expected_revision": state["control_revision"]},
                headers={"Idempotency-Key": "pause-parked"},
            )
            assert paused.status_code == 200, paused.text
            assert (await _progress(host, context_id))["paused"] is True
            assert (await _listed(host, context_id))["paused"] is True
