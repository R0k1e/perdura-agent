"""Expected and unexpected failures retain their typed evidence and failed call.

A real Host runs an unexpected KeyError and a refused Tool call. The
settled CodeRun and the next CodeRun's prompt retain each failure without
depending on teaching prose or a duplicate tool-result mailbox.
"""

from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.context_view import view_context
from helpers.grounded_work_prelude import OBSERVE_INPUT_PROGRAM
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import observed_once
from perdura.abi.json import JsonObject
from perdura.kernel.context.code_run_state import CodeRunId, CodeRunOutcome
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

pytestmark = [
    pytest.mark.contract_family("runtime.provider"),
    pytest.mark.xdist_group("an-expected-failure-is-stated-once"),
]

_OBSERVATION_KEY = "an-expected-failure-is-stated-once"

_UNEXPECTED_KEY_ERROR = execute_python_turn(
    "Reading a key that is not there.",
    """lookup = {}
value = lookup["missing_key"]""",
)

_REFUSED_CALL = execute_python_turn(
    "A Tool call its arguments refuse.",
    """await work.create("Check the title", done_when="")""",
)

_RETURN = execute_python_turn(
    "Returning.",
    return_expression('{"done": True}'),
)

# Each failing CodeRun's index; the CodeRun after it reads what it was shown.
_FAILING_CODE_RUNS = {"key_error": 1, "failed_check": 2}


async def _two_failures(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    turns = (
        OBSERVE_INPUT_PROGRAM,
        _UNEXPECTED_KEY_ERROR,
        _REFUSED_CALL,
        _RETURN,
    )
    async with scripted_inference(store_root, monkeypatch, turns):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                result = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="observe an expected and an unexpected failure",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:expected-failures"),
                )
                assert isinstance(result, Success), result
                result = await wait_for_store_completion(
                    store_root, SdkContextId(result.unwrap().context_id)
                )
            assert isinstance(result, Success), result
            run = result.unwrap()
            assert run.status is RunOutcomeStatus.RETURNED, run.error
            context_id = ContextId(run.context_id)
            code_runs = await read_test_context_steps(store_root, context_id)
            assert len(code_runs) == len(turns), code_runs
            state = await view_context(
                host_server_state(app).services.runtime,
                RuntimeContextId(str(run.context_id)),
            )
            observation: JsonObject = {}
            for failure, index in _FAILING_CODE_RUNS.items():
                context = await read_test_context_step_context(
                    store_root,
                    context_id,
                    code_runs[index + 1].step_id,
                )
                settlement = state.code_run_end(
                    CodeRunId(str(code_runs[index].step_id))
                )
                assert settlement is not None
                assert settlement.outcome is CodeRunOutcome.FAILED, settlement
                assert settlement.traceback is not None, settlement
                observation[failure] = {
                    "traceback": settlement.traceback,
                    "calls": [
                        call.model_dump(mode="json")
                        for call in code_runs[index].tool_calls
                    ],
                    "replay": [
                        message.model_dump(mode="json")
                        for message in context.full_context
                    ],
                }

    return observation


async def _code_run_after(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> dict[str, object]:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _two_failures(attempt_root, monkeypatch),
    )
    read = observation[failure]
    assert isinstance(read, dict), failure
    return dict(read)


def _failing_line(traceback: str) -> int:
    """The line of the Agent's code the traceback names last."""

    (*_, line) = re.findall(r'File "<coderun:[^"]+>", line (\d+)', traceback)
    return int(line)


@pytest.mark.anyio
async def test_an_unexpected_exception_keeps_its_line_and_type(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = await _code_run_after(module_temp_root, monkeypatch, "key_error")
    traceback = observed["traceback"]
    assert isinstance(traceback, str)
    assert _failing_line(traceback) == 2, traceback
    assert traceback.rstrip().rsplit("\n", 1)[-1].partition(":")[0] == "KeyError"
    replay = observed["replay"]
    assert isinstance(replay, list)
    assert any(isinstance(row, dict) and row["role"] == "tool" for row in replay)


@pytest.mark.anyio
async def test_a_failed_check_retains_its_failed_call(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = await _code_run_after(module_temp_root, monkeypatch, "failed_check")
    traceback = observed["traceback"]
    assert isinstance(traceback, str)
    assert _failing_line(traceback) == 1, traceback
    calls = observed["calls"]
    assert isinstance(calls, list)
    assert any(
        isinstance(row, dict)
        and row["name"] == "work.create"
        and row["outcome"] == "failed"
        for row in calls
    )
