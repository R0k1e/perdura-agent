"""Public Context cancellation preserves canonical Run outcomes."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest
from helpers.native_active_run import create_native_context
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.native_run_execution import build_native_execution_supervisor
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextControlAction
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.control import CONTEXT_CONTROLLED, ContextControlled
from perdura.kernel.run.messages import RUN_CANCEL_REQUESTED, RunChanged
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import ContextId, LogPosition, RunId

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.no_dashboard_release_input,
]


@dataclass
class _CompletedRun:
    runs: list[RunRecord] = field(default_factory=list)
    observed: anyio.Event = field(default_factory=anyio.Event)

    async def __call__(self, run: RunRecord) -> None:
        self.runs.append(run)
        self.observed.set()


async def _create_context_with_pending_run(
    opened: NativeExternalRuns, key: str
) -> tuple[ContextId, RunId]:
    context_id = await create_native_context(opened, key=key)
    await opened.conversation.dispatch_pending_context_conversation(context_id)
    state = await opened.contexts.snapshot(context_id)
    (run,) = state.runs
    return context_id, run.invocation.run_id


async def _cancel_context(
    opened: NativeExternalRuns, context_id: ContextId, *, key: str
) -> dict[str, object]:
    state = await opened.contexts.snapshot(context_id)
    response = await opened.client.post(
        f"/api/v1/contexts/{context_id}:cancel",
        headers={"Idempotency-Key": key},
        json={"expected_revision": state.record.control_revision},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _finish_tool_free_run(
    opened: NativeExternalRuns, tmp_path: Path, context_id: ContextId
) -> _CompletedRun:
    completed = _CompletedRun()
    async with build_native_execution_supervisor(
        opened.contexts, tmp_path, completed, owner=context_id
    ) as execution:
        await execution.start(context_id)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await completed.observed.wait()
    return completed


async def test_public_cancel_records_one_idempotent_run_cancellation_fact(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        context_id, run_id = await _create_context_with_pending_run(
            opened, "queued-run-cancel-intent"
        )
        before = await opened.contexts.snapshot(context_id)
        body = {"expected_revision": before.record.control_revision}
        response = await opened.client.post(
            f"/api/v1/contexts/{context_id}:cancel",
            headers={"Idempotency-Key": "queued-context-cancel-intent"},
            json=body,
        )
        assert response.status_code == 200, response.text
        committed = await opened.contexts.snapshot(context_id)
        replay = await opened.client.post(
            f"/api/v1/contexts/{context_id}:cancel",
            headers={"Idempotency-Key": "queued-context-cancel-intent"},
            json=body,
        )
        assert replay.status_code == 200, replay.text
        assert replay.json() == response.json()
        assert await opened.contexts.snapshot(context_id) == committed

        controls = await opened.contexts.read_by_name(
            context_id, CONTEXT_CONTROLLED, after=LogPosition(0), limit=10
        )
        assert len(controls) == 1
        assert isinstance(controls[0][2].data, ContextControlled)
        assert controls[0][2].data.action is ContextControlAction.CANCEL
        assert controls[0][2].data.execution_id == run_id

        completed = await _finish_tool_free_run(opened, tmp_path, context_id)
        canonical = (await opened.contexts.snapshot(context_id)).run(run_id)
        assert completed.runs
        assert all(observed == canonical for observed in completed.runs)
        assert canonical.phase is RunPhase.CANCELLED
        assert canonical.error is None
        events = await opened.contexts.read_by_name(
            context_id, RUN_CANCEL_REQUESTED, after=LogPosition(0), limit=10
        )
        assert len(events) == 1
        event = events[0][2]
        assert isinstance(event.data, RunChanged)
        assert event.data.run.invocation.run_id == run_id
        assert event.data.run.phase is RunPhase.CANCELLED


async def test_public_cancel_does_not_change_a_succeeded_run(tmp_path: Path) -> None:
    async with native_external_runs(tmp_path) as opened:
        context_id, run_id = await _create_context_with_pending_run(
            opened, "succeeded-before-cancel"
        )
        completed = await _finish_tool_free_run(opened, tmp_path, context_id)
        before = await opened.contexts.snapshot(context_id)
        assert before.run(run_id).phase is RunPhase.SUCCEEDED
        assert completed.runs
        assert all(observed == before.run(run_id) for observed in completed.runs)

        await _cancel_context(opened, context_id, key="cancel-after-run-return")
        after = await opened.contexts.snapshot(context_id)
        assert after.run(run_id) == before.run(run_id)
        assert after.code_runs == before.code_runs
        assert after.record.control_action is ContextControlAction.CANCEL
