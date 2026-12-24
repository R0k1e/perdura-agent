"""A store a Step-era Host left mid-Run opens with its old work still readable.

Each test copies a store a Host wrote while it worked in Steps and was killed
with a Run running, pausing or cancelling (`released_step_work_1`, written by
the released v0.1.4), upgrades and opens it on this
Host with a scripted model, and reads the old execution through the Dashboard:
the upgrade made the Run an ended Inference, its CodeRuns stay listed and its
usage reads the same before and after the Host opens the store again.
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
from perdura.abi.json import JsonObject, is_string_object_dict
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_RETAINED = Path(__file__).parents[2] / "fixtures/persisted/released_step_work_1"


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
    """No Inference is open, and no code waits to run.

    The upgrade ended the old Run as the Inference it became; the stop
    wakes nothing, so nothing else is admitted for it.
    """

    code = state.code_runs
    return (
        bool(code.admissions)
        and code.active_inference() is None
        and not code.pending
        and all(
            item.lifecycle is not None
            and item.lifecycle.phase is not InferencePhase.QUEUED
            for item in code.admissions
        )
    )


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
    host: LaneHost, context_id: ContextId, inference_id: str
) -> tuple[JsonObject, tuple[str, ...]]:
    """The old Run's usage and the CodeRuns the Dashboard lists for it."""

    usage = await host.http.get(
        "/ui-api/v1/diagnostics/usage",
        params={"context_id": str(context_id), "inference_id": inference_id},
    )
    assert usage.status_code == 200, usage.text
    listed = await host.http.get(
        f"/ui-api/v1/contexts/{context_id}/code-runs",
        params={"inference_id": inference_id},
    )
    assert listed.status_code == 200, listed.text
    page = listed.json()
    view = usage.json()
    assert is_string_object_dict(view)
    return view, tuple(str(item["code_run_id"]) for item in page["items"])


@pytest.mark.parametrize(
    ("scenario", "ended"),
    [
        ("killed_python", InferencePhase.FAILED),
        ("killed_pause", InferencePhase.PAUSED),
        ("killed_cancel", InferencePhase.CANCELLED),
    ],
)
async def test_an_interrupted_run_stays_readable_after_the_first_open(
    scenario: str,
    ended: InferencePhase,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = tmp_path / "instance"
    context_id = _copy(store, scenario)
    async with scripted_inference(store, monkeypatch, ("Noted.",) * 8) as inference:
        async with open_lane_host(store) as host:
            state = await _settled(host, context_id)
            (run,) = state.code_runs.admissions
            inference_id = str(run.origin.operation_id)
            first = await _old_execution(host, context_id, inference_id)
        answered = len(inference.received_payloads)
        async with open_lane_host(store) as host:
            reopened = await _settled(host, context_id)
            again = await _old_execution(host, context_id, inference_id)
        assert len(inference.received_payloads) == answered
    # The old Run is the Inference it became, ended as the stop left it.
    assert run.origin.run_id is not None
    assert run.lifecycle is not None
    assert run.lifecycle.phase is ended
    usage, code_runs = first
    # Every Step the old Run executed is listed as one of its CodeRuns.
    assert sorted(code_runs) == sorted(
        str(record.code_run_id)
        for record in state.code_runs.records
        if record.inference_id == run.origin.operation_id
    )
    assert code_runs
    summary = usage["summary"]
    assert is_string_object_dict(summary)
    assert summary["model_call_count"]
    assert again == first
    assert reopened.code_runs.admissions == state.code_runs.admissions
    # The stop wakes nothing: no model is asked for the old input again.
    assert answered == 0
