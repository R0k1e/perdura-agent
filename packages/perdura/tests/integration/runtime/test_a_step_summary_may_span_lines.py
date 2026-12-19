"""A Step is executed whatever text accompanies its one execute_python call.

Drives real Runs over the full production stack (real HTTP host, real sandbox
subprocess, scripted inference server). Each Run's one Step is a completion
of its own shape, and each must run on its first completion:

- several lines of text beside a call whose code is a top-level ``return``;
  the Run succeeds with exactly that returned value (STEP-SUMMARY-001);
- no text beside the call; the Run succeeds and records no intent summary
  for the Step (REPLY-TEXT-002);
- a ``\\n`` the model under-escaped in the call's JSON ``code``, so the Python
  source holds a real line feed inside a quoted literal; the Step returns the
  string the escape denotes (QLB-REPAIR, QLB-RECORD).

The three Runs share one Host and run one after another.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import observed_once
from perdura.abi.json import JsonObject
from perdura.sdk import Client, ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SDKContextId
from returns.result import Success

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.xdist_group("completion-shapes"),
]

_MULTI_LINE_TEXT_THEN_RETURN = execute_python_turn(
    """The observation is in; this is the answer.
It has two fields.
Returning it now.""",
    """return {"answer": 42, "unit": "widgets"}""",
)

# Built directly: execute_python_turn refuses a turn without text, which is
# the completion shape this case is about.
_RETURN_WITHOUT_REPLY_TEXT = ExecutePythonTurn(
    summary="",
    code="""return {"answer": 42, "unit": "widgets"}""",
)

# The line feeds inside the two quoted literals are real characters in `code`,
# exactly what `json.loads` yields for a `\n` written where `\\n` was needed.
_RETURN_WITH_QUOTED_LINE_BREAKS = execute_python_turn(
    "The observation is in; returning the two-line answer.",
    'return {"text": "first line\nsecond line", "script": \'echo one\necho two\'}',
)

_SHAPES: dict[str, ExecutePythonTurn] = {
    "multi-line-text": _MULTI_LINE_TEXT_THEN_RETURN,
    "no-reply-text": _RETURN_WITHOUT_REPLY_TEXT,
    "quoted-line-break": _RETURN_WITH_QUOTED_LINE_BREAKS,
}


async def _shapes_observation(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    observation: JsonObject = {}
    async with scripted_inference(
        root, monkeypatch, tuple(_SHAPES.values())
    ) as inference:
        app = create_test_http_app(root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                for shape in _SHAPES:
                    before = inference.request_count
                    created_result = await client.contexts.create(
                        ContextCreateRequest(
                            instructions=f"return the answer ({shape})",
                            spec=ContextCreateSpec(
                                model_id="fake-model",
                                mcp_servers=(),
                            ),
                        ),
                        idempotency_key=IdempotencyKey(f"run:completion-{shape}"),
                    )
                    assert isinstance(created_result, Success), created_result
                    result = await wait_for_store_completion(
                        root, SDKContextId(created_result.unwrap().context_id)
                    )
                    assert isinstance(result, Success), result
                    run = result.unwrap()
                    observation[shape] = {
                        "outcome": run.status.value,
                        "error": None if run.error is None else repr(run.error),
                        "output": run.output,
                        "summary": _final_intent_summary(run),
                        "requests": inference.request_count - before,
                    }
    return observation


def _final_intent_summary(run: RunOutcome) -> str | None:
    final = next(
        (step for step in reversed(run.state.steps) if step.terminal is not None),
        None,
    )
    return (
        None
        if final is None or final.execution is None
        else final.execution.intent_summary
    )


async def _shape(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        "completion-shapes",
        lambda attempt_root: _shapes_observation(attempt_root, monkeypatch),
    )
    run = observation[shape]
    assert isinstance(run, dict)
    assert run["outcome"] == RunOutcomeStatus.RETURNED.value, run["error"]
    # One scripted turn and no retry: the Step ran on its first completion.
    assert run["requests"] == 1
    return run


@pytest.mark.anyio
async def test_a_step_with_multi_line_text_executes_and_its_return_ends_the_task(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _shape(module_temp_root, monkeypatch, "multi-line-text")
    assert run["output"] == {"answer": 42, "unit": "widgets"}


@pytest.mark.anyio
async def test_a_step_without_reply_text_executes_and_records_no_summary(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _shape(module_temp_root, monkeypatch, "no-reply-text")
    assert run["output"] == {"answer": 42, "unit": "widgets"}
    # A Run's summary is its final settled Step's recorded intent summary.
    assert run["summary"] is None


@pytest.mark.anyio
async def test_a_step_with_a_quoted_line_break_runs_and_returns_the_escaped_string(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _shape(module_temp_root, monkeypatch, "quoted-line-break")
    assert run["output"] == {
        "text": "first line\nsecond line",
        "script": "echo one\necho two",
    }
