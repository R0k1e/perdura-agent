"""A waiting goal result read ends when nothing will run for the goal.

Each Task goes through the Public SDK with the real Job and a scripted
provider. When the provider refuses with a status no retry can change, the
execution fails finally and records the goal failed: the waiting result read
answers at once with that failure, the cause the completion report carries. When the provider fails one
request with a retryable status, the retry runs inside the execution, so the
wait goes on and answers the value the Task then returns.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_result
from helpers.http_app import open_test_http_client
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    ProviderRefusal,
    execute_python_turn,
    scripted_inference,
)
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalErrorCode,
    ContextGoalStatus,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.execution"),
]

_UNAUTHORIZED = 401
_OVERLOADED = ProviderRefusal(
    status=503,
    body={"error": {"message": "The model is overloaded.", "type": "overloaded"}},
)
_RETURNS = execute_python_turn("Returning the count.", """return {"count": 3}""")


async def _create(client: Client, task: str) -> ContextId:
    created = await client.contexts.create(
        ContextCreateRequest(
            goal=task, spec=ContextCreateSpec(model_id="fake-model", mcp_servers=())
        ),
        idempotency_key=IdempotencyKey(f"result-wait:{task}"),
    )
    assert isinstance(created, Success), created
    return ContextId(created.unwrap().context_id)


async def test_a_failure_no_retry_can_change_ends_the_wait_with_its_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, (_UNAUTHORIZED,)):
        async with open_test_http_client(store_root) as client:
            context_id = await _create(client, "count the open issues")
            waited = await wait_for_context_result(client, context_id)
            completion = await client.contexts.completion(context_id)

    assert isinstance(waited, Success), waited
    assert isinstance(completion, Success), completion
    result = waited.unwrap()
    # A failure no retry can change is final: it records the goal failed.
    assert result.status is ContextGoalStatus.FAILED, result
    assert result.output is None
    assert result.error is not None
    assert result.error.code is ContextGoalErrorCode.INFRA_FAILURE
    stated = completion.unwrap().execution_error
    assert stated is not None
    assert (result.error.code, result.error.message) == (stated.code, stated.message)


async def test_a_retried_failure_keeps_the_wait_until_the_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, (_OVERLOADED, _RETURNS)
    ) as inference:
        await set_instance_settings(
            store_root,
            (
                "--retry",
                json.dumps(
                    {
                        "max_attempts": 2,
                        "wait_min": 0.01,
                        "wait_max": 0.01,
                        "wait_multiplier": 0.01,
                    }
                ),
            ),
        )
        async with open_test_http_client(store_root) as client:
            context_id = await _create(client, "count the closed issues")
            waited = await wait_for_context_result(client, context_id)
        assert inference.request_count == 2

    assert isinstance(waited, Success), waited
    result = waited.unwrap()
    assert result.status is ContextGoalStatus.RETURNED, result
    assert result.output == {"count": 3}
    assert result.error is None
