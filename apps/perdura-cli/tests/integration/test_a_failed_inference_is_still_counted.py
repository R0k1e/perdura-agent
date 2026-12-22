"""Trajectory usage counts billed corrections and exhausted provider retries.

A rejected model answer is corrected and still reports ten input and five
output tokens. Legacy correction occurs inside its Step; native correction
has a separate inference request record. A later transport failure retains
that billed call and both failed provider attempts in the export.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from zipfile import ZipFile

import anyio
import httpx
import pytest
from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    wait_for_context_completion,
)
from helpers.execution_path import native_execution
from helpers.http_app import create_test_http_app, open_test_http_client
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.cli.composition.trajectory import run_trajectory_export
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.sdk import (
    Client,
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = pytest.mark.contract_family("cli.public")

_EMPTY = ""
# A native model may finish without calling code. Use invalid Python to
# exercise an actually refused, billed answer that the model must correct.
_REJECTED = execute_python_turn("A malformed answer.", "answer = (1 + ")

_RETURN_PROGRAM = execute_python_turn(
    "Returning once the provider answered.",
    return_expression('{"answered": True}'),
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


async def _run(client: Client, task: str) -> tuple[ContextCreated, RunOutcome]:
    created = await client.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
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
                (
                    "canonical/inferences.jsonl"
                    if native_execution()
                    else "canonical/completions.jsonl"
                ),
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
        # Run one corrects a billed answer. Run two bills that same kind of
        # correction before exhausting two 503 attempts.
        (
            (_REJECTED, _RETURN_PROGRAM, _REJECTED, 503, 503)
            if native_execution()
            else (_EMPTY, _RETURN_PROGRAM, _EMPTY, 503, 503)
        ),
    ) as inference:
        await _allow_two_attempts_without_waiting(store_root)
        async with open_test_http_client(store_root) as client:
            retried_context, retried = await _run(
                client, "answer after one empty completion"
            )
            failed_context, failed = await _run(
                client, "fail after a billed correction and two unavailable responses"
            )
        assert inference.request_count == 5 + int(native_execution())

    assert retried.status is RunOutcomeStatus.RETURNED, retried.error
    assert failed.status is RunOutcomeStatus.FAILED

    retried_files = await _export(store_root, retried_context, tmp_path / "retried.zip")
    retried_usage = json.loads(retried_files["canonical/usage.json"])
    failed_files = await _export(store_root, failed_context, tmp_path / "failed.zip")
    failed_usage = json.loads(failed_files["canonical/usage.json"])
    if native_execution():
        assert retried_usage["input_tokens"] == 30
        assert retried_usage["output_tokens"] == 15
        assert retried_usage["request_count"] == 3
        assert retried_usage["step_count"] == 0
        assert retried_usage["code_run_count"] == 1
        retried_rows = [
            json.loads(line)
            for line in retried_files["canonical/inferences.jsonl"].splitlines()
        ]
        assert [row["outcome"] for row in retried_rows] == ["rejected", "code", "ended"]
        assert "SyntaxError" in str(retried_rows[0]["problem"])
        assert failed_usage["input_tokens"] == 10
        assert failed_usage["output_tokens"] == 5
        assert failed_usage["request_count"] == 3
        assert failed_usage["step_count"] == 0
        assert failed_usage["code_run_count"] == 0
        rejected, failed_request = [
            json.loads(line)
            for line in failed_files["canonical/inferences.jsonl"].splitlines()
        ]
        assert rejected["outcome"] == "rejected"
        assert "SyntaxError" in str(rejected["problem"])
        (billed,) = rejected["calls"]
        assert billed["code"] is None
        assert billed["usage"]["input_tokens"] == 10
        assert billed["usage"]["output_tokens"] == 5
        assert failed_request["outcome"] == "failed"
        assert failed_request["response"] is None
        assert [call["code"] for call in failed_request["calls"]] == ["unavailable"] * 2
        return

    assert retried_usage["input_tokens"] == 20
    assert retried_usage["output_tokens"] == 10
    assert retried_usage["request_count"] == 2
    assert retried_usage["step_count"] == 1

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
