"""A CodeRun is executed whatever text accompanies its one execute_python call.

Drives real inferences over the full production stack (real HTTP host, real
sandbox subprocess, scripted inference server). Each inference's one code call
is a completion of its own shape, and each must run on its first completion:

- several lines of text beside a call whose code ends in a bare expression;
  the inference succeeds with exactly that value (STEP-SUMMARY-001);
- no text beside the call; the inference succeeds (REPLY-TEXT-002);
- a ``\\n`` the model under-escaped in the call's JSON ``code``, so the Python
  source holds a real line feed inside a quoted literal; the CodeRun ends with
  the string the escape denotes (QLB-REPAIR, QLB-RECORD).

The three inferences share one Host and run one after another.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    NATIVE_REPORT_RETURN_MARKER,
    ExecutePythonTurn,
    execute_python_turn,
    return_expression,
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
    return_expression('{"answer": 42, "unit": "widgets"}'),
)

# Built directly: execute_python_turn refuses a turn without text, which is
# the completion shape this case is about.
_RETURN_WITHOUT_REPLY_TEXT = ExecutePythonTurn(
    summary="",
    code=return_expression('{"answer": 42, "unit": "widgets"}'),
)

# The line feeds inside the two quoted literals are real characters in `code`,
# exactly what `json.loads` yields for a `\n` written where `\\n` was needed.
_RETURN_WITH_QUOTED_LINE_BREAKS = execute_python_turn(
    "The observation is in; returning the two-line answer.",
    '{"text": "first line\nsecond line", "script": \'echo one\necho two\'}'
    f"  # {NATIVE_REPORT_RETURN_MARKER}",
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
                        "requests": inference.request_count - before,
                    }
    return observation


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
    # One scripted turn and no retry: the code ran on its first completion, and
    # the one request after it reads the value and ends the inference.
    assert run["requests"] == 2
    return run


@pytest.mark.anyio
async def test_a_call_with_multi_line_text_executes_and_its_value_ends_the_task(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _shape(module_temp_root, monkeypatch, "multi-line-text")
    assert run["output"] == {"answer": 42, "unit": "widgets"}


@pytest.mark.anyio
async def test_a_call_without_reply_text_executes(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _shape(module_temp_root, monkeypatch, "no-reply-text")
    assert run["output"] == {"answer": 42, "unit": "widgets"}


@pytest.mark.anyio
async def test_a_call_with_a_quoted_line_break_runs_and_ends_with_the_escaped_string(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await _shape(module_temp_root, monkeypatch, "quoted-line-break")
    assert run["output"] == {
        "text": "first line\nsecond line",
        "script": "echo one\necho two",
    }
