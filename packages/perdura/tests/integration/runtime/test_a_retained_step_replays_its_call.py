"""An earlier code call of an inference reaches the Provider with its result.

Drives a live native inference of several CodeRuns against the scripted
chat-completions endpoint and reads the exact request body the provider
received for the fifth turn: each earlier call is replayed with the code it
ran, followed by its result (a-retained-step-replays-its-call).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.queued_inference import (
    ScriptedTurn,
    execute_python_turn,
    return_expression,
)
from helpers.recorded_run import run_and_record

_STEP_TWO_CODE = (
    "balance = {'user_id': 'user_123', 'account_type': 'checking'}\n"
    "print(balance['user_id'])"
)

_PROGRAMS: tuple[ScriptedTurn, ...] = (
    execute_python_turn("Reading the first value.", """print('step-0-out')"""),
    execute_python_turn("Reading the second value.", """print('step-1-out')"""),
    execute_python_turn("Looking up the balance.", _STEP_TWO_CODE),
    # Silent: no output and no value.
    execute_python_turn("Keeping the balance.", """kept = balance"""),
    execute_python_turn("Returning.", return_expression('{"done": True}')),
)


def _messages(payload: object) -> list[dict[str, object]]:
    assert isinstance(payload, dict)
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


def _result(message: dict[str, object]) -> dict[str, object]:
    content = message["content"]
    assert isinstance(content, str)
    body = json.loads(content)
    assert isinstance(body, dict)
    return body


@pytest.mark.anyio
async def test_the_fifth_request_carries_each_earlier_call_before_its_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        _PROGRAMS,
        task="five code calls whose code the model re-reads",
    )
    assert recorded.result.error is None, recorded.result.error
    assert recorded.result.output == {"done": True}
    # The scripted server answers the last CodeRun's result itself.
    assert recorded.inference.request_count == len(_PROGRAMS) + 1

    fifth = _messages(recorded.inference.received_payloads[4])
    replayed = [
        index for index, message in enumerate(fifth) if message.get("tool_calls")
    ]
    assert len(replayed) == 4
    settled = recorded.state.code_runs.settled[:4]
    for index, program, settlement in zip(
        replayed, _PROGRAMS[:4], settled, strict=True
    ):
        call, result = fifth[index], fifth[index + 1]
        assert _call_code(call) == program.code
        # Each call's result follows it, answering that call.
        assert result["role"] == "tool"
        assert result["tool_call_id"] == _only_call(call)["id"]
        assert _result(result)["code_run_id"] == str(settlement.claim.code_run_id)
    lookup = fifth[replayed[2] + 1]
    assert _result(lookup)["outcome"] == "succeeded"
    assert "user_123" in json.dumps(_result(lookup))
    # The silent call still states its outcome, and its result is the last
    # message of the request.
    assert fifth[-1] is fifth[replayed[3] + 1]
    assert _result(fifth[-1])["outcome"] == "succeeded"


pytestmark = pytest.mark.contract_family("runtime.mailbox")
