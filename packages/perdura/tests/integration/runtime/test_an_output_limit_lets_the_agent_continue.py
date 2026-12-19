"""An output-limit reply does not run, and the next Step continues its code.

Runs go through the public HTTP plane with scripted Responses or Chat peers,
the real Context and the real sandbox. The replies are the contract: one Run
carries every continuing shape of an output-limit reply, each followed by a
Step that runs, and one Run repeats the output limit until the Run ends. How a
cut reply's code is salvaged, how an item ceiling continues inside one
decision, and which finish reasons are an output limit are decided below the
Run and held by their unit tests.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from helpers.http_app import (
    open_test_http_client,
    read_test_context_steps,
    read_test_run_step_context,
    read_test_run_step_detail,
)
from helpers.queued_inference import (
    OutputLimitTurn,
    QueuedInferenceServer,
    ScriptedTurn,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sandbox_killing_inference import write_runtime_overlay
from helpers.tool_sandbox_lane_support import execute_agent_program
from perdura.contracts.dashboard.steps import (
    DashboardStepFullContextView,
)
from perdura.kernel.run.failure import RunFailureClaimOrigin
from perdura.sdk import Client, ContextId

_RETURN = execute_python_turn("Returning the continued value.", 'return "continued"')
_CUT_ARGUMENTS = '{"code": "kept = 1\\nshown = kept +'
_PARSED_SOURCE = "kept = 1\nprint(kept)\n"

pytestmark = pytest.mark.contract_family("runtime.sandbox")


def _print(ordinal: int) -> ScriptedTurn:
    """A Step that runs and observes something no earlier Step observed."""

    return execute_python_turn(
        "Printing so the Task continues.", f'print("went {ordinal}")'
    )


def _context_text(context: DashboardStepFullContextView) -> str:
    chunks: list[str] = []
    for message in context.full_context:
        content = message.content
        if isinstance(content, str):
            chunks.append(content)
            continue
        chunks.append(json.dumps(list(content)))
    return "\n".join(chunks)


@asynccontextmanager
async def _scripted_responses_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    responses: Sequence[ScriptedTurn],
    no_progress_limit: int | None = None,
    max_output_tokens: int | None = None,
) -> AsyncIterator[tuple[Path, QueuedInferenceServer, Client]]:
    store_root = tmp_path / "instance"
    step_execution: dict[str, object] = {}
    if no_progress_limit is not None:
        step_execution["max_steps_without_progress"] = no_progress_limit
    if max_output_tokens is not None:
        step_execution["max_output_tokens"] = max_output_tokens
    if step_execution:
        write_runtime_overlay(store_root, {"step_execution": step_execution})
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
async def test_each_output_limit_reply_is_continued_by_the_next_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty, a cut, a parseable and a prose output-limit reply each fail
    their own Step without running, the Step after each continues its code,
    and a Step that runs resets the count of consecutive output limits."""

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
        context_id = ContextId(run.context_id)
        steps = await read_test_context_steps(store_root, context_id)

        async def detail(index: int):
            return await read_test_run_step_detail(
                store_root, context_id, steps[index].run_id, steps[index].step_id
            )

        async def prompt(index: int) -> str:
            return _context_text(
                await read_test_run_step_context(
                    store_root, context_id, steps[index].run_id, steps[index].step_id
                )
            )

        assert inference.request_count == len(responses), "no reply was retried"
        assert run.output == "continued"
        assert [step.status for step in steps] == [
            *(["failed", "completed"] * 4),
            "failed",
            "failed",
            "completed",
        ], "a Step that runs resets the count of consecutive output limits"

        empty = await detail(0)
        assert empty.canonical_code is None, "an empty length reply ran no code"
        assert empty.finish_reason is None
        assert empty.terminal_error is not None
        assert empty.terminal_error.category == "execution_failed"
        assert (await detail(1)).canonical_code is not None, "the next Step ran"

        assert (await detail(2)).canonical_code is None, "a cut statement ran no code"
        after_cut = await prompt(3)
        assert "kept = 1\n" in after_cut, "the cut reply's parseable prefix is shown"

        assert (await detail(4)).canonical_code is None, (
            "a length reply whose code parses still did not run"
        )
        assert _PARSED_SOURCE in await prompt(5), "the unrun code is shown whole"

        assert (await detail(6)).canonical_code is None, "prose is not code"


@pytest.mark.anyio
async def test_a_long_reply_cut_inside_its_code_shows_its_beginning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long execute_python cut inside a string literal runs nothing, and the
    next Step sees the beginning of that code, bounded, though no line prefix
    of it parses."""

    rows = "".join(f"row {index}\n" for index in range(3_000))
    code = f'open("cut-marker", "w").write("ran")\nbody = """\n{rows}"""\n'
    arguments = json.dumps({"code": code})
    responses = (OutputLimitTurn(arguments=arguments[: len(arguments) - 40]), _RETURN)
    async with _scripted_responses_host(tmp_path, monkeypatch, responses) as (
        store_root,
        _inference,
        client,
    ):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(client, "write one long body")
        context_id = ContextId(run.context_id)
        steps = await read_test_context_steps(store_root, context_id)
        cut = await read_test_run_step_detail(
            store_root, context_id, steps[0].run_id, steps[0].step_id
        )
        after = _context_text(
            await read_test_run_step_context(
                store_root, context_id, steps[1].run_id, steps[1].step_id
            )
        )

    assert run.output == "continued"
    assert [step.status for step in steps] == ["failed", "completed"]
    assert cut.canonical_code is None, "the cut reply ran no code"
    assert cut.terminal_error is not None
    assert cut.terminal_error.category == "execution_failed"
    assert 'open("cut-marker", "w")' in after, "the beginning is shown"
    assert "row 10\n" in after
    assert "row 2990\n" not in after, "the excerpt is bounded"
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

    assert RunFailureClaimOrigin.SYSTEM_LIMIT.value in str(raised.value)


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
            'assert "unrun" not in globals()\nreturn "continued"',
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
            assert inference.request_count == 2
            steps = await read_test_context_steps(store_root, ContextId(run.context_id))
            assert [step.status for step in steps] == ["failed", "completed"]
            first = await read_test_run_step_detail(
                store_root, ContextId(run.context_id), steps[0].run_id, steps[0].step_id
            )
            assert first.canonical_code is None
            following = await read_test_run_step_context(
                store_root, ContextId(run.context_id), steps[1].run_id, steps[1].step_id
            )
            assert "unrun = 42\n" in _context_text(following)


@pytest.mark.anyio
@pytest.mark.parametrize(("configured", "expected"), [(None, 32_000), (1_234, 1_234)])
async def test_each_reply_is_requested_with_an_output_cap_and_a_cut_reply_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured: int | None,
    expected: int,
) -> None:
    """The Host asks for the shipped cap, or the configured one, and a reply
    that stops at that cap runs nothing and is continued by the next Step."""

    responses = (OutputLimitTurn(arguments=_CUT_ARGUMENTS), _RETURN)
    async with _scripted_responses_host(
        tmp_path, monkeypatch, responses, max_output_tokens=configured
    ) as (_store_root, inference, client):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(client, "cut at the output cap")
        payloads = list(inference.received_payloads)

    assert run.output == "continued"
    assert len(payloads) == 2
    assert [
        payload["max_output_tokens"]
        for payload in payloads
        if isinstance(payload, dict)
    ] == [expected, expected]
