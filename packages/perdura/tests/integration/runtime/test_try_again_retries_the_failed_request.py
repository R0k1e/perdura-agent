"""Try again retries a failed model request without anyone writing a message.

The scripted provider refuses the first request as overloaded, with retries
off, so the Context's work fails on its model request. Try again through the
Dashboard starts new work on the same conversation: the provider receives the
failed request again, followed only by what changed since, the work completes,
and no Channel holds a message it did not hold before. Work that did not fail,
a stale control revision and a failure the Agent reported itself are refused.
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
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.execution.models import StepTerminalKind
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
_DONE = execute_python_turn("Done.", "return True")
_REPORTS_FAILURE = execute_python_turn(
    "The folder is not there.", 'raise RunFailed("the export folder does not exist")'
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
        store_root, monkeypatch, (_OVERLOADED, _DONE, _REPORTS_FAILURE)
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
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[-1].phase is RunPhase.FAILED,
                what="the model request to fail the work",
            )
            progress = await host.http.get(f"/ui-api/v1/contexts/{context_id}/progress")
            assert progress.status_code == 200, progress.text
            assert progress.json()["runs"][0]["failure_cause"] == (
                "model_request_failed"
            )
            (failed_step,) = failed.steps
            assert failed_step.terminal is not None
            assert failed_step.terminal.kind is StepTerminalKind.ERROR
            before = await _conversation(host, context_id)
            revision = await _revision(host, context_id)

            assert await _retry(host, context_id, "try-again", revision) == 200

            retried = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda snapshot: len(snapshot.runs) == 2
                and snapshot.runs[-1].phase is RunPhase.SUCCEEDED,
                what="the retried work to complete",
            )
            assert await _conversation(host, context_id) == before
            # The failed Step stays as recorded; the retry is one new Step in
            # one new execution, which ran the code its request got back.
            assert [step.run_id for step in retried.steps] == [
                failed_step.run_id,
                retried.runs[-1].invocation.run_id,
            ]
            assert retried.steps[0].terminal == failed_step.terminal
            assert retried.steps[1].terminal is not None
            assert retried.steps[1].terminal.kind is StepTerminalKind.COMPLETED
            # The retry sent the failed request again, followed by one turn
            # stating what changed since: the new execution's state.
            failed_request, retry_request = (
                _messages(payload) for payload in inference.received_payloads[:2]
            )
            assert retry_request[: len(failed_request)] == failed_request
            assert len(retry_request) == len(failed_request) + 1

            done_revision = await _revision(host, context_id)
            # A returned goal has nothing to try again; Perdura may already have
            # reclaimed the finished workspace, which refuses it too.
            assert await _retry(host, context_id, "try-done", done_revision) in {
                403,
                409,
            }

            reported = await _create(host, "try-again-reported")
            await wait_for_context_state(
                server,
                context_id=reported,
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[-1].phase is RunPhase.FAILED,
                what="the Agent to report the failure",
            )
            reported_revision = await _revision(host, reported)
            assert (
                await _retry(host, reported, "try-stale", reported_revision + 1) == 409
            )
            assert (
                await _retry(host, reported, "try-reported", reported_revision) == 409
            )
            assert len(inference.received_payloads) == 3
