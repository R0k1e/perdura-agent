"""Public Context cancellation ends the active native Inference exactly once."""

from __future__ import annotations

import pytest
from helpers.active_inference import admit_active_inference
from helpers.context_view import view_context
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from perdura.abi.context import ContextControlAction
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.control import CONTEXT_CONTROLLED, ContextControlled
from perdura.kernel.context.inference_admission import (
    INFERENCE_TERMINATED,
    InferenceTerminated,
)
from perdura.primitive.identities import ContextId, LogPosition

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.no_dashboard_release_input,
]


async def _cancel_context(
    opened: NativeExternalRuns, context_id: ContextId, *, key: str
) -> dict[str, object]:
    state = await view_context(opened.contexts, context_id)
    response = await opened.client.post(
        f"/api/v1/contexts/{context_id}:cancel",
        headers={"Idempotency-Key": key},
        json={"expected_revision": state.record.control_revision},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _terminations(opened: NativeExternalRuns, context_id: ContextId):
    return await opened.contexts.read_by_name(
        context_id, INFERENCE_TERMINATED, after=LogPosition(0), limit=10
    )


async def test_public_cancel_records_one_idempotent_inference_cancellation(
    tmp_path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        context_id, admission = await admit_active_inference(
            opened, key="queued-inference-cancel-intent"
        )
        inference_id = admission.origin.operation_id
        before = await view_context(opened.contexts, context_id)
        body = {"expected_revision": before.record.control_revision}
        response = await opened.client.post(
            f"/api/v1/contexts/{context_id}:cancel",
            headers={"Idempotency-Key": "queued-context-cancel-intent"},
            json=body,
        )
        assert response.status_code == 200, response.text
        committed = await view_context(opened.contexts, context_id)
        replay = await opened.client.post(
            f"/api/v1/contexts/{context_id}:cancel",
            headers={"Idempotency-Key": "queued-context-cancel-intent"},
            json=body,
        )
        assert replay.status_code == 200, replay.text
        assert replay.json() == response.json()
        assert await view_context(opened.contexts, context_id) == committed

        controls = await opened.contexts.read_by_name(
            context_id, CONTEXT_CONTROLLED, after=LogPosition(0), limit=10
        )
        assert len(controls) == 1
        control = controls[0][2].data
        assert isinstance(control, ContextControlled)
        assert control.action is ContextControlAction.CANCEL
        assert control.inference_id == inference_id
        assert control.execution_id is None

        (termination,) = await _terminations(opened, context_id)
        assert isinstance(termination[2].data, InferenceTerminated)
        assert termination[2].data.inference_id == inference_id
        assert termination[2].data.phase is InferencePhase.CANCELLED
        assert committed.active_inference is None


async def test_public_cancel_does_not_change_an_ended_inference(tmp_path) -> None:
    async with native_external_runs(tmp_path) as opened:
        context_id, _ = await admit_active_inference(opened, key="ended-before-cancel")
        await _cancel_context(opened, context_id, key="first-cancel")
        ended = await view_context(opened.contexts, context_id)
        assert ended.active_inference is None

        await _cancel_context(opened, context_id, key="cancel-after-the-end")
        after = await view_context(opened.contexts, context_id)
        assert after.code_runs == ended.code_runs
        assert after.record.control_action is ContextControlAction.CANCEL
        assert after.record.control_execution_id is None
        assert after.record.control_revision == ended.record.control_revision + 1
        assert len(await _terminations(opened, context_id)) == 1
