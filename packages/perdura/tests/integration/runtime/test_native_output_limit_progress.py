"""Incomplete provider answers cannot execute or complete native inference work."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import (
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    OutputLimitTurn,
    ProviderRefusal,
    ScriptedTurn,
    code_tool_turn,
    scripted_inference,
)
from helpers.sandbox_killing_inference import write_runtime_overlay
from perdura.abi.execution.run_limit import RunLimit
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_definitions import continuation_progress_limited
from perdura.kernel.context.code_run_state import (
    INFERENCE_CONTEXT_FULL,
    CodeRunOutcome,
    InferenceAdmission,
    InferenceContextFull,
)
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_CUT_TEXT = OutputLimitTurn(arguments=None, reason="length")
_OVERFLOW = ProviderRefusal(
    status=400,
    body={
        "error": {
            "message": "This model's maximum context length was exceeded",
            "type": "invalid_request_error",
            "code": "context_length_exceeded",
        }
    },
)
_CHECK = code_tool_turn(
    "Check the cut code never ran.",
    'assert "unrun" not in globals()\n"continued"',
)


@pytest.fixture(autouse=True)
def native_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")


def _offers_code(payload: object) -> bool:
    assert isinstance(payload, dict)
    return bool(payload.get("tools"))


def _progress_streaks(state: ContextState) -> list[int]:
    return [turn.progress.streak for turn in state.code_runs.turns if turn.progress]


def _admitted(state: ContextState) -> tuple[InferenceAdmission, ...]:
    return tuple(
        admission
        for admission in state.code_runs.admissions
        if admission.lifecycle is not None
    )


def _phase(admission: InferenceAdmission) -> RunPhase:
    assert admission.lifecycle is not None
    return RunPhase(admission.lifecycle.phase.value)


def _assert_only_correction_ran(state: ContextState) -> None:
    (run,) = inference_read_facts(state)
    assert run.phase is RunPhase.SUCCEEDED
    (settled,) = state.code_runs.settled
    assert settled.outcome is CodeRunOutcome.SUCCEEDED
    assert settled.value_excerpt == "'continued'"
    cut, corrected, finished = state.code_runs.turns
    assert cut.finish_reason == "length"
    assert cut.code_run_id is None
    assert cut.progress is not None and cut.progress.streak == 1
    assert corrected.code_run_id == settled.claim.code_run_id
    assert finished.code_run_id is None


@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
@pytest.mark.parametrize("reason", ["length", "max_tokens"])
@pytest.mark.parametrize("parsed", [False, True], ids=["cut", "parseable"])
async def test_cut_chat_code_is_shown_without_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
    reason: str,
    parsed: bool,
) -> None:
    args = (
        json.dumps({"code": "unrun = 42\n"})
        if parsed
        else '{"code": "unrun = 42\\npartial ='
    )
    script = (OutputLimitTurn(arguments=args, reason=reason), _CHECK, "Done.")
    async with scripted_inference(
        tmp_path, monkeypatch, script, stream=stream
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Continue after cut code")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda _: True,
                what="the settled inference",
            )
        _assert_only_correction_ran(state)
        assert len(inference.received_payloads) == 3
        corrected = json.dumps(inference.received_payloads[1])
        assert "unrun = 42" in corrected
        assert "nothing in it ran" in corrected


@pytest.mark.parametrize(("configured", "expected"), [(None, 32_000), (1_234, 1_234)])
async def test_responses_output_cap_and_cut_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured: int | None,
    expected: int,
) -> None:
    if configured is not None:
        write_runtime_overlay(
            tmp_path, {"step_execution": {"max_output_tokens": configured}}
        )
    script = (
        OutputLimitTurn(arguments='{"code": "unrun = 42\\npartial ='),
        _CHECK,
        "Done.",
    )
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        script,
        provider="responses",
        api_key_env="GLOBAL_API_KEY",  # pragma: allowlist secret
        model_name="gpt-5.4",
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Continue after the output cap")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda _: True,
                what="the settled inference",
            )
        _assert_only_correction_ran(state)
        assert len(inference.received_payloads) == 3
        assert [
            payload["max_output_tokens"]
            for payload in inference.received_payloads
            if isinstance(payload, dict)
        ] == [expected] * 3


@pytest.mark.parametrize("parsed", [False, True], ids=["cut", "parseable"])
async def test_long_cut_code_is_shown_with_a_bounded_beginning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parsed: bool
) -> None:
    source = 'unrun = 42\nopen("cut-marker", "w").write("ran")\n' + "".join(
        f"# row {row:04d}\n" for row in range(3000)
    )
    args = json.dumps({"code": source})
    if not parsed:
        args = args[:-2]
    script = (OutputLimitTurn(arguments=args, reason="length"), _CHECK, "Done.")
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Continue after a long cut")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda _: True,
                what="the settled inference",
            )
        _assert_only_correction_ran(state)
        corrected = json.dumps(inference.received_payloads[1])
        assert "cut-marker" in corrected
        assert "row 0010" in corrected
        assert "row 2990" not in corrected
        assert not list(tmp_path.rglob("cut-marker"))


@pytest.mark.parametrize("finished", [False, True], ids=["still-cut", "finished-text"])
async def test_repeated_empty_cut_answers_respect_the_configured_progress_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, finished: bool
) -> None:
    write_runtime_overlay(
        tmp_path, {"step_execution": {"max_steps_without_progress": 3}}
    )
    final: ScriptedTurn = "I could not finish." if finished else _CUT_TEXT
    script = (_CUT_TEXT, _CUT_TEXT, _CUT_TEXT, final)
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Continue after the repeated output limit")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda _: True,
                what="the settled inference",
            )
        (run,) = inference_read_facts(state)
        assert not state.code_runs.settled
        assert [_offers_code(payload) for payload in inference.received_payloads] == [
            True,
            True,
            True,
            False,
        ]
        if finished:
            assert run.phase is RunPhase.SUCCEEDED
            assert _progress_streaks(state) == [1, 2, 3]
        else:
            assert run.phase is RunPhase.FAILED
            assert run.error is not None and run.error.limit is RunLimit.NO_PROGRESS
            assert _progress_streaks(state) == [1, 2, 3, 4]


@pytest.mark.parametrize("closed", [False, True], ids=["open", "closed"])
@pytest.mark.parametrize(
    "maintenance_fails", [False, True], ids=["maintained", "refused"]
)
async def test_maintenance_preserves_rejected_answer_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    closed: bool,
    maintenance_fails: bool,
) -> None:
    write_runtime_overlay(
        tmp_path, {"step_execution": {"max_steps_without_progress": 3}}
    )
    before = 3 if closed else 1
    maintenance: ScriptedTurn = _OVERFLOW if maintenance_fails else "Maintained."
    script = (
        *((_CUT_TEXT,) * before),
        _OVERFLOW,
        maintenance,
        *((_CUT_TEXT,) * (3 - before)),
        "Done.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Continue after Maintenance")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: len(_admitted(snapshot)) == 3
                and all(
                    _phase(admission) in SETTLED_RUN_PHASES
                    for admission in _admitted(snapshot)
                ),
                what="Maintenance and the continuing inference to settle",
            )
        (maintained,) = tuple(
            admission for admission in _admitted(state) if admission.maintenance
        )
        assert _phase(maintained) is (
            RunPhase.FAILED if maintenance_fails else RunPhase.SUCCEEDED
        )
        assert all(
            _phase(admission) is RunPhase.SUCCEEDED
            for admission in _admitted(state)
            if admission is not maintained
        )
        assert not state.code_runs.settled
        assert _progress_streaks(state) == [1, 2, 3]
        rejected = [turn for turn in state.code_runs.turns if turn.progress is not None]
        assert len({turn.progress_chain for turn in rejected}) == 1
        (full,) = tuple(
            InferenceContextFull.model_validate(frame.payload)
            for frame in state.inbox.frames
            if frame.meta.name == INFERENCE_CONTEXT_FULL
        )
        assert full.progress_limited is closed
        earlier = InferenceContextFull.model_validate(
            full.model_dump(exclude={"progress_limited"})
        )
        assert continuation_progress_limited(state, earlier, progress_limit=3) is closed
        assert [_offers_code(payload) for payload in inference.received_payloads] == (
            [True, True, True, False, True, False]
            if closed
            else [True, True, True, True, True, False]
        )
