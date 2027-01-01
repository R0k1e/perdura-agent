"""A native inference corrects an answer that cannot run, and records each request.

Each test drives a native Host with a scripted provider and reads the requests
the provider received beside the state the Context committed.
"""

from __future__ import annotations

import asyncio
import json
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import (
    answered,
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    ExecutePythonTurn,
    OutputLimitTurn,
    ProviderRefusal,
    ScriptedTurn,
    SeveralCallsTurn,
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_limit import RunLimit
from perdura.abi.plugin.provider_usage import ProviderErrorCode
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
)
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
from perdura.primitive.identities import ContextId, OperationId
from pydantic import BaseModel, ConfigDict

pytestmark = pytest.mark.anyio

_BROKEN = "total = (1 + "
_OVERLOADED = ProviderRefusal(
    status=503,
    body={"error": {"message": "The model is overloaded.", "type": "overloaded"}},
)


def messages(payload: object) -> list[dict[str, object]]:
    assert isinstance(payload, dict)
    sent = payload["messages"]
    assert isinstance(sent, list)
    return sent


def _offers_code(payload: object) -> bool:
    assert isinstance(payload, dict)
    return bool(payload.get("tools"))


async def _state(host: LaneHost, context: str) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda _snapshot: True,
        what="its current state",
    )


async def _turns(host: LaneHost, context: str, run_id: str) -> list[dict[str, object]]:
    """Every turn of the Inference, read two at a time."""

    turns: list[dict[str, object]] = []
    after: dict[str, int] = {}
    while True:
        response = await host.http.get(
            f"/ui-api/v1/contexts/{context}/inferences/{run_id}/turns",
            params={"limit": 2, **after},
        )
        assert response.status_code == 200, response.text
        page = response.json()
        assert 0 < len(page["items"]) <= 2
        turns.extend(page["items"])
        if page["next_after"] is None:
            return turns
        after = {"after": page["next_after"]}


def _phases(state: ContextView) -> list[InferencePhase]:
    phases = []
    for admission in state.inferences:
        assert admission.lifecycle is not None
        phases.append(admission.lifecycle.phase)
    return phases


def _tokens(turns: list[dict[str, object]]) -> int:
    total = 0
    for turn in turns:
        usage = turn["usage"]
        if isinstance(usage, dict):
            total += usage["input_tokens"] + usage["output_tokens"]
    return total


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(ExecutePythonTurn("Add.", _BROKEN), id="syntax-error"),
        pytest.param(ExecutePythonTurn("Add.", "# nothing to run"), id="empty-code"),
        pytest.param(
            ExecutePythonTurn(
                "Add.", "1", raw_arguments=json.dumps({"code": "1", "wait": -1})
            ),
            id="invalid-arguments",
        ),
        pytest.param(
            ExecutePythonTurn("Add.", "1", raw_arguments='{"code": "tot'),
            id="malformed-call",
        ),
        pytest.param(
            OutputLimitTurn(arguments='{"code": "total = (1', reason="length"),
            id="cut-call",
        ),
        pytest.param(
            OutputLimitTurn(arguments=None, reason="length", prose="First I will"),
            id="cut-text",
        ),
    ],
)
async def test_an_answer_that_cannot_run_is_corrected_in_the_same_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: ScriptedTurn
) -> None:
    script = (answer, code_tool_turn("Add again.", "total = 1 + 2\ntotal"), "Done.")
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            run_id = await converse(host, context, "Add one and two")
            state = await _state(host, context)
            turns = await _turns(host, context, run_id)
        assert _phases(state) == [InferencePhase.SUCCEEDED]
        (settled,) = state.code_run_ends
        assert settled.value_excerpt == "3"
        first, second, third = inference.received_payloads
        # The correction follows the same conversation, ending with the error.
        assert messages(second)[: len(messages(first))] == messages(first)
        assert len(messages(second)) == len(messages(first)) + 2
        assert messages(second)[-1]["content"]
        assert messages(third)[: len(messages(second))] == messages(second)
        assert len(turns) == 3


async def test_a_rejected_call_is_answered_with_its_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (ExecutePythonTurn("Add.", _BROKEN), "Never mind.")
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Add one and two")
        assistant, result = messages(inference.received_payloads[1])[-2:]
        calls = assistant["tool_calls"]
        assert isinstance(calls, list)
        assert result["role"] == "tool"
        assert result["tool_call_id"] == calls[0]["id"]
        assert "SyntaxError" in str(result["content"])


async def test_the_first_of_several_calls_runs_and_the_model_is_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        SeveralCallsTurn("Two at once.", ("first = 1\nfirst", "second = 2\nsecond")),
        "Done.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Set both")
            state = await _state(host, context)
        assert _phases(state) == [InferencePhase.SUCCEEDED]
        assert [item.value_excerpt for item in state.code_run_ends] == ["1"]
        assistant, result = messages(inference.received_payloads[1])[-2:]
        calls = assistant["tool_calls"]
        assert isinstance(calls, list)
        assert len(calls) == 1
        assert json.loads(str(result["content"]))["calls_not_run"] == 1


async def test_a_third_malformed_call_ends_the_inference_without_a_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = ExecutePythonTurn("Add.", "1", raw_arguments='{"code": "tot')
    script = (bad, bad, bad, code_tool_turn("Add.", "total = 3"), "Finished.")
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            message = await post_directed_message(host, context, "Add one and two")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: answered(snapshot, message),
                what="the inference to end after its corrections",
            )
            attention = (await host.http.get("/ui-api/v1/attention")).json()
            [failed] = attention["failed_inferences"]
            assert failed["model_failure"]["code"] == "invalid_response"
            completion = await host.http.get(f"/api/v1/contexts/{context}/completion")
            assert completion.status_code == 200, completion.text
            reason = state.inference_needing_attention
            assert reason is not None and reason.lifecycle is not None
            assert reason.lifecycle.failure is not None
            assert (
                completion.json()["error"]["message"]
                == reason.lifecycle.failure.agent_sentence
            )
        assert inference.request_count == 3
        first, second, third = map(messages, inference.received_payloads)
        assert second[: len(first)] == first
        assert third[: len(second)] == second
        assert second[-1]["content"] and third[-1]["content"]
        assert _phases(state) == [InferencePhase.FAILED]
        assert len(state.turns) == 3
        assert not state.code_run_ends
        failure = state.inference_facts[0].error
        assert failure is not None and failure.model_failure is not None
        assert failure.model_failure.code is ProviderErrorCode.INVALID_RESPONSE
        assert not any(m.reply_to == message for m in state.messages)


async def test_repeated_invalid_answers_close_the_code_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = tuple(ExecutePythonTurn(f"Try {n}.", f"x{n} = (") for n in range(5))
    async with scripted_inference(
        tmp_path, monkeypatch, (*broken, "I could not write it.")
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Add one and two")
            state = await _state(host, context)
        assert _phases(state) == [InferencePhase.SUCCEEDED]
        assert [_offers_code(payload) for payload in inference.received_payloads] == [
            *([True] * 5),
            False,
        ]


async def test_a_model_that_keeps_answering_invalidly_fails_with_the_limit_as_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = tuple(ExecutePythonTurn(f"Try {n}.", f"x{n} = (") for n in range(6))
    async with scripted_inference(tmp_path, monkeypatch, broken):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            run_id = await converse(host, context, "Add one and two")
            state = await _state(host, context)
            turns = await _turns(host, context, run_id)
        assert _phases(state) == [InferencePhase.FAILED]
        (admission,) = state.inferences
        assert (
            admission.lifecycle is not None and admission.lifecycle.failure is not None
        )
        assert admission.lifecycle.failure.limit is RunLimit.NO_PROGRESS
        assert len(turns) == 6


async def test_code_that_runs_starts_the_count_of_invalid_answers_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            *(ExecutePythonTurn(f"Try {n}.", f"x{n} = (") for n in range(4)),
            code_tool_turn("Add.", "total = 3\ntotal"),
            *(ExecutePythonTurn(f"Try {n}.", f"y{n} = (") for n in range(4)),
            "Done.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Add one and two")
            state = await _state(host, context)
        assert _phases(state) == [InferencePhase.SUCCEEDED]
        assert all(_offers_code(payload) for payload in inference.received_payloads)


async def test_each_request_records_its_usage_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rejected answer, accepted ones and a retried request, summed once each."""

    script = (
        ExecutePythonTurn("Add.", _BROKEN),
        503,
        code_tool_turn("Add again.", "total = 1 + 2\ntotal"),
        "Done.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        inference.measures_request_size = True
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            run_id = await converse(host, context, "Add one and two")
            turns = await _turns(host, context, run_id)
            state = await _state(host, context)
        answered_requests = [
            payload
            for index, payload in enumerate(inference.received_payloads)
            if index != 1
        ]
        reported = sum(
            inference.input_tokens(payload) + 5 for payload in answered_requests
        )
        assert _tokens(turns) == reported
        usages = [
            usage
            for turn in state.turns
            if turn.inference_id == OperationId(run_id)
            for usage in turn.usages
        ]
        assert len(usages) == len(inference.received_payloads)


async def test_a_request_the_provider_refuses_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusal = ProviderRefusal(
        status=400,
        body={"error": {"message": "refused", "type": "invalid_request_error"}},
    )
    script = (code_tool_turn("Add.", "total = 3\ntotal"), refusal)
    async with scripted_inference(tmp_path, monkeypatch, script):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            run_id = await converse(host, context, "Add one and two")
            turns = await _turns(host, context, run_id)
            state = await _state(host, context)
        assert _phases(state) == [InferencePhase.FAILED]
        assert len(turns) == 2
        assert turns[1]["code_run"] is None
        assert turns[1]["text"] is None


async def test_a_request_stopped_during_its_retries_is_recorded_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two Hosts stop while the request waits to retry; the third is answered."""

    await set_instance_settings(
        tmp_path,
        (
            "--retry",
            json.dumps({"max_attempts": 5, "wait_min": 50.0, "wait_max": 50.0}),
        ),
    )
    retries = 0
    publish = BindableRuntimeDiagnosticSink.publish

    def observe(
        self: BindableRuntimeDiagnosticSink, diagnostic: RuntimeDiagnosticDraft
    ) -> None:
        nonlocal retries
        retries += diagnostic.code is RuntimeDiagnosticCode.INFERENCE_RETRY
        publish(self, diagnostic)

    monkeypatch.setattr(BindableRuntimeDiagnosticSink, "publish", observe)

    async def wait_for_retry(number: int) -> None:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while retries < number:
                await anyio.sleep(0.02)

    script = (
        code_tool_turn("Add.", "total = 3\ntotal"),
        _OVERLOADED,
        _OVERLOADED,
        "Done.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Add one and two")
            await wait_for_retry(1)
        async with open_lane_host(tmp_path) as host:
            runtime = host_server_state(host.app).services.runtime
            await view_context(runtime, ContextId(context))
            await wait_for_retry(2)
            stopped = await _state(host, context)
            assert _phases(stopped) == [InferencePhase.QUEUED]
            (queued,) = stopped.inferences
            assert [len(turn.usages) for turn in stopped.turns] == [1, 1]
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            await view_context(server.services.runtime, ContextId(context))
            state = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.inferences)
                and snapshot.active_inference is None,
                what="the stopped request to be answered",
            )
            turns = await _turns(host, context, str(queued.origin.operation_id))
        assert _phases(state) == [InferencePhase.SUCCEEDED]
        (terminal,) = state.inferences
        assert terminal.model_copy(update={"lifecycle": queued.lifecycle}) == queued
        assert [turn.finish_reason for turn in state.turns] == [
            "tool_calls",
            "error",
            "error",
            "stop",
        ]
        assert sum(len(turn.usages) for turn in state.turns) == len(
            inference.received_payloads
        )
        assert len(turns) == 4
        assert len(state.code_run_ends) == 1


async def _shown_retry(host: LaneHost, context: str) -> dict[str, object] | None:
    progress = await host.http.get(f"/ui-api/v1/contexts/{context}/progress")
    assert progress.status_code == 200, progress.text
    return progress.json()["provider_retry"]


async def test_a_waiting_retry_is_shown_until_the_request_is_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await set_instance_settings(
        tmp_path,
        (
            "--retry",
            json.dumps({"max_attempts": 5, "wait_min": 3.0, "wait_max": 3.0}),
        ),
    )
    script = (_OVERLOADED, code_tool_turn("Add.", "total = 3\ntotal"), "Done.")
    async with scripted_inference(tmp_path, monkeypatch, script):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            message = await post_directed_message(host, context, "Add one and two")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while (retry := await _shown_retry(host, context)) is None:
                    await anyio.sleep(0.02)
            assert retry["attempts"] == 1
            waiting = await _state(host, context)
            assert _phases(waiting) == [InferencePhase.QUEUED]
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.turns),
                what="the retried request to be answered",
            )
            assert await _shown_retry(host, context) is None
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: answered(snapshot, message),
                what="the work to end",
            )
            assert await _shown_retry(host, context) is None


class _CutCorrection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: str
    sent: list[dict[str, object]]


def _post_once(context: str) -> str:
    channel = str(operator_channel_id(ContextId(context)))
    return (
        "from perdura.abi.tool.communication_message import send_to_channel\n"
        f"await send_to_channel({channel!r}, 'The report is out.')\n"
        "None"
    )


def _killed_correction(root: Path, connection: Connection, cut: str) -> None:
    del cut

    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        async with scripted_inference(root, monkeypatch, ("Held.",)) as inference:
            inference.hold_first_response()
            async with open_lane_host(root) as host:
                context = await personal_context_id(host)
                inference.answer_when(
                    "Send the report", code_tool_turn("Send.", _post_once(context))
                ).answer_when("Send the report", ExecutePythonTurn("Add.", _BROKEN))
                await post_directed_message(host, context, "Send the report")
                assert await anyio.to_thread.run_sync(
                    inference.first_response_requested.wait, 60.0
                )
                cut_at = _CutCorrection(
                    context_id=context,
                    sent=messages(inference.received_payloads[-1]),
                )
                hold_host_at_cut(connection, cut_at.model_dump_json().encode())

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


def _posted(state: ContextView, text: str) -> int:
    return sum(
        isinstance(message.content, TextMessageContent) and message.content.text == text
        for message in state.messages
    )


def _turns_sent[MessageT](sent: list[MessageT]) -> list[MessageT]:
    """The turns after the prompt, which ends with the only `[Input]`."""

    (prompt_end,) = (
        index for index, message in enumerate(sent) if "[Input]\\n" in str(message)
    )
    return sent[prompt_end + 1 :]


async def test_a_host_killed_during_a_correction_goes_on_from_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cut = _CutCorrection.model_validate_json(
        await kill_host_at_cut(_killed_correction, tmp_path, "correction")
    )
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (code_tool_turn("Add.", "total = 3\ntotal"), "Done."),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            await view_context(server.services.runtime, ContextId(cut.context_id))
            state = await wait_for_context_state(
                server,
                context_id=cut.context_id,
                predicate=lambda snapshot: _phases(snapshot)
                == [InferencePhase.SUCCEEDED],
                what="the corrected inference to end",
            )
            (admission,) = state.inferences
            turns = await _turns(
                host, cut.context_id, str(admission.origin.operation_id)
            )
        # The turns it took are replayed to the model as they were.
        sent = _turns_sent(cut.sent)
        assert _turns_sent(messages(inference.received_payloads[0])) == sent
        assert len(sent) == 4
        assert _posted(state, "The report is out.") == 1
        assert [item.outcome for item in state.code_run_ends] == [
            CodeRunOutcome.SUCCEEDED,
            CodeRunOutcome.SUCCEEDED,
        ]
        assert [turn["turn"] for turn in turns] == [0, 1, 2, 3]


async def test_a_message_sent_during_a_correction_is_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path, monkeypatch, ("Done.", "Noted.")
    ) as inference:
        inference.hold_first_response()
        inference.answer_when("Add one and two", ExecutePythonTurn("Add.", _BROKEN))
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            first = await post_directed_message(host, context, "Add one and two")
            try:
                assert await anyio.to_thread.run_sync(
                    inference.first_response_requested.wait, 60.0
                )
                late = await post_directed_message(host, context, "Also three")
            finally:
                inference.release_first_response()
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: answered(snapshot, first)
                and answered(snapshot, late),
                what="both messages to be answered",
            )
        assert _phases(state) == [InferencePhase.SUCCEEDED] * 2
