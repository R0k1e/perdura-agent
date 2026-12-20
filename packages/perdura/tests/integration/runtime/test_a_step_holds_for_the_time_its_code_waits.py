"""A Step holds for the time its code waits, and a refused wait says why.

The Steps are Agent code run by a real Task in a real sandbox through the
public Run API. The observations are the Step records the store keeps, read
through the Dashboard Step routes, and the request the model receives after
the refused Step.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, wait_for_context_completion
from helpers.http_app import open_test_http_client, read_test_context_steps
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
    written_report_turn,
)
from perdura.contracts.dashboard.code_runs import DashboardCodeRunStatus
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SDKContextId
from returns.result import Success

# The duration under test: how long the first Step's code blocks.
_WAIT_SECONDS = 3

_WAIT_IN_CODE = execute_python_turn(
    "Blocking on an event that nothing sets.",
    f"""import threading
import time
started = time.monotonic()
threading.Event().wait({_WAIT_SECONDS})
report = {{"waited": time.monotonic() - started}}
""",
)

_SLEEP_IN_CODE = execute_python_turn(
    "Sleeping inside the Step.",
    f"""import time
time.sleep({_WAIT_SECONDS})
""",
)


def _tool_results(payload: object) -> list[str]:
    assert isinstance(payload, dict), payload
    messages = payload.get("messages")
    assert isinstance(messages, list), payload
    return [
        content if isinstance(content, str) else json.dumps(content)
        for message in messages
        if isinstance(message, dict) and message.get("role") == "tool"
        for content in (message.get("content"),)
    ]


@pytest.mark.anyio
async def test_a_step_holds_while_its_code_blocks_and_a_refused_sleep_is_stated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_WAIT_IN_CODE, _SLEEP_IN_CODE, written_report_turn()),
    ) as inference:
        async with open_test_http_client(store_root) as client:
            created_result = await client.contexts.create(
                ContextCreateRequest(
                    instructions="wait inside a Step",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("run:a-step-holds-while-it-waits"),
            )
            assert isinstance(created_result, Success), created_result
            result = await wait_for_context_completion(
                client, SDKContextId(created_result.unwrap().context_id)
            )

            assert isinstance(result, Success), result
            run = result.unwrap()
            assert run.status is RunOutcomeStatus.RETURNED, run.error

            steps = await read_test_context_steps(store_root, ContextId(run.context_id))

        assert [step.status for step in steps] == [
            DashboardCodeRunStatus.SUCCEEDED,
            DashboardCodeRunStatus.FAILED,
            DashboardCodeRunStatus.SUCCEEDED,
        ]

        waited, refused, _ = steps
        assert waited.code_run.settled_at is not None
        assert (
            waited.code_run.settled_at - waited.code_run.submitted_at >= _WAIT_SECONDS
        )
        assert waited.code_run.execution_ms is not None
        assert waited.code_run.execution_ms >= _WAIT_SECONDS * 1000

        # The refused Step ends at the sleep, and both its record and the
        # model's next request name the member that was refused.
        assert refused.error is not None
        assert "time.sleep" in refused.error
        assert refused.code_run.execution_ms is not None
        assert refused.code_run.execution_ms < _WAIT_SECONDS * 1000
        after_refusal = _tool_results(inference.received_payloads[2])
        assert any("time.sleep" in result for result in after_refusal), after_refusal


pytestmark = pytest.mark.contract_family("runtime.sandbox")
