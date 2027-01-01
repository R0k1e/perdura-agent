"""An inference on an Anthropic Messages route runs code where forcing a tool is refused.

Anthropic answers HTTP 400 ``tool_choice: type "tool" and "any" are not
supported for this model.`` for current models, and accepts tool choice
``auto``. Each route that speaks Anthropic Messages -- the Claude Code
subscription and LiteLLM's ``anthropic`` provider -- drives a real inference
through the public boundary against an endpoint that answers exactly that way,
and the Agent's code runs. A reply with text and no call ends the inference
without failing it, and a refused request leaves its status and the upstream's
own words in the Host log.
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
from helpers.context_completion import RunOutcomeStatus
from helpers.conversation_runs import converse, personal_context_id
from helpers.http_app import open_test_http_client, read_test_context_steps
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    write_scripted_models,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import execute_agent_program
from loguru import logger
from perdura.primitive.identities import ContextId
from PIL import Image

_FORCED_CHOICE_REFUSAL = (
    'tool_choice: type "tool" and "any" are not supported for this model.'
)
_CLAUDE_CODE_TOKEN = "claude-code-test-token"  # pragma: allowlist secret
# The CodeRun's last expression is its value; the reply after its result ends
# the inference.
_DONE_CODE = '"done"'
_DONE_TEXT = "Done."
# The native code tool, which `messages_reply` calls by default.
_CODE_TOOL = "code"


@dataclass
class _AnthropicEndpoint:
    """Answers Messages requests the way Anthropic answers current models.

    A code-tool request whose tool choice forces a tool is refused with HTTP
    400. Every other one is answered by the next scripted reply: a string is
    text without a call, ``None`` is the code that ends with "done". The
    request after that code's result is answered with text, which ends the
    inference.
    """

    replies: list[str | None] = field(default_factory=list)
    step_requests: int = 0
    refused: int = 0
    next_code: str | None = None
    done_served: bool = False
    step_payloads: list[dict[str, object]] = field(default_factory=list)

    def answer(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        tools = payload.get("tools") or []
        if not any(tool.get("name") == _CODE_TOOL for tool in tools):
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
        if self.done_served:
            return messages_reply(
                request, payload, sequence=self.step_requests, text=_DONE_TEXT
            )
        self.done_served = True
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
async def test_litellm_marks_the_sent_tail_across_inferences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    endpoint = _AnthropicEndpoint()
    await _configure(
        tmp_path,
        AnthropicModel(
            protocol="anthropic",
            model_name="claude-opus-5-5",
            api_base="https://anthropic.test",
        ),
        endpoint,
        monkeypatch,
    )
    async with open_lane_host(tmp_path) as host:
        context = await personal_context_id(host)
        await converse(host, context, "Count the invoices")
        await converse(host, context, "Check the total")
        for i in range(8):
            await converse(host, context, f"Invoice {i}")
    first, loop, second, *later = endpoint.step_payloads

    def blocks(payload: dict[str, object]) -> list[dict[str, object]]:
        messages = payload["messages"]
        assert isinstance(messages, list)
        return [block for message in messages for block in message["content"]]

    def markers(payload: dict[str, object]) -> list[int]:
        return [
            i for i, block in enumerate(blocks(payload)) if "cache_control" in block
        ]

    before, after = blocks(first), blocks(second)
    assert markers(first) == [0, len(before) - 2]
    assert markers(loop) == [*markers(first), len(before) - 1]
    assert markers(second) == [0, len(after) - 2]
    assert after[: len(before) - 2] == before[:-2]
    assert after[len(before) - 2]["text"] == before[-2]["text"]
    assert first["system"] == second["system"]
    assert first["tools"] == second["tools"]
    assert "Count the invoices" in str(before[-2])
    assert "Check the total" in str(after[-2])
    for following in later:
        current = blocks(following)
        assert markers(following) == [0, len(current) - 2]
        assert current[: len(after) - 2] == after[:-2]
        assert current[len(after) - 2]["text"] == after[-2]["text"]
        after = current


@pytest.mark.anyio
@pytest.mark.parametrize("model", _ROUTES)
async def test_an_inference_on_an_anthropic_route_runs_its_code(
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
    assert run.status is RunOutcomeStatus.RETURNED, run.error
    assert run.output == "done"
    assert endpoint.refused == 0
    assert endpoint.step_requests == 2


@pytest.mark.anyio
@pytest.mark.parametrize("model", _ROUTES)
async def test_an_inference_continues_after_a_tool_shows_a_picture(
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

    assert run.status is RunOutcomeStatus.RETURNED, run.error
    assert run.output == "done"
    assert endpoint.step_requests == 3
    # The request after the picture's CodeRun carries it.
    messages = endpoint.step_payloads[1]["messages"]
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
async def test_a_text_only_reply_ends_the_inference_without_failing_it(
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
    assert run.status is RunOutcomeStatus.RETURNED, run.error
    assert run.output is None
    assert endpoint.refused == 0
    assert endpoint.step_requests == 1


@pytest.mark.anyio
@pytest.mark.parametrize("code", ["", " \n\t"])
async def test_empty_code_is_refused_and_the_inference_goes_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
) -> None:
    store_root = tmp_path / "instance"
    endpoint = _AnthropicEndpoint(next_code=code)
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
    assert run.status is RunOutcomeStatus.RETURNED, run.error
    assert run.output == "done"
    # The empty code is refused at its turn and submits no CodeRun.
    assert len(steps) == 1
    assert steps[-1].error is None
    assert [turn.code_run_id is not None for turn in run.state.turns] == [
        False,
        True,
        False,
    ]
    assert endpoint.step_requests == 3
    # The model is told the refused answer did not run, and why.
    refusals = _refusal_sentences(endpoint.step_payloads[1])
    assert refusals
    assert all(sentence.strip() for sentence in refusals)
    assert _refusal_sentences(endpoint.step_payloads[-1]) == refusals


def _refusal_sentences(payload: dict[str, object]) -> list[str]:
    """The reasons a request carries for answers that did not run."""

    sentences: list[str] = []
    for text in _payload_texts(payload.get("messages")):
        try:
            told = json.loads(text)
        except ValueError:
            continue
        if isinstance(told, dict) and told.get("outcome") == "not run":
            sentences.append(str(told.get("error", "")))
    return sentences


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
