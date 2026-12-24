"""A provider sends what the conversation holds and reads all of the reply.

What it cannot carry in either direction ends the request; it is never left out
while the model, or the Agent, is told nothing.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import httpx
import pypdfium2 as pdfium
import pytest
from helpers.network_egress import configured_transport_egress
from perdura.abi.plugin.file_shown import FileShownFact, media_ref_for_file_shown
from perdura.abi.plugin.provider import (
    ILLMService,
    LLMMessage,
    ModelCompletion,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    ProviderInferenceConfig,
    ProviderModelConfig,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.claude_code_provider.service import (
    CLAUDE_CODE_PROVIDER,
    ClaudeCodeSubscriptionService,
    HttpxClaudeCodeMessagesClient,
)
from perdura.plugins.builtin.litellm.service import LiteLLMService
from perdura.plugins.builtin.openai_codex_provider.credentials import CodexCredentials
from perdura.plugins.builtin.openai_codex_provider.identity import OPENAI_CODEX_PROVIDER
from perdura.plugins.builtin.openai_codex_provider.service import (
    CodexSubscriptionService,
    HttpxCodexResponsesClient,
)
from perdura.primitive.identities import ResourceId
from reportlab.pdfgen import canvas
from returns.result import Result

pytestmark = pytest.mark.contract_family("runtime.provider")

_MODEL = "model"


class _Login:
    def resolve_credentials(
        self, model_config: ProviderModelConfig
    ) -> CodexCredentials:
        del model_config
        return CodexCredentials(access_token="token")  # pragma: allowlist secret

    def resolve_access_token(self, model_config: ProviderModelConfig) -> str:
        del model_config
        return "token"


class _Upstream:
    """One subscription endpoint answering every request with the same stream."""

    def __init__(self, *lines: str) -> None:
        self.bodies: list[dict[str, object]] = []
        self._text = "".join(f"data: {line}\n\n" for line in lines)

    def _receive(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.loads(request.content))
        return httpx.Response(200, text=self._text)

    def service(self, provider: str) -> ILLMService:
        config = ProviderInferenceConfig(
            default_model_id=_MODEL,
            seed=0,
            models={
                _MODEL: ProviderModelConfig(
                    model_name="served-model",
                    provider=provider,
                    stream=True,
                    api_key="test-key",  # pragma: allowlist secret
                )
            },
        )
        egress = configured_transport_egress(httpx.MockTransport(self._receive))
        if provider == OPENAI_CODEX_PROVIDER:
            return CodexSubscriptionService(
                config, _MODEL, HttpxCodexResponsesClient(egress), _Login()
            )
        if provider == CLAUDE_CODE_PROVIDER:
            return ClaudeCodeSubscriptionService(
                config,
                _MODEL,
                _Login(),
                http_client=HttpxClaudeCodeMessagesClient(egress),
            )
        return LiteLLMService(config, _MODEL)


async def _complete(
    service: ILLMService, messages: list[LLMMessage]
) -> Result[ModelCompletion, ProviderError]:
    return await service.complete(
        messages,
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=_MODEL,
        request_kwargs={},
    )


def _claude_events(text: str) -> tuple[str, ...]:
    return tuple(
        json.dumps(event)
        for event in (
            {
                "type": "message_start",
                "message": {"id": "m", "usage": {"input_tokens": 9}},
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 4},
            },
            {"type": "message_stop"},
        )
    )


def _codex_events(text: str) -> tuple[str, ...]:
    usage = {"input_tokens": 9, "output_tokens": 4, "total_tokens": 13}
    return tuple(
        json.dumps(event)
        for event in (
            {
                "type": "response.in_progress",
                "response": {"id": "r", "usage": {"input_tokens": 9}},
            },
            {"type": "response.output_text.delta", "delta": text},
            {
                "type": "response.completed",
                "response": {"id": "r", "output": [], "usage": usage},
            },
        )
    )


@pytest.mark.parametrize(
    ("provider", "events"),
    [
        (CLAUDE_CODE_PROVIDER, _claude_events("half")),
        (OPENAI_CODEX_PROVIDER, _codex_events("half")),
    ],
)
async def test_a_damaged_stream_event_ends_the_attempt(
    provider: str, events: tuple[str, ...]
) -> None:
    """The rest of the stream is complete, so skipping it would read as an answer."""

    damaged = '{"type":"content_block_delta","delta":{"te'
    upstream = _Upstream(events[0], damaged, *events[1:])

    result = await _complete(
        upstream.service(provider), [{"role": "user", "content": "hello"}]
    )

    error = result.failure()
    assert error.code is ProviderErrorCode.TRANSPORT_FAILED
    assert error.category is ProviderErrorCategory.TRANSPORT
    assert error.provider_called is True


async def test_a_damaged_stream_event_keeps_the_usage_already_reported() -> None:
    events = _claude_events("half")
    upstream = _Upstream(events[0], "{", *events[1:])

    result = await _complete(
        upstream.service(CLAUDE_CODE_PROVIDER), [{"role": "user", "content": "hello"}]
    )

    usage = result.failure().usage
    assert usage is not None
    assert usage.input_tokens == 9


_UNREADABLE: dict[str, object] = {"type": "hologram", "data": "x"}


@pytest.mark.parametrize("role", ["system", "user", "assistant", "tool"])
@pytest.mark.parametrize(
    "provider", [CLAUDE_CODE_PROVIDER, OPENAI_CODEX_PROVIDER, "responses"]
)
async def test_content_a_provider_cannot_send_is_refused_before_the_call(
    provider: str, role: str
) -> None:
    upstream = _Upstream()
    unreadable: LLMMessage = {
        "role": role,
        "content": [{"type": "text", "text": "look"}, _UNREADABLE],
    }
    if role == "tool":
        unreadable["tool_call_id"] = "call-1"

    result = await _complete(
        upstream.service(provider), [{"role": "user", "content": "hi"}, unreadable]
    )

    assert result.failure().provider_called is False
    assert upstream.bodies == []


async def test_a_picture_in_an_assistant_turn_is_refused_by_claude_code() -> None:
    upstream = _Upstream()
    picture: dict[str, object] = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"},
    }

    result = await _complete(
        upstream.service(CLAUDE_CODE_PROVIDER),
        [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [picture]},
        ],
    )

    assert result.failure().provider_called is False
    assert upstream.bodies == []


def _shown_pdf(
    tmp_path: Path, pages: tuple[str, ...], *, page: int
) -> tuple[bytes, dict[str, object]]:
    """The bytes of a PDF and the media block `file.show` records for its page."""

    workdir = tmp_path / "tasks" / "task-1" / "workdir"
    workdir.mkdir(parents=True)
    path = workdir / "report.pdf"
    drawing = canvas.Canvas(str(path))
    for text in pages:
        drawing.drawString(72, 700, text)
        drawing.showPage()
    drawing.save()
    source = path.read_bytes()
    block = media_ref_for_file_shown(
        FileShownFact(
            path=str(path),
            filename=path.name,
            media_type="application/pdf",
            sha256=hashlib.sha256(source).hexdigest(),
            page=page,
            page_count=len(pages),
            source_path=str(path),
            resource_id=ResourceId("resource:shown"),
            resource_path=str(path),
        )
    )
    assert block is not None
    return source, block.model_dump()


def _page_texts(data: bytes) -> list[str]:
    document = pdfium.PdfDocument(data)
    try:
        return [
            document[index].get_textpage().get_text_range().strip()
            for index in range(len(document))
        ]
    finally:
        document.close()


async def _claude_content(
    block: dict[str, object], *, in_tool_result: bool
) -> list[dict[str, object]]:
    """The blocks Claude Code sent for one shown file."""

    upstream = _Upstream(*_claude_events("read"))
    shown: list[dict[str, object]] = [{"type": "text", "text": "report"}, block]
    messages: list[LLMMessage] = [{"role": "user", "content": shown}]
    if in_tool_result:
        call: dict[str, object] = {
            "id": "call-1",
            "type": "function",
            "function": {"name": "execute_python", "arguments": "{}"},
        }
        messages = [
            {"role": "user", "content": "open it"},
            {"role": "assistant", "content": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "call-1", "content": shown},
        ]
    result = await _complete(upstream.service(CLAUDE_CODE_PROVIDER), messages)
    assert result.unwrap().content == "read"
    (body,) = upstream.bodies
    sent = body["messages"]
    assert isinstance(sent, list)
    content = sent[-1]["content"]
    if in_tool_result:
        (tool_result,) = content
        content = tool_result["content"]
    return content


@pytest.mark.parametrize("in_tool_result", [False, True], ids=["user", "tool-result"])
async def test_claude_code_receives_the_shown_page_of_a_pdf(
    tmp_path: Path, in_tool_result: bool
) -> None:
    _source, block = _shown_pdf(tmp_path, ("alpha", "bravo", "charlie"), page=2)

    text, document = await _claude_content(block, in_tool_result=in_tool_result)

    assert text["text"] == "report"
    source = document["source"]
    assert isinstance(source, dict)
    assert (document["type"], source["type"], source["media_type"]) == (
        "document",
        "base64",
        "application/pdf",
    )
    assert _page_texts(base64.b64decode(source["data"])) == ["bravo"]


async def test_claude_code_receives_a_one_page_pdf_as_it_is(tmp_path: Path) -> None:
    source, block = _shown_pdf(tmp_path, ("alpha",), page=1)

    _text, document = await _claude_content(block, in_tool_result=False)

    assert document == {
        "type": "document",
        "source": {
            "type": "base64",
            "media_type": "application/pdf",
            "data": base64.b64encode(source).decode(),
        },
    }


async def test_claude_code_is_told_of_a_pdf_that_cannot_be_prepared(
    tmp_path: Path,
) -> None:
    """A conversation that shows a damaged PDF goes on, and says what is missing."""

    _source, block = _shown_pdf(tmp_path, ("alpha", "bravo"), page=2)
    damaged = b"%PDF-1.4 damaged"
    Path(str(block["path"])).write_bytes(damaged)
    block["sha256"] = hashlib.sha256(damaged).hexdigest()

    _text, notice = await _claude_content(block, in_tool_result=False)

    assert notice["type"] == "text"
    assert "report.pdf" in str(notice["text"])
