"""A store a Step-era Host left mid-Run opens with its old work still readable.

Each test copies a store a Host wrote while it worked in Steps and was killed
with a Run running, pausing or cancelling (`released_step_work_1`, written by
the released v0.1.4), upgrades and opens it on this
Host with a scripted model, and reads the old execution through the Dashboard:
its CodeRuns stay listed and the old Run's usage reads the same before and
after the Host opens the store again.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import anyio
import pytest
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject, is_string_object_dict
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import original_invocation, retained_runs
from perdura.kernel.run.final_failure import awaits_system_recovery
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_RETAINED = Path(__file__).parents[2] / "fixtures/persisted/released_step_work_1"
_OPEN = frozenset({RunPhase.RUNNING, RunPhase.PAUSING, RunPhase.CANCELLING})


def _copy(store: Path, scenario: str) -> ContextId:
    retained = _RETAINED / scenario
    shutil.copytree(retained / "instance", store)
    for context in (store / "contexts").iterdir():
        # The fixture's empty owned directories have no tracked files.
        for name in ("workspace", "shared", "resources"):
            (context / name).mkdir(exist_ok=True)
    facts = json.loads((retained / "identities.json").read_text())
    assert is_string_object_dict(facts)
    return ContextId(str(facts["context_id"]))


def _ended(state: ContextState) -> bool:
    """The old Run has ended for good, and so has any inference answering it.

    A Run stopped as failed is replaced by one native inference, admitted
    after the Run's own end is committed.
    """

    runs = retained_runs(state)
    if any(run.phase in _OPEN for run in runs):
        return False
    code = state.code_runs
    if code.admissions:
        lifecycle = code.admissions[-1].lifecycle
        return (
            code.active_inference() is None
            and not code.pending
            and lifecycle is not None
            and lifecycle.phase is not InferencePhase.QUEUED
        )
    return not awaits_system_recovery(runs[-1])


async def _settled(host: LaneHost, context_id: ContextId) -> ContextState:
    runtime = host_server_state(host.app).services.runtime
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await runtime.snapshot(context_id)
    subscription = runtime.subscribe(context_id)
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not _ended(runtime.resident_state(context_id)):
                await subscription.receive()
    finally:
        await subscription.aclose()
    return await runtime.snapshot(context_id)


async def _old_execution(
    host: LaneHost, context_id: ContextId, run_id: str
) -> tuple[JsonObject, tuple[str, ...]]:
    """The old Run's usage and the CodeRuns the Dashboard lists for it."""

    usage = await host.http.get(
        "/ui-api/v1/diagnostics/usage",
        params={"context_id": str(context_id), "inference_id": run_id},
    )
    assert usage.status_code == 200, usage.text
    listed = await host.http.get(
        f"/ui-api/v1/contexts/{context_id}/code-runs",
        params={"inference_id": run_id},
    )
    assert listed.status_code == 200, listed.text
    page = listed.json()
    view = usage.json()
    assert is_string_object_dict(view)
    return view, tuple(str(item["code_run_id"]) for item in page["items"])


@pytest.mark.parametrize(
    ("scenario", "ended"),
    [
        ("killed_python", RunPhase.FAILED),
        ("killed_pause", RunPhase.PAUSED),
        ("killed_cancel", RunPhase.CANCELLED),
    ],
)
async def test_an_interrupted_run_stays_readable_after_the_first_open(
    scenario: str, ended: RunPhase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    context_id = _copy(store, scenario)
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            state = await _settled(host, context_id)
            (run,) = retained_runs(state)
            run_id = str(run.invocation.run_id)
            first = await _old_execution(host, context_id, run_id)
        answered = len(inference.received_payloads)
        async with open_lane_host(store) as host:
            reopened = await _settled(host, context_id)
            again = await _old_execution(host, context_id, run_id)
        assert len(inference.received_payloads) == answered
    assert run.phase is ended
    usage, code_runs = first
    # Every Step the old Run executed is still listed as one of its CodeRuns.
    assert code_runs == tuple(str(step_id) for step_id in run.step_ids)
    assert code_runs
    summary = usage["summary"]
    assert is_string_object_dict(summary)
    assert summary["model_call_count"]
    assert again == first
    assert retained_runs(reopened) == retained_runs(state)
    admissions = state.code_runs.admissions
    if ended is RunPhase.FAILED:
        # The input the interrupted Run was started for is answered once, by
        # one native inference.
        (answer,) = admissions
        assert answer.lifecycle is not None
        assert answer.lifecycle.phase is InferencePhase.SUCCEEDED
        assert (
            answer.origin.input_message_id
            == original_invocation(state, run).input_message_id
        )
        assert answered == 1
    else:
        # A pausing or cancelling Run ends as it was asked to, without one.
        assert admissions == ()
        assert answered == 0
