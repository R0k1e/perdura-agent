"""Native CodeRuns use the provider's first call and preserve valid answer shapes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    ExecutePythonTurn,
    SeveralCallsTurn,
    code_tool_turn,
    scripted_inference,
    several_calls_call_id,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.contracts.dashboard.code_runs import DashboardCodeRunDetailView
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_FIRST_CODE = 'print("listing-of-the-workspace")'
_LATER_CODES = ('print("contents-of-notes-md")', 'print("contents-of-data-csv")')
_MULTI_LINE = "The observation is in.\nIt has two fields.\nHere they are."
_QUOTED_LINE_BREAKS = (
    '{"text": "first line\nsecond line", "script": \'echo one\necho two\'}'
)


@pytest.fixture(autouse=True)
def native_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")


def _call_ids_and_results(
    payload: object,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Read what the provider actually received on either native transport."""

    assert isinstance(payload, dict)
    calls: list[str] = []
    results: list[tuple[str, str]] = []
    if isinstance(items := payload.get("input"), list):
        for item in items:
            if item.get("type") == "function_call":
                calls.append(str(item["call_id"]))
            if item.get("type") == "function_call_output":
                results.append((str(item["call_id"]), str(item["output"])))
    if isinstance(messages := payload.get("messages"), list):
        for message in messages:
            for call in message.get("tool_calls") or ():
                calls.append(str(call["id"]))
            if message.get("role") == "tool":
                results.append((str(message["tool_call_id"]), str(message["content"])))
    return calls, results


@pytest.mark.parametrize(
    ("provider", "stream", "count"),
    [("responses", None, 3), ("responses", None, 1), ("openai", False, 2)],
    ids=["responses-three", "responses-repeat", "chat-unstreamed"],
)
async def test_only_the_first_provider_call_runs_and_is_replayed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    stream: bool | None,
    count: int,
) -> None:
    repeat = count == 1
    codes = (_FIRST_CODE, *_LATER_CODES[: count - 1])
    answer = SeveralCallsTurn("Collect the observations.", codes, repeat_first=repeat)
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (answer, "Done."),
        provider=provider,
        model_name="gpt-5.4" if provider == "responses" else "fake-model",
        stream=stream,
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Collect the observations")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda _: True,
                what="the settled inference",
            )
            (settled,) = state.code_runs.settled
            response = await host.http.get(
                f"/ui-api/v1/contexts/{context}/code-runs/{settled.claim.code_run_id}"
            )
            assert response.status_code == 200, response.text
            detail = DashboardCodeRunDetailView.model_validate(response.json())
        (run,) = inference_read_facts(state)
        assert run.phase is RunPhase.SUCCEEDED
        assert settled.outcome is CodeRunOutcome.SUCCEEDED
        assert settled.stdout_tail == "listing-of-the-workspace\n"
        assert detail.code == _FIRST_CODE
        assert len(inference.received_payloads) == 2
        next_request = inference.received_payloads[1]
        calls, results = _call_ids_and_results(next_request)
        ((result_id, result_text),) = results
        assert calls == [result_id] == [several_calls_call_id(1, 0)]
        result = json.loads(result_text)
        assert result["stdout"] == settled.stdout_tail
        request_text = json.dumps(next_request)
        assert "contents-of-notes-md" not in request_text
        assert "contents-of-data-csv" not in request_text
        assert several_calls_call_id(1, 1) not in request_text
        assert several_calls_call_id(1, 2) not in request_text
        if repeat:
            assert "calls_not_run" not in result
        else:
            # The result acknowledges how many distinct calls were ignored.
            assert result["calls_not_run"] == len(codes) - 1
            assert (
                "Only the first call of an answer runs" in result["calls_not_run_note"]
            )


@pytest.mark.parametrize(
    ("turn", "expected_value", "expected_title", "expected_code"),
    [
        pytest.param(
            code_tool_turn(
                _MULTI_LINE, '{"answer": 42, "unit": "widgets"}', title="Result fields"
            ),
            {"answer": 42, "unit": "widgets"},
            "Result fields",
            '{"answer": 42, "unit": "widgets"}',
            id="multi-line",
        ),
        pytest.param(
            ExecutePythonTurn(summary="", code='{"answer": 42, "unit": "widgets"}'),
            {"answer": 42, "unit": "widgets"},
            None,
            '{"answer": 42, "unit": "widgets"}',
            id="without-text",
        ),
        pytest.param(
            code_tool_turn("Evaluate the two-line values.", _QUOTED_LINE_BREAKS),
            {"text": "first line\nsecond line", "script": "echo one\necho two"},
            None,
            '{"text": "first line\\nsecond line", "script": \'echo one\\necho two\'}',
            id="quoted-line-break",
        ),
    ],
)
async def test_a_provider_call_executes_with_optional_prose_and_repairs_quoted_lines(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    turn: ExecutePythonTurn,
    expected_value: dict[str, object],
    expected_title: str | None,
    expected_code: str,
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, (turn, "Done.")) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Evaluate these values")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda _: True,
                what="the settled inference",
            )
            (settled,) = state.code_runs.settled
            response = await host.http.get(
                f"/ui-api/v1/contexts/{context}/code-runs/{settled.claim.code_run_id}"
            )
            assert response.status_code == 200, response.text
            detail = DashboardCodeRunDetailView.model_validate(response.json())
        (run,) = inference_read_facts(state)
        assert run.phase is RunPhase.SUCCEEDED
        assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
        assert detail.value == repr(expected_value)
        assert detail.code == expected_code
        assert detail.code_run.title == expected_title
        assert len(inference.received_payloads) == 2
        next_request = inference.received_payloads[1]
        assert isinstance(next_request, dict)
        assistant, tool_result = next_request["messages"][-2:]
        assert assistant["role"] == "assistant"
        assert (assistant.get("content") or "") == turn.summary
        assert tool_result["role"] == "tool"
        assert json.loads(tool_result["content"])["value"] == detail.value
