"""A failed public inference says why it failed.

Each inference goes through the public HTTP plane with the real sandbox. A
provider fault fails the inference with the provider's reason; the
no-progress limit the configuration declares leaves the model only a reply.
Each keeps a Host of its own.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    wait_for_context_completion,
)
from helpers.http_app import (
    open_test_http_client,
    read_test_context_state,
)
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
)
from helpers.sandbox_killing_inference import write_runtime_overlay
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SDKContextIdentity
from returns.result import Success

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.xdist_group("a-failed-run-names-who-failed-it"),
]

_SAME_FAILING_CODE = execute_python_turn(
    "Reading a file that is not there.",
    """raise LookupError("the same lookup fails every time")""",
)

_PROVIDER_REJECTS_THE_REQUEST = 401


async def _execute(client: Client, task: str) -> RunOutcome:
    result_created = await client.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result_created, Success), result_created
    result = await wait_for_context_completion(
        client, SDKContextIdentity(result_created.unwrap().context_id)
    )
    assert isinstance(result, Success), result
    return result.unwrap()


@pytest.mark.anyio
async def test_a_runtime_fault_reports_infra_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHO-006: the provider refused the request and the inference failed with
    the provider's reason; the Agent never ran a line and no limit was
    reached."""

    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, (_PROVIDER_REJECTS_THE_REQUEST,)
    ):
        async with open_test_http_client(store_root) as client:
            result = await _execute(
                client, "work through a provider that rejects the request"
            )
            state = await read_test_context_state(
                store_root, ContextId(result.context_id)
            )
    assert result.status is RunOutcomeStatus.FAILED, result
    assert result.error is not None
    assert "authentication_failed" in result.error, result.error
    assert state.code_runs.records == ()


@pytest.mark.anyio
async def test_the_consecutive_failure_ceiling_reports_limit_killed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHO-004: the Agent's code failed the same way, observing nothing new,
    until the declared no-progress limit stopped the model being woken; the
    Agent claimed nothing and nothing broke."""

    store_root = tmp_path / "instance"
    write_runtime_overlay(
        store_root, {"execution": {"max_code_runs_without_progress": 3}}
    )
    async with scripted_inference(
        store_root,
        monkeypatch,
        (*(_SAME_FAILING_CODE,) * 4, "The lookup keeps failing the same way."),
    ) as inference:
        async with open_test_http_client(store_root) as client:
            result = await _execute(client, "repeat one failing lookup")
            state = await read_test_context_state(
                store_root, ContextId(result.context_id)
            )

    settled = [
        state.code_runs.settlement(record.code_run_id)
        for record in state.code_runs.records
    ]
    assert [None if item is None else item.outcome for item in settled] == [
        CodeRunOutcome.FAILED
    ] * 4, settled
    # The first failure is new; the third repeat reaches the limit, and the
    # model is asked once more with no code tool, so it can only reply.
    assert [
        None if item is None or item.progress is None else item.progress.streak
        for item in settled
    ] == [0, 1, 2, 3], settled
    assert [None if item is None else item.progress_limited for item in settled] == [
        False,
        False,
        False,
        True,
    ], settled
    assert inference.request_count == 5
    assert [bool(payload.get("tools")) for payload in inference.received_payloads] == [
        True,
        True,
        True,
        True,
        False,
    ]
    assert result.after_failed_program().status is RunOutcomeStatus.RETURNED, result
