"""Try again retries a failed model request without anyone writing a message.

The scripted provider refuses the first request as overloaded, with retries
off, so the Context's work fails on its model request. Try again through the
Dashboard starts new work on the same conversation: the provider receives the
same original input again, the work completes,
and no Channel holds a message it did not hold before. Work that did not fail,
a stale control revision and a failed WorkItem already reported by the Agent are refused.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    ProviderRefusal,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.execution.run_owned_operations import WorkCancellationOutcome
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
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
_DONE = execute_python_turn("Done.", "True")
_REPORTS_FAILURE = execute_python_turn(
    "The folder is not there.",
    "item = await work.create('Export the folder', done_when='The export is ready')\n"
    "await item.start()\n"
    "await item.cancel(result='failed', note='The export folder does not exist')",
)


async def _create(host: LaneHost, key: str) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Summarise the exports",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    return str(created.unwrap().context_id)


async def _conversation(host: LaneHost, context_id: str) -> list[object]:
    channels = await host.http.get(f"/ui-api/v1/contexts/{context_id}/channels")
    assert channels.status_code == 200, channels.text
    pages = []
    for channel in channels.json():
        page = await host.http.get(
            f"/ui-api/v1/contexts/{context_id}/channels/{channel['channel_id']}/messages"
        )
        assert page.status_code == 200, page.text
        pages.append(page.json()["messages"])
    return pages


async def _revision(host: LaneHost, context_id: str) -> int:
    state = await host.http.get(f"/ui-api/v1/contexts/{context_id}/state")
    assert state.status_code == 200, state.text
    return int(state.json()["control_revision"])


async def _retry(host: LaneHost, context_id: str, key: str, revision: int) -> int:
    retried = await host.http.post(
        f"/ui-api/v1/contexts/{context_id}:retry",
        json={"expected_revision": revision},
        headers={"Idempotency-Key": key},
    )
    return retried.status_code


def _messages(payload: object) -> list[object]:
    assert isinstance(payload, dict)
    messages = payload.get("input", payload.get("messages"))
    assert isinstance(messages, list)
    return list[object](messages)


async def test_try_again_retries_the_failed_request_without_a_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_OVERLOADED, _DONE, "Done.", _REPORTS_FAILURE, "The export is unavailable."),
    ) as inference:
        await set_instance_settings(
            store_root, ("--retry", json.dumps({"max_attempts": 1}))
        )
        async with open_lane_host(store_root) as host:
            server = host_server_state(host.app)
            context_id = await _create(host, "try-again-retries")
            failed = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda snapshot: bool(snapshot.code_runs.admissions)
                and snapshot.code_runs.admissions[-1].lifecycle is not None
                and snapshot.code_runs.admissions[-1].lifecycle.phase
                is InferencePhase.FAILED,
                what="the model request to fail the work",
            )
            progress = await host.http.get(f"/ui-api/v1/contexts/{context_id}/progress")
            assert progress.status_code == 200, progress.text
            assert progress.json()["inferences"][0]["failure_cause"] == (
                "model_request_failed"
            )
            (failed_admission,) = failed.code_runs.admissions
            assert failed_admission.lifecycle is not None
            assert failed_admission.lifecycle.failure is not None
            (failed_turn,) = failed.code_runs.turns
            assert failed_turn.inference_id == failed_admission.origin.operation_id
            assert failed_turn.finish_reason == "error"
            assert failed_turn.code_run_id is None
            assert not failed.runs
            assert not failed.code_runs.records
            before = await _conversation(host, context_id)
            revision = await _revision(host, context_id)

            assert await _retry(host, context_id, "try-again", revision) == 200

            retried = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda snapshot: len(snapshot.code_runs.admissions) == 2
                and snapshot.code_runs.admissions[-1].lifecycle is not None
                and snapshot.code_runs.admissions[-1].lifecycle.phase
                is InferencePhase.SUCCEEDED,
                what="the retried work to complete",
            )
            assert await _conversation(host, context_id) == before
            original, replacement = retried.code_runs.admissions
            assert original == failed_admission
            assert replacement.origin.operation_id != original.origin.operation_id
            assert replacement.continued_from == original.origin.operation_id
            assert (
                replacement.origin.input_message_id == original.origin.input_message_id
            )
            assert replacement.request_message_id == retried.record.control_message_id
            assert retried.record.control_inference_id == original.origin.operation_id
            assert retried.record.control_execution_id is None
            assert retried.code_runs.turns[0] == failed_turn
            (code,) = retried.code_runs.records
            assert code.inference_id == replacement.origin.operation_id
            assert code.run_id is None
            assert replacement.origin.run_id is None
            (settlement,) = retried.code_runs.settled
            assert settlement.outcome is CodeRunOutcome.SUCCEEDED
            assert settlement.value_excerpt == "True"
            assert not retried.runs
            assert not retried.steps
            failed_request, retry_request = (
                _messages(payload) for payload in inference.received_payloads[:2]
            )

            def original_input(messages: list[object]) -> str:
                content = [
                    str(message["content"])
                    for message in messages
                    if isinstance(message, dict) and message.get("role") == "user"
                ]
                return "\n".join(content).split("[Input]\n", 1)[1].splitlines()[0]

            assert original_input(retry_request) == original_input(failed_request)
            assert str(original.origin.input_message_id) in original_input(
                retry_request
            )

            done_revision = await _revision(host, context_id)
            # A returned goal has nothing to try again; Perdura may already have
            # reclaimed the finished workspace, which refuses it too.
            assert await _retry(host, context_id, "try-done", done_revision) in {
                403,
                409,
            }

            reported = await _create(host, "try-again-reported")
            reported_state = await wait_for_context_state(
                server,
                context_id=reported,
                predicate=lambda snapshot: bool(snapshot.code_runs.admissions)
                and snapshot.code_runs.admissions[-1].lifecycle is not None
                and snapshot.code_runs.admissions[-1].lifecycle.phase
                is InferencePhase.SUCCEEDED,
                what="the Agent to report the failed WorkItem and finish inference",
            )
            (item,) = reported_state.work.items
            assert item.cancellation_outcome is WorkCancellationOutcome.FAILED
            reported_revision = await _revision(host, reported)
            assert (
                await _retry(host, reported, "try-stale", reported_revision + 1) == 409
            )
            assert (
                await _retry(host, reported, "try-reported", reported_revision) == 409
            )
            assert len(inference.received_payloads) == 5
