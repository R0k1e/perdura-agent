"""A Step on an Anthropic Messages route runs code where forcing a tool is refused.

Anthropic answers HTTP 400 ``tool_choice: type "tool" and "any" are not
supported for this model.`` for current models, and accepts tool choice
``auto``. Each route that speaks Anthropic Messages -- the Claude Code
subscription and LiteLLM's ``anthropic`` provider -- drives a real Run through
the public boundary against an endpoint that answers exactly that way, and the
Agent's code runs. A reply with text and no call is told to the Agent rather
than failing the Run, and a refused request leaves its status and the
upstream's own words in the Host log.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.anthropic_messages_endpoint import (
    AnthropicModel,
    messages_refusal,
    messages_reply,
    route_messages_to,
)
from helpers.http_app import open_test_http_client, read_test_context_steps
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    write_scripted_models,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import execute_agent_program
from loguru import logger
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextExecutionStatus
from PIL import Image

pytestmark = pytest.mark.contract_family("runtime.provider")

_FORCED_CHOICE_REFUSAL = (
    'tool_choice: type "tool" and "any" are not supported for this model.'
)
_CLAUDE_CODE_TOKEN = "claude-code-test-token"  # pragma: allowlist secret
_DONE_CODE = 'return "done"'


@dataclass
class _AnthropicEndpoint:
    """Answers Messages requests the way Anthropic answers current models.

    A Step request whose tool choice forces a tool is refused with HTTP 400.
    Every other Step request is answered by the next scripted reply: a string
    is text without a call, ``None`` is the code that returns.
    """

    replies: list[str | None] = field(default_factory=list)
    step_requests: int = 0
    refused: int = 0
    next_code: str | None = None
    step_payloads: list[dict[str, object]] = field(default_factory=list)

    def answer(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        tools = payload.get("tools") or []
        if not any(tool.get("name") == "execute_python" for tool in tools):
            return messages_reply(
                request, payload, sequence=self.step_requests, text="Anthropic step"
            )
        choice = payload.get("tool_choice") or {}
        if choice.get("type") in {"any", "tool"}:
            self.refused += 1
            return messages_refusal(request, _FORCED_CHOICE_REFUSAL)
        self.step_requests += 1
        self.step_payloads.append(payload)
        scripted = self.replies.pop(0) if self.replies else None
        if scripted is not None:
            return messages_reply(
                request, payload, sequence=self.step_requests, text=scripted
            )
        if self.next_code is not None:
            code = self.next_code
            self.next_code = None
            return messages_reply(
                request, payload, sequence=self.step_requests, code=code
            )
        return messages_reply(
            request, payload, sequence=self.step_requests, code=_DONE_CODE
        )


_ROUTES = [
    pytest.param(
        AnthropicModel(protocol="claude-code", model_name="claude-opus-5-5"),
        id="claude-code-subscription",
    ),
    pytest.param(
        AnthropicModel(
            protocol="anthropic",
            model_name="claude-opus-5-5",
            api_base="https://anthropic.test",
        ),
        id="litellm-anthropic",
    ),
]


async def _configure(
    store_root: Path,
    model: AnthropicModel,
    endpoint: _AnthropicEndpoint,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", _CLAUDE_CODE_TOKEN)
    monkeypatch.setenv("ANTHROPIC_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    await write_scripted_models(store_root, 0, (model,))
    route_messages_to(lambda request: endpoint.answer(request), monkeypatch)


@pytest.mark.anyio
@pytest.mark.parametrize("model", _ROUTES)
async def test_a_step_on_an_anthropic_route_runs_its_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: AnthropicModel,
) -> None:
    store_root = tmp_path / "instance"
    endpoint = _AnthropicEndpoint()
    await _configure(store_root, model, endpoint, monkeypatch)
    async with open_test_http_client(store_root) as client:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(client, "print the marker")
    assert run.execution_status is ContextExecutionStatus.IDLE, run.error
    assert run.output == "done"
    assert endpoint.refused == 0
    assert endpoint.step_requests == 1


@pytest.mark.anyio
@pytest.mark.parametrize("model", _ROUTES)
async def test_a_run_continues_after_a_tool_shows_a_picture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: AnthropicModel
) -> None:
    chart = tmp_path / "chart.png"
    Image.new("RGB", (8, 8), "red").save(chart)
    data = chart.read_bytes()
    endpoint = _AnthropicEndpoint(
        next_code=f"""from pathlib import Path

chart_path = Path(me.workspace) / "chart.png"
chart_path.write_bytes({data!r})
await show(path=str(chart_path))
"""
    )
    store_root = tmp_path / "instance"
    await _configure(store_root, model, endpoint, monkeypatch)
    async with open_test_http_client(store_root) as client:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(client, "Show a chart and return done")

    assert run.execution_status is ContextExecutionStatus.IDLE, run.error
    assert run.output == "done"
    assert endpoint.step_requests == 2
    messages = endpoint.step_payloads[-1]["messages"]
    assert isinstance(messages, list)
    pictures = [
        block
        for message in messages
        for result in message["content"]
        if isinstance(message["content"], list)
        if result.get("type") == "tool_result"
        for block in result["content"]
        if isinstance(result["content"], list)
        if block.get("type") == "image"
    ]
    assert [picture["source"]["data"] for picture in pictures] == [
        base64.b64encode(data).decode("ascii")
    ]


@pytest.mark.anyio
async def test_a_text_only_reply_is_told_to_the_agent_and_the_run_goes_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    endpoint = _AnthropicEndpoint(replies=["I will print the marker next."])
    await _configure(
        store_root,
        AnthropicModel(protocol="claude-code", model_name="claude-opus-5-5"),
        endpoint,
        monkeypatch,
    )
    async with open_test_http_client(store_root) as client:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(client, "print the marker")
    assert run.execution_status is ContextExecutionStatus.IDLE, run.error
    assert run.output == "done"
    assert endpoint.refused == 0
    assert endpoint.step_requests == 2


@pytest.mark.anyio
@pytest.mark.parametrize("code", ["", " \n\t"])
async def test_a_text_reply_then_empty_code_is_refused_and_the_run_goes_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
) -> None:
    store_root = tmp_path / "instance"
    endpoint = _AnthropicEndpoint(replies=["result"], next_code=code)
    await _configure(
        store_root,
        AnthropicModel(protocol="claude-code", model_name="claude-opus-5-5"),
        endpoint,
        monkeypatch,
    )
    async with open_test_http_client(store_root) as client:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(client, "return done")
        steps = await read_test_context_steps(store_root, ContextId(run.context_id))
    assert run.execution_status is ContextExecutionStatus.IDLE, run.error
    assert run.output == "done"
    errors = [step.error for step in steps if step.error is not None]
    assert len(steps) == 2
    assert len(errors) == 1
    assert steps[-1].error is None
    assert all(error.strip() for error in errors)
    assert endpoint.step_requests == 3
    refusal_sentences: list[str] = []
    for payload in endpoint.step_payloads[1:]:
        for text in _payload_texts(payload.get("messages")):
            for line in text.splitlines():
                if line.startswith("gist = "):
                    gist = json.loads(line.removeprefix("gist = "))
                    if "error_sentence" in gist:
                        refusal_sentences.append(gist["error_sentence"])
                elif line.startswith("error: "):
                    refusal_sentences.append(line.removeprefix("error: "))
    assert refusal_sentences
    assert all(sentence.strip() for sentence in refusal_sentences)
    tool_errors = [
        line.removeprefix("error: ")
        for text in _payload_texts(endpoint.step_payloads[-1].get("messages"))
        for line in text.splitlines()
        if line.startswith("error: ")
    ]
    assert tool_errors
    assert all(sentence.strip() for sentence in tool_errors)


def _payload_texts(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [text for item in value for text in _payload_texts(item)]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _payload_texts(item)]
    return []


@pytest.mark.anyio
async def test_a_refused_request_leaves_the_upstream_words_in_the_host_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    endpoint = _AnthropicEndpoint()
    await _configure(
        store_root,
        AnthropicModel(protocol="claude-code", model_name="claude-opus-5-5"),
        endpoint,
        monkeypatch,
    )

    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": f"unknown field; token {_CLAUDE_CODE_TOKEN} refused",
                },
            },
            request=request,
        )

    monkeypatch.setattr(endpoint, "answer", refuse)
    lines: list[str] = []
    sink = logger.add(lines.append, level="WARNING", format="{message}")
    try:
        async with open_test_http_client(store_root) as client:
            with (
                anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                pytest.raises(AssertionError, match="work failed"),
            ):
                await execute_agent_program(client, "print the marker")
    finally:
        logger.remove(sink)
    failures = [line for line in lines if "provider inference failed" in line]
    assert failures
    assert "status=400" in failures[0]
    assert "unknown field; token *** refused" in failures[0]
    assert all(_CLAUDE_CODE_TOKEN not in line for line in lines)
