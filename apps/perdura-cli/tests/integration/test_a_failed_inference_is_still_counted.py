"""Trajectory usage counts billed corrections and exhausted provider retries.

An empty completion is corrected inside its Step and still reports ten input
and five output tokens. A later transport failure retains that billed call
and both failed provider attempts in the same exported completion.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from zipfile import ZipFile

import anyio
import httpx
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import create_test_http_app, open_test_http_client
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.cli.composition.trajectory import run_trajectory_export
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.sdk import (
    Client,
    ContextCompletionReport,
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextExecutionStatus,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = pytest.mark.contract_family("cli.public")

_EMPTY = ""

_RETURN_PROGRAM = execute_python_turn(
    "Returning once the provider answered.",
    """return {"answered": True}""",
)


async def _allow_two_attempts_without_waiting(store_root: Path) -> None:
    """Persist a two-attempt retry budget with no backoff before the run opens.

    `RetryConfig` is message-owned instance state, so it is patched through
    the settings surface by a short-lived app, as
    `test_unified_inference_deadline._patch_retry_settings` does.
    """
    app = create_test_http_app(store_root)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            base_url="http://perdura.test",
            transport=httpx.ASGITransport(app=app),
            headers={"Authorization": f"Bearer {InstanceApiToken(store_root).read()}"},
        ) as client:
            response = await client.patch(
                "/ui-api/v1/settings/instance",
                json={
                    "execution": {
                        "retry": {
                            "max_attempts": 2,
                            "wait_min": 0.01,
                            "wait_max": 0.01,
                            "wait_multiplier": 0.01,
                        }
                    }
                },
                headers={
                    "X-Request-ID": "failed-usage-retry-request",
                    "Idempotency-Key": "failed-usage-retry-key",
                },
            )
    assert response.status_code == 200, response.text


async def _run(
    client: Client, task: str
) -> tuple[ContextCreated, ContextCompletionReport]:
    created = await client.contexts.create(
        ContextCreateRequest(
            goal=task, spec=ContextCreateSpec(model_id="fake-model", mcp_servers=())
        ),
        idempotency_key=IdempotencyKey(f"context:{task}"),
    )
    assert isinstance(created, Success), created
    context = created.unwrap()
    result = await wait_for_context_completion(client, ContextId(context.context_id))
    assert isinstance(result, Success), result
    return context, result.unwrap()


async def _export(
    store_root: Path, context: ContextCreated, output: Path
) -> dict[str, bytes]:
    # The export is a synchronous CLI composition that runs its own event loop.
    exit_code = await anyio.to_thread.run_sync(
        functools.partial(
            run_trajectory_export,
            paths=build_instance_paths(
                repo_root=store_root.parent,
                instance_dir=store_root,
            ),
            context_id=str(context.context_id),
            output=output,
        )
    )
    assert exit_code == 0
    with ZipFile(output) as archive:
        return {
            name: archive.read(name)
            for name in (
                "canonical/usage.json",
                "canonical/completions.jsonl",
            )
        }


@pytest.mark.anyio
async def test_every_provider_call_a_task_made_is_in_its_usage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        # Run one corrects an empty completion inside one Step.
        # Run two bills the empty completion, then exhausts two 503 attempts.
        (_EMPTY, _RETURN_PROGRAM, _EMPTY, 503, 503),
    ) as inference:
        await _allow_two_attempts_without_waiting(store_root)
        async with open_test_http_client(store_root) as client:
            retried_context, retried = await _run(
                client, "answer after one empty completion"
            )
            failed_context, failed = await _run(
                client, "fail after a billed correction and two unavailable responses"
            )
        assert inference.request_count == 5

    assert retried.execution_status is ContextExecutionStatus.IDLE, (
        retried.execution_error
    )
    assert failed.execution_status is ContextExecutionStatus.FAILED

    retried_files = await _export(store_root, retried_context, tmp_path / "retried.zip")
    retried_usage = json.loads(retried_files["canonical/usage.json"])
    assert retried_usage["input_tokens"] == 20
    assert retried_usage["output_tokens"] == 10
    assert retried_usage["request_count"] == 2
    assert retried_usage["step_count"] == 1

    failed_files = await _export(store_root, failed_context, tmp_path / "failed.zip")
    failed_usage = json.loads(failed_files["canonical/usage.json"])
    assert failed_usage["input_tokens"] == 10
    assert failed_usage["output_tokens"] == 5
    assert failed_usage["request_count"] == 3
    assert failed_usage["step_count"] == 1
    (failed_completion,) = [
        json.loads(line)
        for line in failed_files["canonical/completions.jsonl"].splitlines()
    ]
    assert failed_completion["response"] is None
    assert failed_completion["usage"]["input_tokens"] == 10
    assert [attempt["code"] for attempt in failed_completion["prior_attempts"]] == [
        "invalid_response",
        "unavailable",
    ]
