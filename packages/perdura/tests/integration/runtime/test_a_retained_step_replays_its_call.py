"""A retained Step's execute_python call reaches the Provider it ran under.

Drives a live multi-Step Task against the scripted chat-completions endpoint
and reads the exact request body the provider received for Step 4, while
Steps 0-3 are all retained turns (a-retained-step-replays-its-call, RTC-001,
RTC-002, RTC-004, RTC-005, RTC-008, RTC-009).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import (
    open_test_http_client,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.queued_inference import (
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
)
from perdura.contracts.dashboard.steps import (
    DashboardPromptRole,
)
from perdura.sdk import (
    Client,
    ContextCompletionReport,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

_STEP_TWO_CODE = (
    "balance = {'user_id': 'user_123', 'account_type': 'checking'}\n"
    "print(balance['user_id'])"
)

_PROGRAMS: tuple[ScriptedTurn, ...] = (
    execute_python_turn("Reading the first value.", """print('step-0-out')"""),
    execute_python_turn("Reading the second value.", """print('step-1-out')"""),
    execute_python_turn("Looking up the balance.", _STEP_TWO_CODE),
    # Silent: no stdout, no show, completed.
    execute_python_turn("Keeping the balance.", """kept = balance"""),
    execute_python_turn("Returning.", """return {"done": True}"""),
)


class _RecordingInferenceServer(QueuedInferenceServer):
    """The scripted endpoint, keeping every Agent-turn request body it served."""

    def __init__(self, responses: tuple[ScriptedTurn, ...]) -> None:
        super().__init__(responses)
        self.payloads: list[dict[str, object]] = []

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        payload = request.payload
        if not isinstance(payload, dict):
            raise AssertionError(f"request body is not an object: {payload!r}")
        self.payloads.append({str(key): value for key, value in payload.items()})
        return None


async def _run(client: Client, task: str) -> ContextCompletionReport:
    result = await client.contexts.create(
        ContextCreateRequest(
            goal=task, spec=ContextCreateSpec(model_id="fake-model", mcp_servers=())
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result, Success), result
    completed = await wait_for_context_completion(
        client, ContextId(result.unwrap().context_id)
    )
    assert isinstance(completed, Success), completed
    return completed.unwrap()


async def _mailbox_names(
    store_root: Path, run: ContextCompletionReport, step_index: int
) -> list[str]:
    steps = await read_test_context_steps(store_root, ContextId(run.context_id))
    step = next(step for step in steps if step.step_seq == step_index)
    context = await read_test_context_step_context(
        store_root, ContextId(run.context_id), step.step_id
    )
    return [str(item.message.meta.name) for item in context.mailbox_items or ()]


def _messages(payload: dict[str, object]) -> list[dict[str, object]]:
    raw = payload["messages"]
    assert isinstance(raw, list)
    return [
        {str(key): value for key, value in message.items()}
        for message in raw
        if isinstance(message, dict)
    ]


def _only_call(message: dict[str, object]) -> dict[str, object]:
    calls = message["tool_calls"]
    assert isinstance(calls, list) and len(calls) == 1
    call = calls[0]
    assert isinstance(call, dict)
    return {str(key): value for key, value in call.items()}


def _call_code(message: dict[str, object]) -> str:
    function = _only_call(message)["function"]
    assert isinstance(function, dict)
    arguments = function["arguments"]
    assert isinstance(arguments, str)
    code = json.loads(arguments)["code"]
    assert isinstance(code, str)
    return code


@pytest.mark.anyio
async def test_step_four_request_carries_step_two_code_before_its_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    with _RecordingInferenceServer(_PROGRAMS) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        async with open_test_http_client(store_root) as client:
            run = await _run(client, "five steps whose code the model re-reads")
            assert run.execution_error is None, run.error
            assert inference.request_count == len(_PROGRAMS)
            steps = await read_test_context_steps(store_root, ContextId(run.context_id))
            context = await read_test_context_step_context(
                store_root,
                ContextId(run.context_id),
                steps[4].step_id,
            )
            step_three_mailbox = await _mailbox_names(store_root, run, 3)

            step_four = _messages(inference.payloads[4])
            # Steps 0-3 are retained; each replays its call and that call's result,
            # and every observation moved into a result leaves its user message.
            assert [message["role"] for message in step_four] == [
                "system",
                *("user", "assistant", "tool") * 4,
                "user",
            ]
            call_position = 8
            assert _call_code(step_four[call_position]) == _STEP_TWO_CODE
            result = step_four[call_position + 1]
            assert result["tool_call_id"] == _only_call(step_four[call_position])["id"]
            # RTC-010: Step 2's result is its report -- outcome, then its stdout.
            assert result["content"] == (
                "[Result] Step=2\noutcome: completed\n\n[stdout]\nuser_123\n"
            )
            # RTC-012: the silent Step 3 still states its outcome, and its result is
            # the message right before the current user message.
            assert step_four[-2]["tool_call_id"] == _only_call(step_four[-3])["id"]
            assert step_four[-2]["content"] == "[Result] Step=3\noutcome: completed"

            # Full Context re-renders the recorded Step with the calls it replayed.
            assert [message.role for message in context.full_context] == [
                DashboardPromptRole(message["role"]) for message in step_four
            ]
            replayed = context.full_context[call_position].tool_calls
            assert [(call.name, call.code) for call in replayed] == [
                ("execute_python", _STEP_TWO_CODE)
            ]
            assert (
                context.full_context[call_position + 1].tool_call_id
                == replayed[0].call_id
            )
            # RTC-011: Step 2's report reached Step 3 as its call's result, so Step 3's
            # Mailbox holds only what the call did not produce: here, nothing.
            assert step_three_mailbox == []


pytestmark = pytest.mark.contract_family("runtime.mailbox")
