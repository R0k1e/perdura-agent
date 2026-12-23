"""A reply carrying several native calls runs its first call, and only that one.

A route that ignores `tool_choice` and `parallel_tool_calls=false` answers a
multi-part first turn with several distinct calls, the shape the m1 capture
recorded (list the workspace, read notes.md, read data.csv). The Step runs the
first; the later calls reach nothing the Agent reads
(ONE-CALL-010 and ONE-CALL-011).
"""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import RunOutcomeStatus
from helpers.http_app import (
    open_test_http_client,
    read_test_context_step_detail,
    read_test_context_steps,
)
from helpers.queued_inference import (
    SeveralCallsTurn,
    execute_python_turn,
    return_expression,
    scripted_inference,
    several_calls_call_id,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import execute_agent_program
from perdura.sdk import ContextId

pytestmark = pytest.mark.contract_family("runtime.sandbox")

_LIST_WORKSPACE = 'print("listing-of-the-workspace")'
_READ_NOTES = 'print("contents-of-notes-md")'
_READ_DATA = 'print("contents-of-data-csv")'
_M1_REPLY = SeveralCallsTurn(
    summary="Gathering the workspace, the notes and the data.",
    codes=(_LIST_WORKSPACE, _READ_NOTES, _READ_DATA),
)
_RETURN = execute_python_turn(
    "Returning after the first call ran.", return_expression('"done"')
)


def _calls_and_outputs(payload: object) -> tuple[list[str], list[str]]:
    """The call ids a request replays, and the ids its call results answer."""

    assert isinstance(payload, dict)
    calls: list[str] = []
    outputs: list[str] = []
    raw_input = payload.get("input")
    for item in raw_input if isinstance(raw_input, list) else ():
        if not isinstance(item, dict):
            continue
        if item.get("type") == "function_call":
            calls.append(str(item.get("call_id")))
        if item.get("type") == "function_call_output":
            outputs.append(str(item.get("call_id")))
    raw_messages = payload.get("messages")
    for message in raw_messages if isinstance(raw_messages, list) else ():
        if not isinstance(message, dict):
            continue
        raw_calls = message.get("tool_calls")
        for call in raw_calls if isinstance(raw_calls, list) else ():
            assert isinstance(call, dict)
            calls.append(str(call.get("id")))
        if message.get("role") == "tool":
            outputs.append(str(message.get("tool_call_id")))
    return calls, outputs


async def _first_step_code(store_root: Path, context_id: str) -> str:
    steps = await read_test_context_steps(store_root, ContextId(context_id))
    detail = await read_test_context_step_detail(
        store_root, ContextId(context_id), steps[0].step_id
    )
    assert detail.code is not None
    assert steps[0].output_tokens > 0
    return detail.code


@pytest.mark.anyio
async def test_a_responses_reply_with_three_calls_runs_the_first_and_shows_only_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_M1_REPLY, _RETURN),
        provider="responses",
        api_key_env="GLOBAL_API_KEY",  # pragma: allowlist secret
        model_name="gpt-5.4",
    ) as inference:
        async with open_test_http_client(store_root) as client:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                run = await execute_agent_program(client, "summarize the workspace")
            assert run.status is RunOutcomeStatus.RETURNED, run.error
            assert run.output == "done"
            assert inference.request_count == 3

            code = await _first_step_code(store_root, run.context_id)
            assert "listing-of-the-workspace" in code

            first_call = several_calls_call_id(1, 0)
            dropped = {
                several_calls_call_id(1, 1),
                several_calls_call_id(1, 2),
                "contents-of-notes-md",
                "contents-of-data-csv",
            }
            next_request = inference.received_payloads[1]
            calls, outputs = _calls_and_outputs(next_request)
            assert outputs == [first_call]
            request_text = json.dumps(next_request)
            leaked_from_dropped_calls = {
                token for token in dropped if token in request_text
            }
            assert leaked_from_dropped_calls == set()

    assert calls == [first_call]


@pytest.mark.anyio
async def test_a_call_surfaced_twice_in_the_stream_is_one_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            SeveralCallsTurn(
                summary="Listing the workspace.",
                codes=(_LIST_WORKSPACE,),
                repeat_first=True,
            ),
            _RETURN,
        ),
        provider="responses",
        api_key_env="GLOBAL_API_KEY",  # pragma: allowlist secret
        model_name="gpt-5.4",
    ) as inference:
        async with open_test_http_client(store_root) as client:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                run = await execute_agent_program(client, "list the workspace once")
            assert run.status is RunOutcomeStatus.RETURNED, run.error
            assert inference.request_count == 3
            calls, outputs = _calls_and_outputs(inference.received_payloads[1])
            assert outputs == calls

    assert calls == [several_calls_call_id(1, 0)]


@pytest.mark.anyio
async def test_a_chat_reply_with_two_calls_replays_only_its_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            SeveralCallsTurn(
                summary="Listing the workspace and reading the notes.",
                codes=(_LIST_WORKSPACE, _READ_NOTES),
            ),
            _RETURN,
        ),
        stream=False,
    ) as inference:
        async with open_test_http_client(store_root) as client:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                run = await execute_agent_program(client, "list and read")
            assert run.status is RunOutcomeStatus.RETURNED, run.error
            assert inference.request_count == 3

            code = await _first_step_code(store_root, run.context_id)
            assert "listing-of-the-workspace" in code
            calls, outputs = _calls_and_outputs(inference.received_payloads[1])
            assert outputs == calls

    assert calls == [several_calls_call_id(1, 0)]
