"""A model request that is interrupted keeps the provider calls it made.

Each test drives a native Host with a scripted provider, interrupts a request
through a public control, and reads the usage an operator sees.
"""

from __future__ import annotations

import json
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from anyio import to_thread
from helpers.conversation_runs import (
    answered,
    permitted_workspace_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    CutAfterUsageTurn,
    QueuedInferenceServer,
    ScriptedTurn,
    write_scripted_models,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.usage_outputs import PricedModel, cli_usage_outputs
from perdura.abi.observability import UsageTotalsView, UsageView
from perdura.infra.runtime.inference.reliability import SingleCallInferenceService
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.no_dashboard_release_input,
]

# The provider measured this call and then broke off, so it is retried.
_CUT = CutAfterUsageTurn(input_tokens=100, output_tokens=7)


class _Observed(BaseModel):
    model_config = ConfigDict(extra="ignore")

    usage: UsageTotalsView


class _Exported(BaseModel):
    model_config = ConfigDict(extra="ignore")

    request_count: int


class _HeldServer(QueuedInferenceServer):
    """Holds the request that takes the given turn of the script until released."""

    def __init__(self, responses: Sequence[ScriptedTurn], *, held: int) -> None:
        super().__init__(responses)
        self.holding = threading.Event()
        self._released = threading.Event()
        self._until_held = held

    def _select_response(self) -> ScriptedTurn:
        self._until_held -= 1
        if self._until_held == 0:
            self.holding.set()
            self._released.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        return super()._select_response()

    def release(self) -> None:
        self._released.set()

    async def wait_until_holding(self) -> None:
        held = await to_thread.run_sync(
            self.holding.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert held


@asynccontextmanager
async def _held_inference(
    root: Path, responses: Sequence[ScriptedTurn], *, held: int, wait: float = 0.0
) -> AsyncIterator[_HeldServer]:
    await set_instance_settings(
        root,
        (
            "--retry",
            json.dumps({"max_attempts": 5, "wait_min": wait, "wait_max": wait}),
        ),
    )
    inference = _HeldServer(responses, held=held)
    with inference:
        await write_scripted_models(root, inference.port, (PricedModel(),))
        try:
            yield inference
        finally:
            inference.release()


async def _control(host: LaneHost, context_id: str, action: str) -> None:
    path = f"/ui-api/v1/contexts/{context_id}"
    state = await host.http.get(f"{path}/state")
    assert state.status_code == 200, state.text
    controlled = await host.http.post(
        f"{path}:{action}",
        json={"expected_revision": state.json()["control_revision"]},
        headers=headers(f"{action}-request", f"{action}-request"),
    )
    assert controlled.status_code == 200, controlled.text


async def _ended(
    host: LaneHost, context_id: str, message: str, *phases: InferencePhase
) -> ContextState:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda snapshot: answered(snapshot, message)
        and tuple(
            admission.lifecycle.phase
            for admission in snapshot.code_runs.admissions
            if admission.lifecycle is not None
        )
        == phases,
        what="the interrupted request to end",
    )


async def _usage(host: LaneHost, context_id: str) -> UsageTotalsView:
    response = await host.http.get(f"/ui-api/v1/contexts/{context_id}/observability")
    assert response.status_code == 200, response.text
    return _Observed.model_validate(response.json()).usage


def _reasons(usage: UsageTotalsView) -> dict[str, int]:
    return {str(row.reason): row.call_count for row in usage.failed_calls.by_reason}


@pytest.mark.parametrize(
    ("action", "phase"),
    [("cancel", InferencePhase.CANCELLED), ("pause", InferencePhase.PAUSED)],
)
async def test_a_controlled_request_keeps_its_calls_and_counts_the_one_in_flight(
    tmp_path: Path,
    action: str,
    phase: InferencePhase,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "instance"
    root.mkdir()
    async with _held_inference(root, (_CUT, "Too late."), held=2) as inference:
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            message = await post_directed_message(host, context_id, "Greet me")
            await inference.wait_until_holding()
            await _control(host, context_id, action)
            state = await _ended(host, context_id, message, phase)
            usage = await _usage(host, context_id)
            assert len(inference.received_payloads) == 2
    offline = await cli_usage_outputs(root, context_id, capsys)

    assert usage.model_call_count == 2
    assert usage.failed_calls.call_count == 2
    assert usage.failed_calls.unmeasured_call_count == 1
    assert (usage.input_tokens, usage.output_tokens) == (100, 7)
    assert _reasons(usage)["interrupted"] == 1
    # The calls belong to the fact that ended the inference, not to a later one.
    (admission,) = state.code_runs.admissions
    (turn,) = state.code_runs.turns
    assert admission.lifecycle is not None
    assert turn.completed_at == admission.lifecycle.settled_at
    # The Host's stop after it, and the readers without a Host, add nothing.
    exported = _Exported.model_validate(offline["cli_export"])
    assert exported.request_count == 2
    observed = UsageView.model_validate(offline["cli_context"]).summary
    assert observed.model_call_count == 2
    assert observed.measured_cost.total_cost == pytest.approx(0.114)


async def test_a_request_cancelled_while_it_waits_to_retry_keeps_its_ended_call(
    tmp_path: Path,
) -> None:
    async with _held_inference(tmp_path, (_CUT, "Never asked."), held=2, wait=250.0):
        async with open_lane_host(tmp_path) as host:
            context_id = await personal_context_id(host)
            message = await post_directed_message(host, context_id, "Greet me")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not await _waits_to_retry(host, context_id):
                    await anyio.sleep(0.02)
            await _control(host, context_id, "cancel")
            await _ended(host, context_id, message, InferencePhase.CANCELLED)
            usage = await _usage(host, context_id)

    assert usage.model_call_count == 1
    assert usage.failed_calls.call_count == 1
    assert usage.failed_calls.unmeasured_call_count == 0
    assert (usage.input_tokens, usage.output_tokens) == (100, 7)
    assert "interrupted" not in _reasons(usage)


async def _waits_to_retry(host: LaneHost, context_id: str) -> bool:
    progress = await host.http.get(f"/ui-api/v1/contexts/{context_id}/progress")
    assert progress.status_code == 200, progress.text
    return progress.json()["provider_retry"] is not None


async def test_a_resumed_request_adds_its_calls_to_those_of_the_paused_one(
    tmp_path: Path,
) -> None:
    async with _held_inference(
        tmp_path, (_CUT, "Too late.", "Hello."), held=2
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context_id = await personal_context_id(host)
            message = await post_directed_message(host, context_id, "Greet me")
            await inference.wait_until_holding()
            await _control(host, context_id, "pause")
            await _ended(host, context_id, message, InferencePhase.PAUSED)
            inference.release()
            await _control(host, context_id, "resume")
            await _ended(
                host,
                context_id,
                message,
                InferencePhase.PAUSED,
                InferencePhase.SUCCEEDED,
            )
            usage = await _usage(host, context_id)
            assert len(inference.received_payloads) == 3

    assert usage.model_call_count == 3
    assert usage.failed_calls.call_count == 2
    assert (usage.input_tokens, usage.output_tokens) == (110, 12)


async def test_new_instructions_keep_the_calls_of_the_request_they_replace(
    tmp_path: Path,
) -> None:
    async with _held_inference(
        tmp_path, (_CUT, "Too late.", "Hello."), held=2
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context_id = await permitted_workspace_context(host)
            await post_directed_message(host, context_id, "Greet me")
            await inference.wait_until_holding()
            path = f"/ui-api/v1/contexts/{context_id}"
            detail = await host.http.get(path)
            assert detail.status_code == 200, detail.text
            changed = await host.http.patch(
                path,
                json={
                    "expected_revision": detail.json()["revision"],
                    "instructions": "Greet in one word.",
                },
                headers=headers("new-instructions", "new-instructions"),
            )
            assert changed.status_code == 200, changed.text
            inference.release()
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: len(snapshot.code_runs.admissions) > 1
                and snapshot.code_runs.active_inference() is None,
                what="the work under the new instructions to end",
            )
            usage = await _usage(host, context_id)

    replaced = state.code_runs.admissions[0]
    assert replaced.lifecycle is not None
    assert replaced.lifecycle.phase is InferencePhase.CANCELLED
    assert usage.failed_calls.call_count == 2
    assert usage.failed_calls.unmeasured_call_count == 1
    assert usage.failed_calls.input_tokens == 100


async def test_a_request_the_runtime_fails_after_its_answer_keeps_its_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error no provider reported ends the inference, and its calls were made."""

    complete: Callable[..., Awaitable[object]] = SingleCallInferenceService.complete

    async def lose_the_answer(
        self: SingleCallInferenceService, *args: object, **kwargs: object
    ) -> object:
        await complete(self, *args, **kwargs)
        raise LookupError("the runtime lost the answer")

    monkeypatch.setattr(SingleCallInferenceService, "complete", lose_the_answer)
    async with _held_inference(tmp_path, (_CUT, "Lost."), held=3):
        async with open_lane_host(tmp_path) as host:
            context_id = await personal_context_id(host)
            message = await post_directed_message(host, context_id, "Greet me")
            await _ended(host, context_id, message, InferencePhase.FAILED)
            usage = await _usage(host, context_id)

    assert usage.model_call_count == 2
    assert usage.failed_calls.call_count == 2
    assert usage.failed_calls.unmeasured_call_count == 0
    assert (usage.input_tokens, usage.output_tokens) == (110, 12)
    assert _reasons(usage)["interrupted"] == 1


async def test_a_host_stop_counts_the_call_in_flight(tmp_path: Path) -> None:
    async with _held_inference(
        tmp_path, (_CUT, "Too late.", "Hello."), held=2
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context_id = await personal_context_id(host)
            message = await post_directed_message(host, context_id, "Greet me")
            await inference.wait_until_holding()
        inference.release()
        async with open_lane_host(tmp_path) as host:
            await host_server_state(host.app).services.runtime.snapshot(
                ContextId(context_id)
            )
            await _ended(host, context_id, message, InferencePhase.SUCCEEDED)
            usage = await _usage(host, context_id)
            assert len(inference.received_payloads) == 3

    assert usage.model_call_count == 3
    assert usage.failed_calls.call_count == 2
    assert usage.failed_calls.unmeasured_call_count == 1
    assert (usage.input_tokens, usage.output_tokens) == (110, 12)
