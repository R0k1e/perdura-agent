"""An output-limit reply does not run, and the next model turn continues its code.

Inferences go through the public HTTP plane with scripted Responses or Chat
peers, the real Context and the real sandbox. The replies are the contract:
one inference carries every continuing shape of an output-limit reply, each
followed by a CodeRun, and one inference repeats the output limit until it
ends. How a cut reply's code is salvaged, how an item ceiling continues inside
one decision, and which finish reasons are an output limit are decided below
the inference and held by their unit tests.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from helpers.http_app import open_test_http_client, read_test_context_steps
from helpers.queued_inference import (
    OutputLimitTurn,
    QueuedInferenceServer,
    ScriptedTurn,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sandbox_killing_inference import write_runtime_overlay
from helpers.tool_sandbox_lane_support import execute_agent_program
from perdura.kernel.context.state import ContextState
from perdura.sdk import Client, ContextId

# The scripted server ends the inference once this CodeRun's value arrives.
_RETURN = execute_python_turn(
    "Returning the continued value.", return_expression('"continued"')
)
_CUT_ARGUMENTS = '{"code": "kept = 1\\nshown = kept +'
_PARSED_SOURCE = "kept = 1\nprint(kept)\n"
# A model reply that ends the inference closes each script.
_ENDING = 1

pytestmark = pytest.mark.contract_family("runtime.sandbox")


def _print(ordinal: int) -> ScriptedTurn:
    """A CodeRun that runs and observes something no earlier one observed."""

    return execute_python_turn(
        "Printing so the Task continues.", f'print("went {ordinal}")'
    )


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _strings(item)]
    return []


def _shows(payload: object, text: str) -> bool:
    """Whether a provider request carries `text`, plain or JSON-escaped."""

    escaped = json.dumps(text)[1:-1]
    return any(text in item or escaped in item for item in _strings(payload))


def _ran(state: ContextState) -> list[bool]:
    """Whether each model turn of the Context submitted a CodeRun."""

    return [turn.code_run_id is not None for turn in state.code_runs.turns]


@asynccontextmanager
async def _scripted_responses_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    responses: Sequence[ScriptedTurn],
    no_progress_limit: int | None = None,
    max_output_tokens: int | None = None,
) -> AsyncIterator[tuple[Path, QueuedInferenceServer, Client]]:
    store_root = tmp_path / "instance"
    execution: dict[str, object] = {}
    if no_progress_limit is not None:
        execution["max_code_runs_without_progress"] = no_progress_limit
    if max_output_tokens is not None:
        execution["max_output_tokens"] = max_output_tokens
    if execution:
        write_runtime_overlay(store_root, {"execution": execution})
    async with scripted_inference(
        store_root,
        monkeypatch,
        responses,
        provider="responses",
        api_key_env="GLOBAL_API_KEY",  # pragma: allowlist secret
        model_name="gpt-5.4",
    ) as inference:
        async with open_test_http_client(store_root) as client:
            yield store_root, inference, client


@pytest.mark.anyio
async def test_each_output_limit_reply_is_continued_by_the_next_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty, a cut, a parseable and a prose output-limit reply each run
    nothing, the turn after each continues its code, and a CodeRun resets the
    count of consecutive output limits."""

    responses = (
        OutputLimitTurn(arguments=None, reason=None),
        _print(1),
        OutputLimitTurn(arguments=_CUT_ARGUMENTS),
        _print(2),
        OutputLimitTurn(arguments=json.dumps({"code": _PARSED_SOURCE})),
        _print(3),
        OutputLimitTurn(arguments=None, prose="kept = 1"),
        _print(4),
        OutputLimitTurn(arguments=None),
        OutputLimitTurn(arguments=None),
        _RETURN,
    )
    async with _scripted_responses_host(tmp_path, monkeypatch, responses) as (
        store_root,
        inference,
        client,
    ):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(
                client, "continue after each output limit"
            )
        steps = await read_test_context_steps(store_root, ContextId(run.context_id))
        payloads = list(inference.received_payloads)

    assert inference.request_count == len(responses) + _ENDING, "no reply was retried"
    assert run.output == "continued"
    assert [step.status for step in steps] == ["succeeded"] * 5
    # An empty, a cut, a parseable and a prose output-limit reply ran nothing.
    assert _ran(run.state) == [
        *([False, True] * 4),
        False,
        False,
        True,
        False,
    ]
    streaks = [
        turn.progress.streak for turn in run.state.code_runs.turns if turn.progress
    ]
    assert streaks == [1, 1, 1, 1, 1, 2], (
        "a CodeRun resets the count of consecutive output limits"
    )
    assert _shows(payloads[3], "kept = 1\n"), (
        "the cut reply's parseable prefix is shown"
    )
    assert _shows(payloads[5], _PARSED_SOURCE), "the unrun code is shown whole"


@pytest.mark.anyio
async def test_a_long_reply_cut_inside_its_code_shows_its_beginning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long execute_python cut inside a string literal runs nothing, and the
    next turn sees the beginning of that code, bounded, though no line prefix
    of it parses."""

    rows = "".join(f"row {index}\n" for index in range(3_000))
    code = f'open("cut-marker", "w").write("ran")\nbody = """\n{rows}"""\n'
    arguments = json.dumps({"code": code})
    responses = (OutputLimitTurn(arguments=arguments[: len(arguments) - 40]), _RETURN)
    async with _scripted_responses_host(tmp_path, monkeypatch, responses) as (
        store_root,
        inference,
        client,
    ):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(client, "write one long body")
        steps = await read_test_context_steps(store_root, ContextId(run.context_id))
        after = inference.received_payloads[1]

    assert run.output == "continued"
    assert [step.status for step in steps] == ["succeeded"]
    assert _ran(run.state) == [False, True, False], "the cut reply ran no code"
    assert _shows(after, 'open("cut-marker", "w")'), "the beginning is shown"
    assert _shows(after, "row 10\n")
    assert not _shows(after, "row 2990\n"), "the excerpt is bounded"
    assert not list(store_root.rglob("cut-marker")), "nothing was executed"


@pytest.mark.anyio
async def test_three_output_limit_summaries_fail_the_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _scripted_responses_host(
        tmp_path,
        monkeypatch,
        (OutputLimitTurn(arguments=None),) * 4,
        no_progress_limit=3,
    ) as (_store_root, inference, client):
        with (
            anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            pytest.raises(AssertionError) as raised,
        ):
            await execute_agent_program(client, "repeat the output limit")
        assert inference.request_count == 4

    assert "unfinished answer after the code tool was closed" in str(raised.value)


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("reason", ["length", "max_tokens"])
@pytest.mark.parametrize("parsed", [False, True])
async def test_chat_output_limit_shows_cut_code_without_executing_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
    reason: str,
    parsed: bool,
) -> None:
    store_root = tmp_path / "instance"
    cut = '{"code": "unrun = 42\\npartial ='
    responses = (
        OutputLimitTurn(
            arguments=json.dumps({"code": "unrun = 42\n"}) if parsed else cut,
            reason=reason,
        ),
        execute_python_turn(
            "Check the cut code never ran.",
            'assert "unrun" not in globals()\n' + return_expression('"continued"'),
        ),
    )
    async with scripted_inference(
        store_root,
        monkeypatch,
        responses,
        stream=stream,
    ) as inference:
        async with open_test_http_client(store_root) as client:
            run = await execute_agent_program(client, "continue after cut chat code")
            assert run.output == "continued"
            assert inference.request_count == 2 + _ENDING
            steps = await read_test_context_steps(store_root, ContextId(run.context_id))
            assert [step.status for step in steps] == ["succeeded"]
            assert _ran(run.state) == [False, True, False]
            assert _shows(inference.received_payloads[1], "unrun = 42\n")


@pytest.mark.anyio
@pytest.mark.parametrize(("configured", "expected"), [(None, 32_000), (1_234, 1_234)])
async def test_each_reply_is_requested_with_an_output_cap_and_a_cut_reply_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured: int | None,
    expected: int,
) -> None:
    """The Host asks for the shipped cap, or the configured one, and a reply
    that stops at that cap runs nothing and is continued by the next turn."""

    responses = (OutputLimitTurn(arguments=_CUT_ARGUMENTS), _RETURN)
    async with _scripted_responses_host(
        tmp_path, monkeypatch, responses, max_output_tokens=configured
    ) as (_store_root, inference, client):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(client, "cut at the output cap")
        payloads = list(inference.received_payloads)

    assert run.output == "continued"
    assert len(payloads) == 2 + _ENDING
    assert [
        payload["max_output_tokens"]
        for payload in payloads
        if isinstance(payload, dict)
    ] == [expected] * (2 + _ENDING)
