"""Expected and unexpected failures retain their typed evidence and failed call.

A real Host runs an unexpected KeyError, a refused wait on completed Work and
an unsuccessful verification. The recorded Step and next prompt retain each
failure without depending on teaching prose or a duplicate tool-result mailbox.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.grounded_work_prelude import OBSERVE_INPUT_PROGRAM
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_steps,
    read_test_run_step_context,
)
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.tool_sandbox_lane_support import observed_once
from perdura.abi.json import JsonObject
from perdura.kernel.execution.models import StepTerminalKind
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.primitive.identities import RunId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextExecutionStatus,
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

_GOAL = "ship the summarized report"
_UNEXPECTED_KEY_ERROR = execute_python_turn(
    "Reading a key that is not there.",
    """lookup = {}
value = lookup["missing_key"]""",
)

_WAIT_ON_A_COMPLETED_ITEM = execute_python_turn(
    "Waiting on a WorkItem that is already completed.",
    f"""observation = me.mailbox[0][0]
finished_work = await work.create(
    goal="{_GOAL}", refs=[observation], done_when=["the work is finished"]
)
await finished_work.start()
await finished_work.complete()
await finished_work.wait(timeout=1.0)""",
)

_VERIFY_FAILS = execute_python_turn(
    "A check over the title that fails.",
    """await verify("titles", lambda: "actual-title", {"args": [], "expected": "expected-title"})""",
)

_RETURN = execute_python_turn(
    "Returning.",
    """return {"done": True}""",
)

# Each failing Step's index; the Step after it reads what it was shown.
_FAILING_STEPS = {"key_error": 1, "refused_wait": 2, "failed_check": 3}


async def _three_failures(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    turns = (
        OBSERVE_INPUT_PROGRAM,
        _UNEXPECTED_KEY_ERROR,
        _WAIT_ON_A_COMPLETED_ITEM,
        _VERIFY_FAILS,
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
                        goal="observe three expected and unexpected failures",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:expected-failures"),
                )
                assert isinstance(result, Success), result
                result = await wait_for_context_completion(
                    client, SdkContextId(result.unwrap().context_id)
                )
            assert isinstance(result, Success), result
            run = result.unwrap()
            assert run.execution_status is ContextExecutionStatus.IDLE, (
                run.execution_error
            )
            context_id = ContextId(run.context_id)
            steps = await read_test_context_steps(store_root, context_id)
            assert len(steps) == len(turns), steps
            state = await host_server_state(app).services.runtime.snapshot(
                RuntimeContextId(str(run.context_id))
            )
            observation: JsonObject = {}
            for failure, index in _FAILING_STEPS.items():
                context = await read_test_run_step_context(
                    store_root,
                    context_id,
                    steps[index + 1].run_id,
                    steps[index + 1].step_id,
                )
                assert context.mailbox_items is not None
                terminal = state.steps_of(RunId(steps[index].run_id))[index].terminal
                assert terminal is not None and terminal.kind is StepTerminalKind.FAILED
                assert terminal.error is not None
                observation[failure] = {
                    "error": terminal.error.model_dump(mode="json"),
                    "calls": [
                        call.model_dump(mode="json") for call in steps[index].tool_calls
                    ],
                    "work": [
                        {"goal": item.goal, "phase": item.phase.value}
                        for item in state.work.items
                    ],
                    "replay": [
                        message.model_dump(mode="json")
                        for message in context.full_context
                    ],
                }

    return observation


async def _step_after(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> dict[str, object]:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _three_failures(attempt_root, monkeypatch),
    )
    read = observation[failure]
    assert isinstance(read, dict), failure
    return dict(read)


@pytest.mark.anyio
async def test_an_unexpected_exception_keeps_its_line_and_type(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = await _step_after(module_temp_root, monkeypatch, "key_error")
    error = observed["error"]
    assert isinstance(error, dict)
    assert error["category"] == "execution_failed"
    assert error["location"] == "agent_code:2"
    assert error["expected"] is False
    diagnostic = error["developer"]
    assert isinstance(diagnostic, dict)
    summary = diagnostic["summary"]
    assert isinstance(summary, str)
    assert summary.rsplit("\n", 1)[-1].partition(":")[0] == "KeyError"
    replay = observed["replay"]
    assert isinstance(replay, list)
    assert any(isinstance(row, dict) and row["role"] == "tool" for row in replay)


@pytest.mark.anyio
async def test_a_wait_on_a_completed_item_is_refused_without_restarting_it(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = await _step_after(module_temp_root, monkeypatch, "refused_wait")
    error = observed["error"]
    assert isinstance(error, dict)
    assert error["expected"] is True
    assert error["invoked_name"] == "work.item.wait"
    calls = observed["calls"]
    assert isinstance(calls, list)
    waits = [
        row
        for row in calls
        if isinstance(row, dict) and row["name"] == "work.item.wait"
    ]
    assert len(waits) == 1
    assert waits[0]["status"] == "failed"
    work = observed["work"]
    assert isinstance(work, list)
    assert any(
        isinstance(row, dict) and row["goal"] == _GOAL and row["phase"] == "completed"
        for row in work
    )


@pytest.mark.anyio
async def test_a_failed_check_retains_its_failed_call(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = await _step_after(module_temp_root, monkeypatch, "failed_check")
    error = observed["error"]
    assert isinstance(error, dict)
    assert error["category"] == "execution_failed", error
    assert error["location"] == "agent_code:1"
    calls = observed["calls"]
    assert isinstance(calls, list)
    assert any(
        isinstance(row, dict) and row["name"] == "verify" and row["status"] == "failed"
        for row in calls
    )
