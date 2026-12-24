"""Behavior tests for litellm's registry-driven media renderer.

`LiteLLMService._build_generation_kwargs` decides whether a `media_ref` block
reaches the provider through `MediaCapabilityRegistry`/`MediaPresentationPlanner`,
the one declared provider capability authority, not a hardcoded
`media_type.startswith("image/")` check.
These tests exercise the concrete litellm wire shapes (`image_url`,
`video_url`) that renderer now produces, driven by real declared provider
capability rather than a bespoke type check.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import anyio
import pypdfium2 as pdfium
import pytest
from helpers.config_service import build_test_runtime_config
from helpers.mock_provider import ChatSdkStream
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.file_shown import FileShownFact, media_ref_for_file_shown
from perdura.abi.plugin.media_delivery import MEDIA_HISTORY_KEY
from perdura.abi.plugin.provider import (
    AnthropicCacheBoundaryKind,
    LLMMessage,
    ModelToolCall,
    NativeToolChoicePolicy,
    PromptCacheBoundary,
    PromptCacheDirective,
    ProviderErrorCategory,
    ProviderErrorCode,
    apply_anthropic_prompt_cache_directive,
    fingerprint_prompt_cache_prefix,
    fingerprint_prompt_cache_retained_tail,
)
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.inference.registry import project_provider_config
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm import service as service_module
from perdura.plugins.builtin.litellm.sdk import bind as _litellm_bind
from perdura.plugins.builtin.litellm.service import LiteLLMService
from perdura.primitive.identities import ResourceId
from reportlab.pdfgen import canvas

OutputItemDoneEvent = _litellm_bind("litellm.types.llms.openai", "OutputItemDoneEvent")
ResponsesAPIStreamEvents = _litellm_bind(
    "litellm.types.llms.openai", "ResponsesAPIStreamEvents"
)


def _config(
    *,
    provider: str,
    api_base: str | None = None,
    default_model_id: str = "test-model",
    supports_image_input: bool | None = None,
    supports_pdf_input: bool | None = None,
) -> ExperimentConfig:
    return ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id=default_model_id,
        models={
            default_model_id: ModelConfig(
                model_name=default_model_id,
                provider=provider,
                api_base=api_base,
                supports_image_input=supports_image_input,
                supports_pdf_input=supports_pdf_input,
            )
        },
    )


def _service(
    *,
    provider: str,
    api_base: str | None = None,
    default_model_id: str = "test-model",
    supports_image_input: bool | None = None,
    supports_pdf_input: bool | None = None,
) -> LiteLLMService:
    config = _config(
        provider=provider,
        api_base=api_base,
        default_model_id=default_model_id,
        supports_image_input=supports_image_input,
        supports_pdf_input=supports_pdf_input,
    )
    return LiteLLMService(project_provider_config(config, {}), default_model_id)


def _media_ref_message(block: dict[str, object]) -> list[LLMMessage]:
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look at this"},
                block,
            ],
        }
    ]


def _anthropic_cache_fixture() -> tuple[list[LLMMessage], PromptCacheDirective]:
    """A minimal three-message Anthropic-shaped request carrying all three
    `PromptCacheDirective` boundaries: routing and extended each end inside
    message index 1, at different offsets, and retained-tail ends at the
    whole of message index 2 -- the shape PROMPT-TAIL-002 generalizes
    `apply_anthropic_prompt_cache_directive` to realize."""

    system_content = "stable system instructions"
    routing_prefix = "[Task]\nresident task"
    message_one = routing_prefix + "\n\n[Code History]\nhistory body"
    message_two = "retained turn completion text"
    messages: list[LLMMessage] = [
        {"role": "system", "content": system_content},
        {"role": "user", "content": message_one},
        {"role": "assistant", "content": message_two},
    ]
    routing_fingerprint = fingerprint_prompt_cache_prefix(
        system_role="system",
        system_content=system_content,
        first_user_prefix=routing_prefix,
    )
    extended_fingerprint = fingerprint_prompt_cache_prefix(
        system_role="system",
        system_content=system_content,
        first_user_prefix=message_one,
    )
    retained_tail_fingerprint = fingerprint_prompt_cache_retained_tail(
        system_role="system",
        system_content=system_content,
        messages_through_boundary=(
            ("user", message_one),
            ("assistant", message_two),
        ),
    )
    directive = PromptCacheDirective(
        message_index=1,
        content_characters=len(routing_prefix),
        fingerprint=routing_fingerprint,
        extended=PromptCacheBoundary(
            message_index=1,
            content_characters=len(message_one),
            fingerprint=extended_fingerprint,
        ),
        retained_tail=PromptCacheBoundary(
            message_index=2,
            content_characters=len(message_two),
            fingerprint=retained_tail_fingerprint,
        ),
    )
    return messages, directive


def test_apply_anthropic_prompt_cache_directive_realizes_every_requested_boundary() -> (
    None
):
    """PROMPT-TAIL-002: one call realizes routing, extended, and
    retained-tail together, each as its own `cache_control` marker,
    splitting message index 1 into two blocks only because both the routing
    and extended boundaries fall inside it -- the multi-boundary capability
    LiteLLM's own anthropic call site (below) does not yet ask for."""

    messages, directive = _anthropic_cache_fixture()

    marked = apply_anthropic_prompt_cache_directive(
        messages,
        directive,
        realize=frozenset(
            {
                AnthropicCacheBoundaryKind.ROUTING,
                AnthropicCacheBoundaryKind.EXTENDED,
                AnthropicCacheBoundaryKind.RETAINED_TAIL,
            }
        ),
    )

    first_user_blocks = marked[1]["content"]
    assert isinstance(first_user_blocks, list)
    assert len(first_user_blocks) == 2
    assert first_user_blocks[0]["cache_control"] == {"type": "ephemeral"}
    assert first_user_blocks[1]["cache_control"] == {"type": "ephemeral"}
    text_parts: list[str] = []
    for block in first_user_blocks:
        text = block["text"]
        assert isinstance(text, str)
        text_parts.append(text)
    assert "".join(text_parts) == messages[1]["content"]

    assistant_blocks = marked[2]["content"]
    assert isinstance(assistant_blocks, list)
    assert len(assistant_blocks) == 1
    assert assistant_blocks[0]["cache_control"] == {"type": "ephemeral"}
    assert assistant_blocks[0]["text"] == messages[2]["content"]
    # Neither cache_control marker moved: the exact same text, split at the
    # exact same offsets, just relabeled with the marker attached.
    assert marked[0] == messages[0]


@pytest.mark.asyncio
async def test_litellm_anthropic_path_realizes_no_extended_or_retained_tail() -> None:
    """LiteLLM's anthropic call site declares the routing boundary and the
    block before the latest assistant as its route capability: a directive
    that also carries extended and retained-tail boundaries produces only
    the routing marker and the marker ending message index 1."""

    messages, directive = _anthropic_cache_fixture()
    service = _service(provider="anthropic")

    completion_kwargs = await _sent_request(
        service,
        list(messages),
        temperature=0.0,
        kwargs={"prompt_cache_directive": directive},
        timeout=60.0,
    )

    assert json.dumps(
        completion_kwargs["messages"], separators=(",", ":")
    ).encode() == (
        b'[{"role":"system","content":"stable system instructions"},'
        rb'{"role":"user","content":[{"type":"text","text":"[Task]\nresident task",'
        b'"cache_control":{"type":"ephemeral"}},{"type":"text",'
        rb'"text":"\n\n[Code History]\nhistory body",'
        b'"cache_control":{"type":"ephemeral"}}]},'
        b'{"role":"assistant","content":"retained turn completion text"}]'
    )


@pytest.mark.asyncio
async def test_litellm_anthropic_path_marks_the_block_before_the_latest_call() -> None:
    """In a tool loop the LiteLLM anthropic route also marks the last block
    before the latest assistant call, besides the routing prefix."""

    system_content = "stable system instructions"
    first_user = "[Task]\nresident task"

    def call(step: int) -> LLMMessage:
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": f"call-{step}",
                    "type": "function",
                    "function": {"name": "execute_python", "arguments": "{}"},
                }
            ],
        }

    messages: list[LLMMessage] = [
        {"role": "system", "content": system_content},
        {"role": "user", "content": first_user},
        call(1),
        {"role": "tool", "content": "1", "tool_call_id": "call-1"},
        {"role": "user", "content": "step 1"},
        call(2),
        {"role": "tool", "content": "2", "tool_call_id": "call-2"},
        {"role": "user", "content": "step 2"},
    ]
    directive = PromptCacheDirective(
        message_index=1,
        content_characters=len(first_user),
        fingerprint=fingerprint_prompt_cache_prefix(
            system_role="system",
            system_content=system_content,
            first_user_prefix=first_user,
        ),
    )

    completion_kwargs = await _sent_request(
        _service(provider="anthropic"),
        messages,
        temperature=0.0,
        kwargs={"prompt_cache_directive": directive},
        timeout=60.0,
    )

    sent = completion_kwargs["messages"]
    marked = [
        index
        for index, message in enumerate(sent)
        if "cache_control" in message
        or (
            isinstance(message["content"], list)
            and any("cache_control" in block for block in message["content"])
        )
    ]
    assert marked == [1, 4]
    assert sent[4]["content"] == [
        {"type": "text", "text": "step 1", "cache_control": {"type": "ephemeral"}}
    ]


@pytest.mark.asyncio
async def test_image_media_ref_resolves_to_a_real_image_url_block(
    tmp_path: Path,
) -> None:
    """Regression guard: an image `media_ref` for a provider that declares
    `DIRECT_IMAGE` capability (litellm's `anthropic` provider_name) still
    resolves to litellm's own `image_url` shape, real bytes base64-encoded
    verbatim -- unchanged behavior, now reached through the registry."""

    image_path = tmp_path / "photo.png"
    image_bytes = b"\x89PNG\r\n\x1a\nfake-photo-payload"
    image_path.write_bytes(image_bytes)

    service = _service(provider="anthropic")
    messages = _media_ref_message(
        {
            "type": "media_ref",
            "path": str(image_path),
            "filename": "photo.png",
            "media_type": "image/png",
            "sha256": "a" * 64,
            "source_path": str(image_path),
            "resource_id": "resource:shown",
        }
    )

    completion_kwargs = await _sent_request(
        service, messages, temperature=0.0, kwargs={}, timeout=60.0
    )

    content = completion_kwargs["messages"][0]["content"]
    image_block = content[1]
    assert image_block["type"] == "image_url"
    expected_url = (
        f"data:image/png;base64,{base64.b64encode(image_bytes).decode('ascii')}"
    )
    assert image_block["image_url"]["url"] == expected_url


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["source_path", "resource_id"])
@pytest.mark.parametrize("invalid", [None, ""])
async def test_declared_media_requires_recorded_resource_provenance(
    tmp_path: Path, field: str, invalid: str | None
) -> None:
    image_path = tmp_path / "shown.png"
    image_path.write_bytes(b"shown image")
    block = {
        "type": "media_ref",
        "path": str(image_path),
        "filename": "shown.png",
        "media_type": "image/png",
        "sha256": "a" * 64,
        "source_path": str(image_path),
        "resource_id": "resource:shown",
    }
    if invalid is None:
        block.pop(field)
    else:
        block[field] = invalid
    service = _service(provider="anthropic")
    with pytest.raises(ValueError):
        await service.complete(
            _media_ref_message(block),
            deadline=create_local_deadline(60),
            stream_idle_timeout_seconds=60,
            model_name=service.model_name,
        )


@pytest.mark.asyncio
async def test_chat_generation_kwargs_force_required_single_step_tool() -> None:
    service = _service(provider="openai")

    completion_kwargs = await _sent_request(
        service,
        [{"role": "user", "content": "run it"}],
        temperature=0.0,
        kwargs={
            "tools": [
                {
                    "type": "function",
                    "name": "execute_python",
                    "parameters": {"type": "object"},
                }
            ],
            "native_tool_choice_policy": NativeToolChoicePolicy.REQUIRED_SINGLE,
        },
        timeout=60.0,
    )

    assert completion_kwargs["tool_choice"] == "required"
    assert completion_kwargs["parallel_tool_calls"] is False


def _pdf_text(data: bytes) -> str:
    document = pdfium.PdfDocument(data)
    try:
        return "\n".join(
            document[index].get_textpage().get_text_range()
            for index in range(len(document))
        )
    finally:
        document.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("page", (1, 2))
async def test_native_pdf_media_ref_is_a_file_part_holding_only_the_shown_page(
    tmp_path: Path, page: int
) -> None:
    """litellm's `anthropic` is offered the native PDF as litellm's own `file`
    content part, which litellm translates onto the Anthropic wire. The part
    carries a PDF holding the shown page and no other."""

    service = _service(provider="anthropic")
    media_ref = _two_page_pdf_media_ref(tmp_path, page=page)
    messages = _media_ref_message(media_ref)

    completion_kwargs = await _sent_request(
        service, messages, temperature=0.0, kwargs={}, timeout=60.0
    )

    content = completion_kwargs["messages"][0]["content"]
    assert [block["type"] for block in content] == ["text", "file"]
    file_part = content[1]["file"]
    prefix = "data:application/pdf;base64,"
    assert file_part["file_data"].startswith(prefix)
    sent = base64.b64decode(file_part["file_data"].removeprefix(prefix))
    text = _pdf_text(sent)
    shown, other = ("first", "second") if page == 1 else ("second", "first")
    assert f"{shown} page text" in text
    assert f"{other} page text" not in text
    assert file_part["filename"] == "report.pdf"


@pytest.mark.asyncio
async def test_a_native_pdf_selecting_every_page_is_sent_as_it_is(
    tmp_path: Path,
) -> None:
    service = _service(provider="anthropic")
    media_ref = _two_page_pdf_media_ref(tmp_path, page=1)
    media_ref["page_count"] = 1
    messages = _media_ref_message(media_ref)

    completion_kwargs = await _sent_request(
        service, messages, temperature=0.0, kwargs={}, timeout=60.0
    )

    file_part = completion_kwargs["messages"][0]["content"][1]["file"]
    encoded = base64.b64encode(Path(str(media_ref["path"])).read_bytes()).decode()
    assert file_part["file_data"] == f"data:application/pdf;base64,{encoded}"


def _two_page_pdf_media_ref(tmp_path: Path, *, page: int) -> dict[str, object]:
    workdir = tmp_path / "tasks" / "task-1" / "workdir"
    workdir.mkdir(parents=True)
    pdf_path = workdir / "report.pdf"
    pdf_canvas = canvas.Canvas(str(pdf_path))
    for text in ("first page text", "second page text"):
        pdf_canvas.drawString(72, 700, text)
        pdf_canvas.showPage()
    pdf_canvas.save()
    return {
        "type": "media_ref",
        "path": str(pdf_path),
        "filename": "report.pdf",
        "media_type": "application/pdf",
        "sha256": hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
        "source_path": str(pdf_path),
        "resource_id": "resource:shown",
        "page": page,
        "page_count": 2,
    }


@pytest.mark.asyncio
async def test_pdf_media_ref_for_an_image_reading_provider_is_the_selected_page_image(
    tmp_path: Path,
) -> None:
    """A model that reads images but not PDFs: the planner derives rendered
    pages, and the service sends the selected page as
    one real PNG `image_url` block."""

    service = _service(provider="openai", supports_pdf_input=False)
    messages = _media_ref_message(_two_page_pdf_media_ref(tmp_path, page=2))

    completion_kwargs = await _sent_request(
        service, messages, temperature=0.0, kwargs={}, timeout=60.0
    )

    content = completion_kwargs["messages"][0]["content"]
    assert [block["type"] for block in content] == ["text", "image_url"]
    url = content[1]["image_url"]["url"]
    assert url.startswith("data:image/png;base64,")
    png = base64.b64decode(url.removeprefix("data:image/png;base64,"))
    assert png.startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.asyncio
async def test_pdf_media_ref_reaches_the_responses_request_as_an_input_image(
    tmp_path: Path,
) -> None:
    service = _service(provider="responses", supports_pdf_input=False)
    messages = _media_ref_message(_two_page_pdf_media_ref(tmp_path, page=1))

    completion_kwargs = await _sent_request(
        service, messages, temperature=0.0, kwargs={}, timeout=60.0
    )

    user_content = completion_kwargs["input"][0]["content"]
    assert [part["type"] for part in user_content] == ["input_text", "input_image"]


@pytest.mark.asyncio
async def test_pdf_media_ref_for_a_provider_that_reads_no_image_is_the_selected_pages_text(
    tmp_path: Path,
) -> None:
    """`custom` declares no media capability, so the PDF degrades to the
    selected page's extracted text."""

    service = _service(
        provider="custom", api_base="http://undeclared-provider.example/v1"
    )
    messages = _media_ref_message(_two_page_pdf_media_ref(tmp_path, page=2))

    completion_kwargs = await _sent_request(
        service, messages, temperature=0.0, kwargs={}, timeout=60.0
    )

    content = completion_kwargs["messages"][0]["content"]
    assert [block["type"] for block in content] == ["text", "text"]
    shown_text = content[1]["text"]
    assert "second page text" in shown_text
    assert "first page text" not in shown_text


# ── STALLED-INFER-003/004: streaming idle-liveness guardrail ────────────────
#
# `_run_chat_streaming_attempt` stops consuming its upstream generator with a
# bare `async for` and bounds each individual chunk by
# `min(stream_idle_timeout_seconds, deadline.remaining_seconds(now))`,
# recomputed before every chunk, so a stalled attempt fails and yields the
# retry loop's turn back well inside the operation deadline instead of
# silently consuming all of it.


def _chat_chunk(content: str, *, finish_reason: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(content=content, reasoning_content=None),
                finish_reason=finish_reason,
            )
        ],
        usage=None,
    )


def _empty_choices_chunk() -> SimpleNamespace:
    """A keep-alive-shaped chunk: the existing `if not choices: continue` branch."""
    return SimpleNamespace(choices=(), usage=None)


async def _complete_streaming(
    service: LiteLLMService,
    *,
    stream_idle_timeout_seconds: float,
    deadline_seconds: float = 5.0,
):
    return await service.complete(
        [{"role": "user", "content": "hello"}],
        deadline=create_local_deadline(deadline_seconds),
        stream_idle_timeout_seconds=stream_idle_timeout_seconds,
        model_name=service.model_name,
    )


async def test_stalled_stream_fails_on_idle_guardrail_inside_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream that goes silent after one chunk trips the idle guardrail,
    well inside the much larger operation deadline, with a retryable
    transport/idle failure -- not the deadline-expired shape."""

    async def _stalled_stream():
        yield _chat_chunk("pending")
        # Never yields again; the idle guardrail -- not the caller -- must
        # cut this short. anyio.fail_after cancels this sleep on expiry.
        await anyio.sleep(60.0)
        yield _chat_chunk("unreachable")  # pragma: no cover

    async def _fake_acompletion(**kwargs: object) -> object:
        return ChatSdkStream(_stalled_stream())

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _fake_acompletion,
    )
    service = _service(provider="openai")

    result = await _complete_streaming(
        service, stream_idle_timeout_seconds=0.05, deadline_seconds=5.0
    )

    error = result.failure()
    assert error.category is ProviderErrorCategory.TRANSPORT
    assert error.code is ProviderErrorCode.TIMEOUT
    assert error.context["timeout_owner"] == "transport"
    assert error.context["transport_phase"] == "idle"
    assert error.context["timeout_seconds"] == pytest.approx(0.05, abs=0.02)
    assert error.context["model"] == service.model_name
    assert error.context["provider"] == service.provider


async def test_stream_receiving_progress_faster_than_idle_window_never_trips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chunks -- including an empty-choices keep-alive chunk -- arriving more
    often than the idle window completes normally regardless of total
    wall-clock, up to the outer deadline."""

    async def _slow_but_steady_stream():
        yield _chat_chunk("A")
        await anyio.sleep(0.03)
        yield _empty_choices_chunk()
        await anyio.sleep(0.03)
        yield _chat_chunk("B")
        await anyio.sleep(0.03)
        yield _chat_chunk("C", finish_reason="stop")

    async def _fake_acompletion(**kwargs: object) -> object:
        return ChatSdkStream(_slow_but_steady_stream())

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _fake_acompletion,
    )
    service = _service(provider="openai")

    # Each individual gap (~0.03s) is well inside the idle window (0.05s),
    # even though the whole stream (~0.09s) is not.
    result = await _complete_streaming(
        service, stream_idle_timeout_seconds=0.05, deadline_seconds=5.0
    )

    completion = result.unwrap()
    assert completion.content == "ABC"
    assert completion.finish_reason == "stop"


async def test_idle_budget_is_clamped_by_the_remaining_operation_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An acknowledged request rechecks the absolute deadline before each read."""

    monotonic_now = 0.0
    sdk_started = False
    first_chunk_delivered = False

    def current_time() -> float:
        return monotonic_now

    async def _stalled_stream():
        nonlocal monotonic_now, first_chunk_delivered
        monotonic_now = 100.0
        first_chunk_delivered = True
        yield _chat_chunk("pending")
        await anyio.Event().wait()
        yield _chat_chunk("unreachable")  # pragma: no cover

    async def _fake_acompletion(**kwargs: object) -> object:
        nonlocal monotonic_now, sdk_started
        sdk_started = True
        monotonic_now = 99.75
        return ChatSdkStream(_stalled_stream())

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _fake_acompletion,
    )
    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.anyio.current_time", current_time
    )
    service = _service(provider="openai")

    result = await service.complete(
        [{"role": "user", "content": "hello"}],
        deadline=LocalDeadline(100.0),
        stream_idle_timeout_seconds=10.0,
        model_name=service.model_name,
    )

    error = result.failure()
    assert sdk_started
    assert first_chunk_delivered
    assert error.category is ProviderErrorCategory.TRANSPORT
    assert error.code is ProviderErrorCode.TIMEOUT
    assert error.context["transport_phase"] == "idle"
    assert error.context["timeout_seconds"] == 0.0


@pytest.mark.asyncio
async def test_extra_headers_configured_via_args_reach_the_completion_kwargs() -> None:
    """EXTRA-HEADERS-REACH-THE-REQUEST (Chat Completions half): a per-model
    `args.extra_headers` entry already survives
    `_effective_inference_args` -> `normalize_provider_request_kwargs`
    untouched into the assembled completion kwargs -- no new code, this
    proves the existing merge path."""

    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="test-model",
        models={
            "test-model": ModelConfig(
                model_name="test-model",
                provider="openai",
                args={"extra_headers": {"X-Subscription-Account": "acct_123"}},
            )
        },
    )
    service = LiteLLMService(project_provider_config(config, {}), "test-model")

    completion_kwargs = await _sent_request(
        service,
        [{"role": "user", "content": "hi"}],
        temperature=0.0,
        kwargs={},
        timeout=60.0,
    )

    assert completion_kwargs["extra_headers"] == {"X-Subscription-Account": "acct_123"}


@pytest.mark.asyncio
async def test_media_type_no_capability_declares_raises_media_boundary_error() -> None:
    """A media type no provider declares capability for is rejected through
    the registry lookup (`MediaPresentationKind.UNSUPPORTED`), not a
    hardcoded type-name check: the internal `custom` provider declares no
    media capability at all
    today, unlike `openai`/`anthropic`, which each name one real,
    vision-capable endpoint."""

    service = _service(
        provider="custom", api_base="http://undeclared-provider.example/v1"
    )
    messages = _media_ref_message(
        {
            "type": "media_ref",
            "path": "/workdir/attachments/clip.mp3",
            "filename": "clip.mp3",
            "media_type": "audio/mpeg",
            "sha256": "d" * 64,
            "source_path": "/workdir/attachments/clip.mp3",
            "resource_id": "resource:shown",
        }
    )

    result = await service.complete(
        messages,
        deadline=create_local_deadline(60),
        stream_idle_timeout_seconds=60,
        model_name=service.model_name,
        request_kwargs={},
    )
    error = result.failure()
    assert error.code is ProviderErrorCode.INVALID_CONFIGURATION
    assert error.provider_called is False


# ── Streaming Responses tool-call recovery ──────────────────────────────────
#
# `_run_responses_streaming_attempt` used to read tool calls only from the
# terminal event's embedded `response` snapshot. A production trace (a
# gateway forwarding to the ChatGPT/Codex subscription backend,
# `tool_choice=required` + `parallel_tool_calls=false`) showed a
# `response.output_item.done` event delivering a complete `function_call`
# item followed by a terminal `response.completed` event whose own
# `response.output` was empty -- the call was silently dropped and the Step
# was rejected as `missing_required_native_tool_call`. This adapter now
# accumulates `output_item.done` items during the stream (reusing litellm's
# own `record_output_item_chunk` recovery algorithm) and merges them with the
# terminal snapshot by `output_index`.


def _responses_streaming_service() -> LiteLLMService:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="responses-model",
        models={
            "responses-model": ModelConfig(
                model_name="gpt-5-mini",
                provider="responses",
                stream=True,
            )
        },
    )
    return LiteLLMService(project_provider_config(config, {}), "responses-model")


def _output_item_done_event(
    *, output_index: int, item: dict[str, object]
) -> OutputItemDoneEvent:
    return OutputItemDoneEvent(
        type=ResponsesAPIStreamEvents.OUTPUT_ITEM_DONE,
        output_index=output_index,
        sequence_number=output_index + 1,
        item=item,
    )


def _function_call_item(
    *, call_id: str, name: str, arguments: dict[str, object]
) -> dict[str, object]:
    return {
        "type": "function_call",
        "id": f"fc_{call_id}",
        "call_id": call_id,
        "name": name,
        "arguments": json.dumps(arguments),
    }


def _fake_aresponses_stream(events: list[object]):
    async def _fake_aresponses(**kwargs: object):
        async def _stream():
            for event in events:
                yield event

        return _stream()

    return _fake_aresponses


async def test_streamed_function_call_survives_an_empty_terminal_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """THIN-TERMINAL-SNAPSHOT-RECOVERS-TOOL-CALL: reproduces the exact
    production trace shape -- a real `OutputItemDoneEvent` function_call
    followed by a terminal event whose `response.output` is empty."""

    events = [
        SimpleNamespace(
            type="response.output_item.added",
            item=SimpleNamespace(
                type="function_call",
                id="fc_1",
                call_id="call_abc123",
                name="execute_python",
                arguments="",
            ),
        ),
        SimpleNamespace(
            type="response.function_call_arguments.delta",
            item_id="fc_1",
            delta='{"code":',
        ),
        SimpleNamespace(
            type="response.function_call_arguments.done",
            item_id="fc_1",
            arguments='{"code": "print(1)"}',
        ),
        _output_item_done_event(
            output_index=0,
            item=_function_call_item(
                call_id="call_abc123",
                name="execute_python",
                arguments={"code": "print(1)"},
            ),
        ),
        SimpleNamespace(
            type="response.completed",
            response=SimpleNamespace(status="completed", output=[], usage=None),
        ),
    ]
    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses",
        _fake_aresponses_stream(events),
    )

    result = await _responses_streaming_service().complete(
        [{"role": "user", "content": "run it"}],
        deadline=create_local_deadline(30.0),
        stream_idle_timeout_seconds=5.0,
        model_name="responses-model",
        request_kwargs={
            "tools": [
                {
                    "type": "function",
                    "name": "execute_python",
                    "parameters": {"type": "object"},
                }
            ],
            "native_tool_choice_policy": NativeToolChoicePolicy.REQUIRED_SINGLE,
        },
    )

    completion = result.unwrap()
    assert completion.tool_calls == (
        ModelToolCall(
            call_id="call_abc123", name="execute_python", arguments={"code": "print(1)"}
        ),
    )


async def test_complete_terminal_snapshot_is_unchanged_by_the_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """COMPLETE-TERMINAL-SNAPSHOT-IS-UNCHANGED: a backend that already lists
    every item in the terminal snapshot (no `output_item.done` events at all)
    keeps producing the same `tool_calls` as before this change."""

    events = [
        SimpleNamespace(
            type="response.completed",
            response=SimpleNamespace(
                status="completed",
                output=[
                    _function_call_item(
                        call_id="call_xyz789",
                        name="execute_python",
                        arguments={"code": "print(2)"},
                    )
                ],
                usage=None,
            ),
        ),
    ]
    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses",
        _fake_aresponses_stream(events),
    )

    result = await _responses_streaming_service().complete(
        [{"role": "user", "content": "run it"}],
        deadline=create_local_deadline(30.0),
        stream_idle_timeout_seconds=5.0,
        model_name="responses-model",
        request_kwargs={
            "tools": [
                {
                    "type": "function",
                    "name": "execute_python",
                    "parameters": {"type": "object"},
                }
            ],
            "native_tool_choice_policy": NativeToolChoicePolicy.REQUIRED_SINGLE,
        },
    )

    completion = result.unwrap()
    assert completion.tool_calls == (
        ModelToolCall(
            call_id="call_xyz789", name="execute_python", arguments={"code": "print(2)"}
        ),
    )


async def test_streamed_and_terminal_items_merge_by_output_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A streamed non-call item and a terminal function_call merge by index."""

    events = [
        _output_item_done_event(
            output_index=1,
            item={"type": "message", "id": "msg_streamed", "content": []},
        ),
        SimpleNamespace(
            type="response.completed",
            response=SimpleNamespace(
                status="completed",
                output=[
                    _function_call_item(
                        call_id="call_terminal",
                        name="execute_python",
                        arguments={"code": "print('terminal')"},
                    )
                ],
                usage=None,
            ),
        ),
    ]
    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses",
        _fake_aresponses_stream(events),
    )

    result = await _responses_streaming_service().complete(
        [{"role": "user", "content": "run it"}],
        deadline=create_local_deadline(30.0),
        stream_idle_timeout_seconds=5.0,
        model_name="responses-model",
        request_kwargs={
            "tools": [
                {
                    "type": "function",
                    "name": "execute_python",
                    "parameters": {"type": "object"},
                }
            ],
            "native_tool_choice_policy": NativeToolChoicePolicy.REQUIRED_SINGLE,
        },
    )

    completion = result.unwrap()
    assert completion.tool_calls == (
        ModelToolCall(
            call_id="call_terminal",
            name="execute_python",
            arguments={"code": "print('terminal')"},
        ),
    )


async def test_several_function_calls_keep_the_first_and_the_rest_as_received(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ONE-CALL-001/003: no count check; a later call is kept, even malformed."""

    events = [
        SimpleNamespace(
            type="response.completed",
            response=SimpleNamespace(
                status="completed",
                output=[
                    _function_call_item(
                        call_id="call_one",
                        name="execute_python",
                        arguments={"code": "print(1)"},
                    ),
                    _function_call_item(
                        call_id="call_two",
                        name="execute_python",
                        arguments={"code": "print(2)"},
                    ),
                    {
                        "type": "function_call",
                        "call_id": "call_three",
                        "name": "execute_python",
                        "arguments": "{not json",
                    },
                ],
                usage=None,
            ),
        ),
    ]
    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses",
        _fake_aresponses_stream(events),
    )

    result = await _responses_streaming_service().complete(
        [{"role": "user", "content": "run it"}],
        deadline=create_local_deadline(30.0),
        stream_idle_timeout_seconds=5.0,
        model_name="responses-model",
        request_kwargs={
            "tools": [
                {
                    "type": "function",
                    "name": "execute_python",
                    "parameters": {"type": "object"},
                }
            ],
            "native_tool_choice_policy": NativeToolChoicePolicy.REQUIRED_SINGLE,
        },
    )

    completion = result.unwrap()
    assert [call.call_id for call in completion.tool_calls] == ["call_one"]
    assert [call.call_id for call in completion.additional_calls] == [
        "call_two",
        "call_three",
    ]
    assert completion.additional_calls[1].arguments == "{not json"


async def test_one_call_surfaced_twice_by_the_stream_is_one_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ONE-CALL-002: identity, not position; a repeated identity counts once."""

    call = _function_call_item(
        call_id="call_once",
        name="execute_python",
        arguments={"code": "print('once')"},
    )
    events = [
        _output_item_done_event(output_index=0, item=call),
        _output_item_done_event(output_index=1, item=call),
        SimpleNamespace(
            type="response.completed",
            response=SimpleNamespace(status="completed", output=[call], usage=None),
        ),
    ]
    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses",
        _fake_aresponses_stream(events),
    )

    result = await _responses_streaming_service().complete(
        [{"role": "user", "content": "run it"}],
        deadline=create_local_deadline(30.0),
        stream_idle_timeout_seconds=5.0,
        model_name="responses-model",
        request_kwargs={
            "tools": [
                {
                    "type": "function",
                    "name": "execute_python",
                    "parameters": {"type": "object"},
                }
            ],
            "native_tool_choice_policy": NativeToolChoicePolicy.REQUIRED_SINGLE,
        },
    )

    completion = result.unwrap()
    assert [item.call_id for item in completion.tool_calls] == ["call_once"]
    assert completion.additional_calls == ()


@pytest.mark.asyncio
async def test_a_chat_call_result_carries_text_and_its_media_follows_as_user(
    tmp_path: Path,
) -> None:
    """RTC-008: OpenAI Chat tool messages carry text only, so a replayed call
    result keeps its text and the image it showed follows at once as the
    next user message; the call itself reaches the wire unchanged."""

    image_path = tmp_path / "shown.png"
    image_path.write_bytes(b"\x89PNG\r\n\x1a\nshown-by-step-2")
    call: LLMMessage = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call-2",
                "type": "function",
                "function": {
                    "name": "execute_python",
                    "arguments": '{"code": "show(path)"}',
                },
            }
        ],
    }
    result: LLMMessage = {
        "role": "tool",
        "tool_call_id": "call-2",
        "content": [
            {"type": "text", "text": "[Observations] Step=3"},
            {
                "type": "media_ref",
                "path": str(image_path),
                "filename": "shown.png",
                "media_type": "image/png",
                "sha256": "a" * 64,
                "source_path": str(image_path),
                "resource_id": "resource:shown",
            },
        ],
    }
    service = _service(provider="openai", supports_image_input=True)

    completion_kwargs = await _sent_request(
        service,
        [{"role": "user", "content": "question"}, call, result],
        temperature=0.0,
        kwargs={},
        timeout=60.0,
    )

    sent = completion_kwargs["messages"]
    assert [message["role"] for message in sent] == [
        "user",
        "assistant",
        "tool",
        "user",
    ]
    assert sent[1]["tool_calls"] == call["tool_calls"]
    assert sent[2]["tool_call_id"] == "call-2"
    assert sent[2]["content"] == [{"type": "text", "text": "[Observations] Step=3"}]
    shown = sent[3]["content"]
    assert isinstance(shown, list)
    assert [block["type"] for block in shown] == ["image_url"]


def test_a_retained_tail_boundary_on_a_call_result_keeps_its_call_id() -> None:
    """RTC-006: the retained-tail boundary may end on a replayed call's
    result; marking it splits only the content."""

    system_content = "stable system instructions"
    first_user = "[Task]\nresident task"
    result_text = "[Observations] Step=2\n\n[stdout]\n1"
    messages: list[LLMMessage] = [
        {"role": "system", "content": system_content},
        {"role": "user", "content": first_user},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "execute_python", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "content": result_text, "tool_call_id": "call-1"},
        {"role": "user", "content": "current"},
    ]
    directive = PromptCacheDirective(
        message_index=1,
        content_characters=len(first_user),
        fingerprint=fingerprint_prompt_cache_prefix(
            system_role="system",
            system_content=system_content,
            first_user_prefix=first_user,
        ),
        retained_tail=PromptCacheBoundary(
            message_index=3,
            content_characters=len(result_text),
            fingerprint=fingerprint_prompt_cache_retained_tail(
                system_role="system",
                system_content=system_content,
                messages_through_boundary=(
                    ("user", first_user),
                    ("assistant", ""),
                    ("tool", result_text),
                ),
            ),
        ),
    )

    marked = apply_anthropic_prompt_cache_directive(
        messages,
        directive,
        realize=frozenset({AnthropicCacheBoundaryKind.RETAINED_TAIL}),
    )

    assert marked[3] == {
        "role": "tool",
        "content": [
            {
                "type": "text",
                "text": result_text,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        "tool_call_id": "call-1",
    }


def test_unsupported_parameter_inspection_does_not_hide_sdk_defects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*, model: str, custom_llm_provider: str) -> list[str]:
        raise RuntimeError("parameter inspection defect")

    monkeypatch.setattr(service_module.litellm, "get_supported_openai_params", broken)
    with pytest.raises(RuntimeError, match="parameter inspection defect"):
        service_module.unsupported_request_parameters(
            "model", "openai", ("temperature",)
        )


async def _sent_request(
    service,
    messages,
    *,
    temperature,
    request_kwargs=None,
    kwargs=None,
    timeout,
    media_history=None,
):
    """Observe the request dispatched by the public completion boundary."""

    captured = []

    async def receive(**arguments):
        captured.append(arguments)
        raise RuntimeError("Recording SDK stops after receiving the request")

    options = dict(request_kwargs if request_kwargs is not None else kwargs or {})
    if media_history is not None:
        options[MEDIA_HISTORY_KEY] = media_history
    with (
        patch("perdura.plugins.builtin.litellm.service.litellm.acompletion", receive),
        patch("perdura.plugins.builtin.litellm.service.litellm.aresponses", receive),
    ):
        result = await service.complete(
            messages,
            temperature=temperature,
            deadline=create_local_deadline(timeout),
            stream_idle_timeout_seconds=timeout,
            model_name=service.model_name,
            request_kwargs=options,
        )
    assert captured, result
    sent = captured[0]
    # The public deadline decreases while request preparation runs.
    assert 0 < sent.pop("timeout") <= timeout
    return sent


@pytest.mark.parametrize(
    ("provider", "request_key"),
    [
        ("openai", "max_tokens"),
        ("responses", "max_tokens"),
        ("responses", "max_output_tokens"),
    ],
)
@pytest.mark.parametrize(
    ("reported", "configured", "requested", "expected"),
    [
        (96000, None, None, 32000),
        (None, None, None, 32000),
        (8000, None, None, 8000),
        (96000, 2000, None, 2000),
        (96000, 2000, 800, 800),
        (None, 2000, None, 2000),
    ],
)
async def test_output_limit_from_metadata_or_explicit_override(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    request_key: str,
    reported: int | None,
    configured: int | None,
    requested: int | None,
    expected: int | None,
) -> None:
    def model_info(*, model: str) -> dict[str, object]:
        if reported is None:
            raise Exception("Model is not described")
        return {"mode": "chat", "max_output_tokens": reported}

    monkeypatch.setattr(service_module.litellm, "get_model_info", model_info)
    payloads: list[dict[str, object]] = []

    async def chunks():
        if provider == "responses":
            yield SimpleNamespace(type="response.output_text.delta", delta="ok")
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(status="completed", output=[], usage=None),
            )
        else:
            yield _chat_chunk("ok", finish_reason="stop")

    async def completion(**kwargs: object) -> object:
        payloads.append(kwargs)
        return ChatSdkStream(chunks())

    monkeypatch.setattr(
        service_module.litellm,
        "aresponses" if provider == "responses" else "acompletion",
        completion,
    )
    config = project_provider_config(_config(provider=provider), {})
    model = config.models["test-model"].model_copy(
        update={"args": {} if configured is None else {"max_tokens": configured}}
    )
    service = LiteLLMService(
        config.model_copy(update={"models": {"test-model": model}}), "test-model"
    )
    result = await service.complete(
        [{"role": "user", "content": "hi"}],
        deadline=create_local_deadline(60),
        stream_idle_timeout_seconds=60,
        model_name="test-model",
        request_kwargs={} if requested is None else {request_key: requested},
    )
    assert result.unwrap().content == "ok"
    assert len(payloads) == 1
    assert (
        payloads[0].get(
            "max_output_tokens" if provider == "responses" else "max_tokens"
        )
        == expected
    )


def _shown_three_page_pdf_media_ref(tmp_path: Path, *, page: int) -> dict[str, object]:
    """The media block `file.show(pdf, page=page)` records, as a provider gets it."""

    workdir = tmp_path / "tasks" / "task-1" / "workdir"
    workdir.mkdir(parents=True)
    pdf_path = workdir / "report.pdf"
    pdf_canvas = canvas.Canvas(str(pdf_path))
    for text in ("alpha page text", "bravo page text", "charlie page text"):
        pdf_canvas.drawString(72, 700, text)
        pdf_canvas.showPage()
    pdf_canvas.save()
    fact = FileShownFact(
        path=str(pdf_path),
        filename="report.pdf",
        media_type="application/pdf",
        sha256=hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
        page=page,
        page_count=3,
        source_path=str(pdf_path),
        resource_id=ResourceId("resource:shown"),
        resource_path=str(pdf_path),
    )
    block = media_ref_for_file_shown(fact)
    assert block is not None
    return block.model_dump()


@pytest.mark.asyncio
async def test_a_shown_pdf_page_reaches_the_native_document_request_alone(
    tmp_path: Path,
) -> None:
    service = _service(provider="anthropic")
    messages = _media_ref_message(_shown_three_page_pdf_media_ref(tmp_path, page=2))

    completion_kwargs = await _sent_request(
        service, messages, temperature=0.0, kwargs={}, timeout=60.0
    )

    file_part = completion_kwargs["messages"][0]["content"][1]["file"]
    sent = base64.b64decode(file_part["file_data"].split(",", 1)[1])
    document = pdfium.PdfDocument(sent)
    try:
        assert len(document) == 1
    finally:
        document.close()
    text = _pdf_text(sent)
    assert "bravo page text" in text
    assert "alpha page text" not in text
    assert "charlie page text" not in text


@pytest.mark.asyncio
async def test_a_shown_pdf_page_reaches_the_extracted_text_request_alone(
    tmp_path: Path,
) -> None:
    service = _service(
        provider="custom", api_base="http://undeclared-provider.example/v1"
    )
    messages = _media_ref_message(_shown_three_page_pdf_media_ref(tmp_path, page=3))

    completion_kwargs = await _sent_request(
        service, messages, temperature=0.0, kwargs={}, timeout=60.0
    )

    shown_text = completion_kwargs["messages"][0]["content"][1]["text"]
    assert "charlie page text" in shown_text
    assert "alpha page text" not in shown_text
    assert "bravo page text" not in shown_text


@pytest.mark.asyncio
async def test_a_shown_pdf_page_reaches_the_rendered_page_request_alone(
    tmp_path: Path,
) -> None:
    service = _service(provider="openai", supports_pdf_input=False)
    messages = _media_ref_message(_shown_three_page_pdf_media_ref(tmp_path, page=2))

    completion_kwargs = await _sent_request(
        service, messages, temperature=0.0, kwargs={}, timeout=60.0
    )

    content = completion_kwargs["messages"][0]["content"]
    assert [block["type"] for block in content] == ["text", "image_url"]


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ["openai", "responses"])
@pytest.mark.parametrize(
    ("reported", "expected"), [(96000, 5000), (3000, 3000), (None, 5000)]
)
async def test_configured_reply_cap_is_lowered_to_a_smaller_model_maximum(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    reported: int | None,
    expected: int,
) -> None:
    def model_info(*, model: str) -> dict[str, object]:
        if reported is None:
            raise Exception("Model is not described")
        return {"mode": "chat", "max_output_tokens": reported}

    monkeypatch.setattr(service_module.litellm, "get_model_info", model_info)
    payloads: list[dict[str, object]] = []

    async def chunks():
        if provider == "responses":
            yield SimpleNamespace(type="response.output_text.delta", delta="ok")
            yield SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(status="completed", output=[], usage=None),
            )
        else:
            yield _chat_chunk("ok", finish_reason="stop")

    async def completion(**kwargs: object) -> object:
        payloads.append(kwargs)
        return ChatSdkStream(chunks())

    monkeypatch.setattr(
        service_module.litellm,
        "aresponses" if provider == "responses" else "acompletion",
        completion,
    )
    config = project_provider_config(_config(provider=provider), {}).model_copy(
        update={"max_output_tokens": 5000}
    )
    service = LiteLLMService(config, "test-model")
    result = await service.complete(
        [{"role": "user", "content": "hi"}],
        deadline=create_local_deadline(60),
        stream_idle_timeout_seconds=60,
        model_name="test-model",
    )
    assert result.unwrap().content == "ok"
    assert (
        payloads[0]["max_output_tokens" if provider == "responses" else "max_tokens"]
        == expected
    )
