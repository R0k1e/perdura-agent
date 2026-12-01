"""Provider media capabilities and request-owned refusal evidence.

Operator declarations, upstream metadata and protocol defaults determine initial
planning. A rejected request retries once and records its refusal in the
completion; independent requests retain their configured media capabilities.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch

import pypdfium2 as pdfium
import pytest
from helpers.config_service import build_test_runtime_config
from helpers.raster_fixtures import solid_png
from perdura.abi.plugin.media import MediaPresentationKind
from perdura.abi.plugin.media_capabilities import MediaCapabilityRegistry
from perdura.abi.plugin.media_delivery import (
    MEDIA_HISTORY_KEY,
    MediaHistory,
    MediaItemHistory,
    MediaItemPresentation,
    MediaRefusal,
    MediaRejection,
)
from perdura.abi.plugin.media_models import (
    MediaInputRef,
    MediaPlanningContext,
)
from perdura.abi.plugin.media_planner import MediaPresentationPlanner
from perdura.abi.plugin.provider import (
    LLMMessage,
    ProviderCapability,
    ProviderErrorCode,
    ProviderModelConfig,
    WireProtocol,
)
from perdura.abi.plugin.upstream_error import CREDENTIAL_MASK
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.inference.registry import project_provider_config
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.messaging.idempotency import derive_resource_id
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.capabilities import (
    DIRECT_AUDIO_MEDIA_CAPABILITY,
    DIRECT_DOCUMENT_MEDIA_CAPABILITY,
    DIRECT_IMAGE_MEDIA_CAPABILITY,
    DIRECT_VIDEO_MEDIA_CAPABILITY,
    protocol_default_media_capabilities,
)
from perdura.plugins.builtin.litellm.sdk import bind as _litellm_bind
from perdura.plugins.builtin.litellm.service import (
    LiteLLMService,
    litellm_media_capabilities,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import SecretName
from perdura.primitive.secrets import EnvRef
from reportlab.pdfgen import canvas

litellm = _litellm_bind("litellm")
anthropic_messages_pt = _litellm_bind(
    "litellm.litellm_core_utils.prompt_templates.factory",
    "anthropic_messages_pt",
)

_PROVIDERS = ("anthropic", "openai", "responses")
_SERVICE_TEST_KEY = "PERDURA_TEST_PROVIDER_KEY"


def _model_config(
    provider: str,
    model_name: str,
    *,
    supports_image_input: bool | None = None,
    supports_pdf_input: bool | None = None,
    supports_audio_input: bool | None = None,
    supports_video_input: bool | None = None,
) -> ProviderModelConfig:
    return ProviderModelConfig(
        model_name=model_name,
        provider=provider,
        supports_image_input=supports_image_input,
        supports_pdf_input=supports_pdf_input,
        supports_audio_input=supports_audio_input,
        supports_video_input=supports_video_input,
    )


def _service(
    provider: str,
    model_name: str,
    *,
    supports_image_input: bool | None = None,
    supports_pdf_input: bool | None = None,
    supports_audio_input: bool | None = None,
    supports_video_input: bool | None = None,
    args: dict[str, object] | None = None,
    api_base: str | None = None,
    api_key: str | None = None,
) -> LiteLLMService:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id=model_name,
        models={
            model_name: ModelConfig(
                model_name=model_name,
                provider=provider,
                api_base=api_base,
                api_key=(
                    EnvRef(env_name=SecretName(_SERVICE_TEST_KEY))
                    if api_key is not None
                    else None
                ),
                stream=False,
                supports_image_input=supports_image_input,
                supports_pdf_input=supports_pdf_input,
                supports_audio_input=supports_audio_input,
                supports_video_input=supports_video_input,
                args={} if args is None else args,
            )
        },
    )
    secret_values = {} if api_key is None else {_SERVICE_TEST_KEY: api_key}
    return LiteLLMService(project_provider_config(config, secret_values), model_name)


class _ChatCompletionsWireServer:
    """Capture the JSON body LiteLLM sends to a local Chat Completions endpoint."""

    def __init__(self) -> None:
        self.requests: list[dict[str, object]] = []
        requests = self.requests

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length))
                if isinstance(body, dict):
                    requests.append(body)
                payload = json.dumps(
                    {
                        "id": "chatcmpl-test",
                        "object": "chat.completion",
                        "created": 1,
                        "model": "test-model",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "ok"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 1,
                            "completion_tokens": 1,
                            "total_tokens": 2,
                        },
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = Thread(target=self._server.serve_forever, daemon=True)

    @property
    def api_base(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def __enter__(self) -> _ChatCompletionsWireServer:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


def _media_ref(path: Path, media_type: str) -> dict[str, object]:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return {
        "type": "media_ref",
        "path": str(path),
        "filename": path.name,
        "media_type": media_type,
        "sha256": digest,
        "source_path": str(path),
        "resource_id": str(
            derive_resource_id(IdempotencyKey(f"media-capability:{digest}"))
        ),
    }


def _pdf_media_ref(tmp_path: Path) -> dict[str, object]:
    workdir = tmp_path / "tasks" / "task-1" / "workdir"
    workdir.mkdir(parents=True)
    pdf_path = workdir / "report.pdf"
    pdf_canvas = canvas.Canvas(str(pdf_path))
    for text in ("first page text", "second page text"):
        pdf_canvas.drawString(72, 700, text)
        pdf_canvas.showPage()
    pdf_canvas.save()
    return {
        **_media_ref(pdf_path, "application/pdf"),
        "page": 2,
        "page_count": 2,
    }


_SECOND_PAGE_TEXT = "second page text"


def _file_bytes(data_url: str) -> bytes:
    return base64.b64decode(data_url.removeprefix("data:application/pdf;base64,"))


def _pdf_text(data: bytes) -> str:
    document = pdfium.PdfDocument(data)
    try:
        return "".join(
            document[index].get_textpage().get_text_range().strip()
            for index in range(len(document))
        )
    finally:
        document.close()


def _image_media_ref(tmp_path: Path) -> dict[str, object]:
    image_path = tmp_path / "photo.png"
    image_path.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    return _media_ref(image_path, "image/png")


def _audio_media_ref(tmp_path: Path) -> dict[str, object]:
    audio_path = tmp_path / "sample.wav"
    wav_bytes = (
        b"RIFF"
        + (36).to_bytes(4, "little")
        + b"WAVEfmt "
        + (16).to_bytes(4, "little")
        + b"\x01\x00\x01\x00\x80\x3e\x00\x00\x00\x7d\x00\x00"
        + b"\x02\x00\x10\x00data\x00\x00\x00\x00"
    )
    audio_path.write_bytes(wav_bytes)
    return _media_ref(audio_path, "audio/wav")


def _video_media_ref(tmp_path: Path) -> dict[str, object]:
    video_path = tmp_path / "sample.mp4"
    mp4_bytes = b"\x00\x00\x00\x10ftypisom\x00\x00\x02\x00"
    video_path.write_bytes(mp4_bytes)
    return _media_ref(video_path, "video/mp4")


def _user_message(block: dict[str, object]) -> list[LLMMessage]:
    return [
        {"role": "user", "content": [{"type": "text", "text": "look"}, block]},
    ]


def _block_types(kwargs: dict[str, object]) -> list[object]:
    messages = kwargs["messages"]
    assert isinstance(messages, list)
    content = messages[0]["content"]
    return [block["type"] for block in content]


def _plan_kind(
    model_config: ProviderModelConfig, media_ref: dict[str, object]
) -> MediaPresentationKind:
    registry = MediaCapabilityRegistry.from_capabilities(
        model_config.provider, litellm_media_capabilities(model_config)
    )
    path = str(media_ref["path"])
    return (
        MediaPresentationPlanner(registry)
        .plan(
            MediaInputRef(
                path=path,
                filename="x",
                media_type=str(media_ref["media_type"]),
                sha256="a" * 64,
                source_path=path,
                page=2,
                page_count=2,
            ),
            MediaPlanningContext(
                provider=model_config.provider, model=model_config.model_name
            ),
        )
        .kind
    )


# ── Capability source ───────────────────────────────────────────────────────


@pytest.mark.parametrize("provider", _PROVIDERS)
def test_a_model_litellm_does_not_know_takes_the_protocol_default(
    provider: str,
) -> None:
    rows = litellm_media_capabilities(_model_config(provider, "glm-5.3-flash"))

    assert rows == protocol_default_media_capabilities(provider)
    assert DIRECT_IMAGE_MEDIA_CAPABILITY in rows
    assert DIRECT_DOCUMENT_MEDIA_CAPABILITY in rows


def test_a_provider_name_speaking_no_protocol_assumes_nothing() -> None:
    assert litellm_media_capabilities(_model_config("custom", "glm-5.3-flash")) == ()


def test_a_known_model_uses_litellms_own_answer() -> None:
    reads_both = litellm_media_capabilities(_model_config("openai", "gpt-4o"))
    reads_neither = litellm_media_capabilities(_model_config("openai", "gpt-3.5-turbo"))

    assert reads_both == (
        DIRECT_IMAGE_MEDIA_CAPABILITY,
        DIRECT_DOCUMENT_MEDIA_CAPABILITY,
    )
    assert reads_neither == ()
    info = litellm.get_model_info("openai/gpt-3.5-turbo")
    assert not info.get("supports_vision")
    assert not info.get("supports_pdf_input")


def test_an_operator_statement_wins_without_mutating_litellms_model_table() -> None:
    unknown = _model_config(
        "openai", "operator-statement-unlisted-model", supports_pdf_input=False
    )
    known = _model_config("openai", "gpt-4o", supports_pdf_input=False)

    assert litellm_media_capabilities(unknown) == (DIRECT_IMAGE_MEDIA_CAPABILITY,)
    assert litellm_media_capabilities(known) == (DIRECT_IMAGE_MEDIA_CAPABILITY,)
    known_info = litellm.get_model_info("openai/gpt-4o")
    assert known_info["supports_pdf_input"] is True
    assert known_info["supports_vision"] is True


def test_an_operator_statement_can_grant_what_litellm_denies() -> None:
    config = _model_config("openai", "gpt-3.5-turbo", supports_image_input=True)

    assert litellm_media_capabilities(config) == (DIRECT_IMAGE_MEDIA_CAPABILITY,)


def test_operator_audio_and_video_statements_are_model_scoped() -> None:
    enabled = _model_config(
        "openai",
        "glm-5.3-flash",
        supports_audio_input=True,
        supports_video_input=True,
    )
    disabled = _model_config(
        "openai",
        "glm-5.3-flash",
        supports_audio_input=False,
        supports_video_input=False,
    )

    rows = litellm_media_capabilities(enabled)

    assert DIRECT_AUDIO_MEDIA_CAPABILITY in rows
    assert DIRECT_VIDEO_MEDIA_CAPABILITY in rows
    assert DIRECT_AUDIO_MEDIA_CAPABILITY not in litellm_media_capabilities(disabled)
    assert DIRECT_VIDEO_MEDIA_CAPABILITY not in litellm_media_capabilities(disabled)
    assert DIRECT_AUDIO_MEDIA_CAPABILITY in litellm_media_capabilities(enabled)
    assert DIRECT_VIDEO_MEDIA_CAPABILITY in litellm_media_capabilities(enabled)
    assert DIRECT_AUDIO_MEDIA_CAPABILITY not in litellm_media_capabilities(
        _model_config("openai", "glm-5.3-flash-unconfigured")
    )


def test_audio_and_video_need_a_realized_chat_wire_route() -> None:
    responses_route = _model_config(
        "responses",
        "audio-video-model",
        supports_audio_input=True,
        supports_video_input=True,
    )

    rows = litellm_media_capabilities(responses_route)

    assert DIRECT_AUDIO_MEDIA_CAPABILITY not in rows
    assert DIRECT_VIDEO_MEDIA_CAPABILITY not in rows


def test_raw_supported_modalities_fill_litellm_projection_gaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = "openai/raw-audio-video-model"
    monkeypatch.setattr(litellm, "get_model_info", lambda model: {"mode": "chat"})
    monkeypatch.setattr(
        litellm,
        "model_cost",
        {model: {"supported_modalities": ["text", "audio", "video"]}},
    )

    rows = litellm_media_capabilities(
        _model_config("openai", model.removeprefix("openai/"))
    )

    assert DIRECT_AUDIO_MEDIA_CAPABILITY in rows
    assert DIRECT_VIDEO_MEDIA_CAPABILITY in rows


def test_explicit_metadata_false_wins_over_raw_supported_modalities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = "openai/raw-media-explicit-negative-model"
    monkeypatch.setattr(
        litellm,
        "get_model_info",
        lambda model: {
            "mode": "chat",
            "supports_audio_input": False,
            "supports_video_input": False,
        },
    )
    monkeypatch.setattr(
        litellm,
        "model_cost",
        {model: {"supported_modalities": ["audio", "video"]}},
    )

    rows = litellm_media_capabilities(
        _model_config("openai", model.removeprefix("openai/"))
    )

    assert DIRECT_AUDIO_MEDIA_CAPABILITY not in rows
    assert DIRECT_VIDEO_MEDIA_CAPABILITY not in rows


def test_service_construction_keeps_operator_statement_out_of_litellm_table() -> None:
    model = "service-unlisted-statement-model"
    service = _service("openai", model, supports_image_input=False)

    assert litellm_media_capabilities(service.model_config) == (
        DIRECT_DOCUMENT_MEDIA_CAPABILITY,
    )
    assert f"openai/{model}" not in litellm.model_cost


def test_an_operator_statement_preserves_other_upstream_metadata() -> None:
    # An image declaration leaves upstream PDF metadata authoritative.
    config = _model_config("openai", "glm-5.3-flash", supports_image_input=True)
    assert DIRECT_DOCUMENT_MEDIA_CAPABILITY in litellm_media_capabilities(config)
    litellm.register_model(
        {
            "openai/glm-5.3-flash": {
                "litellm_provider": "openai",
                "mode": "chat",
                "supports_vision": True,
                "supports_pdf_input": False,
            }
        }
    )

    assert litellm_media_capabilities(config) == (DIRECT_IMAGE_MEDIA_CAPABILITY,)


def test_the_provider_capability_answers_per_model_through_litellm() -> None:
    capability = ProviderCapability(
        provider_name="openai",
        media_capabilities=protocol_default_media_capabilities("openai"),
        media_capability_resolver=litellm_media_capabilities,
        wire_protocol=WireProtocol.OPENAI_CHAT_COMPLETIONS,
    )

    assert (
        capability.media_capabilities_for(_model_config("openai", "gpt-3.5-turbo"))
        == ()
    )
    assert capability.media_capabilities_for(
        _model_config("openai", "glm-5.3-flash")
    ) == protocol_default_media_capabilities("openai")


# ── Realization ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ("anthropic", "openai"))
async def test_native_pdf_is_a_file_part_on_the_chat_path(
    provider: str, tmp_path: Path
) -> None:
    service = _service(provider, "glm-5.3-flash")
    media_ref = _pdf_media_ref(tmp_path)

    kwargs = await _sent_request(
        service, _user_message(media_ref), temperature=0.0, kwargs={}, timeout=60.0
    )

    assert _block_types(kwargs) == ["text", "file"]
    file_part = kwargs["messages"][0]["content"][1]["file"]
    assert _pdf_text(_file_bytes(file_part["file_data"])) == _SECOND_PAGE_TEXT


@pytest.mark.asyncio
async def test_native_pdf_is_an_input_file_item_on_the_responses_path(
    tmp_path: Path,
) -> None:
    service = _service("responses", "glm-5.3-flash")
    media_ref = _pdf_media_ref(tmp_path)

    kwargs = await _sent_request(
        service, _user_message(media_ref), temperature=0.0, kwargs={}, timeout=60.0
    )

    parts = kwargs["input"][0]["content"]
    assert [part["type"] for part in parts] == ["input_text", "input_file"]
    assert _pdf_text(_file_bytes(parts[1]["file_data"])) == _SECOND_PAGE_TEXT
    assert parts[1]["filename"] == "report.pdf"


@pytest.mark.asyncio
async def test_audio_ref_uses_litellm_input_audio_part(tmp_path: Path) -> None:
    audio_path = tmp_path / "sample.wav"
    wav_bytes = (
        b"RIFF"
        + (36).to_bytes(4, "little")
        + b"WAVEfmt "
        + (16).to_bytes(4, "little")
        + b"\x01\x00\x01\x00\x80\x3e\x00\x00\x00\x7d\x00\x00"
        + b"\x02\x00\x10\x00data\x00\x00\x00\x00"
    )
    audio_path.write_bytes(wav_bytes)
    media_ref = _media_ref(audio_path, "audio/wav")
    service = _service("openai", "audio-model", supports_audio_input=True)

    kwargs = await _sent_request(
        service, _user_message(media_ref), temperature=0.0, kwargs={}, timeout=60.0
    )

    audio_part = kwargs["messages"][0]["content"][1]
    assert audio_part == {
        "type": "input_audio",
        "input_audio": {
            "data": base64.b64encode(wav_bytes).decode("ascii"),
            "format": "wav",
        },
    }


@pytest.mark.asyncio
async def test_video_ref_uses_litellm_video_url_part(tmp_path: Path) -> None:
    media_ref = _video_media_ref(tmp_path)
    service = _service("openai", "video-model", supports_video_input=True)

    kwargs = await _sent_request(
        service, _user_message(media_ref), temperature=0.0, kwargs={}, timeout=60.0
    )

    video_part = kwargs["messages"][0]["content"][1]
    assert video_part == {
        "type": "video_url",
        "video_url": {
            "url": "data:video/mp4;base64,"
            + base64.b64encode(Path(str(media_ref["path"])).read_bytes()).decode(
                "ascii"
            )
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("media_kind", "expected_part_type"),
    (("audio", "input_audio"), ("video", "video_url")),
)
async def test_audio_and_video_parts_reach_the_chat_completions_wire(
    media_kind: str, expected_part_type: str, tmp_path: Path
) -> None:
    with _ChatCompletionsWireServer() as server:
        if media_kind == "audio":
            media_ref = _audio_media_ref(tmp_path)
            service = _service(
                "openai",
                "gpt-4o",
                supports_audio_input=True,
                api_base=server.api_base,
                api_key="test-key",  # pragma: allowlist secret
            )
        else:
            media_ref = _video_media_ref(tmp_path)
            service = _service(
                "openai",
                "gpt-4o",
                supports_video_input=True,
                api_base=server.api_base,
                api_key="test-key",  # pragma: allowlist secret
            )

        result = await _complete(service, media_ref)

    assert result.unwrap().content == "ok"
    assert len(server.requests) == 1
    parts = server.requests[0]["messages"][0]["content"]
    assert parts[1]["type"] == expected_part_type
    if media_kind == "audio":
        expected_data = base64.b64encode(
            Path(str(media_ref["path"])).read_bytes()
        ).decode("ascii")
        assert parts[1]["input_audio"]["data"] == expected_data
    else:
        expected_data_url = "data:video/mp4;base64," + base64.b64encode(
            Path(str(media_ref["path"])).read_bytes()
        ).decode("ascii")
        assert parts[1]["video_url"]["url"] == expected_data_url


@pytest.mark.asyncio
async def test_litellm_translates_the_file_part_onto_the_anthropic_wire(
    tmp_path: Path,
) -> None:
    service = _service("anthropic", "claude-sonnet-4-5")
    kwargs = await _sent_request(
        service,
        _user_message(_pdf_media_ref(tmp_path)),
        temperature=0.0,
        kwargs={},
        timeout=60.0,
    )

    wire = anthropic_messages_pt(
        kwargs["messages"], model="claude-sonnet-4-5", llm_provider="anthropic"
    )

    assert [block["type"] for block in wire[0]["content"]] == ["text", "document"]


@pytest.mark.asyncio
async def test_an_image_the_model_does_not_accept_stands_as_a_text_note(
    tmp_path: Path,
) -> None:
    service = _service("openai", "gpt-3.5-turbo")

    kwargs = await _sent_request(
        service,
        _user_message(_image_media_ref(tmp_path)),
        temperature=0.0,
        kwargs={},
        timeout=60.0,
    )

    assert _block_types(kwargs) == ["text", "text"]


# ── Deterministic rejection ─────────────────────────────────────────────────


def _rejection(status_code: int = 400) -> Exception:
    error_type = {
        400: litellm.BadRequestError,
        401: litellm.AuthenticationError,
        429: litellm.RateLimitError,
    }[status_code]
    return error_type("rejected", model="m", llm_provider="openai")


def _chunk(text: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(content=text, reasoning_content=None),
                finish_reason="stop",
            )
        ],
        usage=None,
    )


def _response(text: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=text, tool_calls=None),
                finish_reason="stop",
            )
        ],
        usage=None,
    )


class _Gateway:
    """A fake endpoint that refuses a request carrying a part kind, and records
    every request it receives."""

    def __init__(
        self, *, refuses: tuple[str, ...], status_code: int = 400, always: bool = False
    ) -> None:
        self.refuses = refuses
        self.status_code = status_code
        self.always = always
        self.requests: list[dict[str, object]] = []

    async def __call__(self, **kwargs: object) -> object:
        self.requests.append(kwargs)
        messages = kwargs.get("messages")
        if not isinstance(messages, list):
            raise AssertionError("completion kwargs must include messages")
        part_types: set[object] = set()
        for message in messages:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if isinstance(block, dict):
                    part_types.add(block.get("type"))
        if self.always or part_types & set(self.refuses):
            raise _rejection(self.status_code)
        return _response("ok")


async def _complete(service: LiteLLMService, media_ref: dict[str, object]):
    return await service.complete(
        _user_message(media_ref),
        deadline=create_local_deadline(5.0),
        stream_idle_timeout_seconds=1.0,
        model_name=service.model_name,
    )


async def test_a_rejected_pdf_part_degrades_once_to_the_rendered_page_image(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gateway = _Gateway(refuses=("file",))
    monkeypatch.setattr(litellm, "acompletion", gateway)
    service = _service("openai", "glm-5.3-flash")

    result = await _complete(service, _pdf_media_ref(tmp_path))

    assert result.unwrap().content == "ok"
    assert len(gateway.requests) == 2
    attempts = result.unwrap().prior_attempts
    assert len(attempts) == len(gateway.requests) - 1
    assert attempts[0].code is ProviderErrorCode.INVALID_CONFIGURATION
    first_types = [b["type"] for b in gateway.requests[0]["messages"][0]["content"]]
    second_types = [b["type"] for b in gateway.requests[1]["messages"][0]["content"]]
    assert first_types == ["text", "file"]
    assert second_types == ["text", "image_url", "text"]
    report = result.unwrap().media_delivery
    assert report is not None
    assert len(report.refused) == 1
    assert report.refused[0].kind is MediaPresentationKind.DIRECT_DOCUMENT


async def test_a_second_rejection_surfaces(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gateway = _Gateway(refuses=(), always=True)
    monkeypatch.setattr(litellm, "acompletion", gateway)
    service = _service("openai", "glm-5.3-flash")

    result = await _complete(service, _pdf_media_ref(tmp_path))

    assert result.failure().code is ProviderErrorCode.INVALID_CONFIGURATION
    assert len(gateway.requests) == 2


async def test_an_independent_request_retains_the_initial_media_capability(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gateway = _Gateway(refuses=("file",))
    monkeypatch.setattr(litellm, "acompletion", gateway)
    service = _service("openai", "glm-5.3-flash")
    media_ref = _pdf_media_ref(tmp_path)
    await _complete(service, media_ref)
    requests_before = len(gateway.requests)

    await _complete(service, media_ref)

    new_requests = gateway.requests[requests_before:]
    assert len(new_requests) == 2
    assert [b["type"] for b in new_requests[0]["messages"][0]["content"]] == [
        "text",
        "file",
    ]
    assert (
        _plan_kind(_model_config("openai", "glm-5.3-flash"), media_ref)
        is MediaPresentationKind.DIRECT_DOCUMENT
    )


async def test_a_rejected_image_degrades_once_to_a_text_note(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gateway = _Gateway(refuses=("image_url",))
    monkeypatch.setattr(litellm, "acompletion", gateway)
    service = _service("openai", "glm-5.3-flash")

    result = await _complete(service, _image_media_ref(tmp_path))

    assert result.unwrap().content == "ok"
    assert len(gateway.requests) == 2
    second_types = [b["type"] for b in gateway.requests[1]["messages"][0]["content"]]
    assert second_types == ["text", "text"]
    assert DIRECT_IMAGE_MEDIA_CAPABILITY in litellm_media_capabilities(
        service.model_config
    )
    report = result.unwrap().media_delivery
    assert report is not None and len(report.refused) == 1


@pytest.mark.parametrize("status_code", (401, 429))
async def test_a_failure_that_is_not_a_media_rejection_is_not_degraded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status_code: int
) -> None:
    gateway = _Gateway(refuses=(), always=True, status_code=status_code)
    monkeypatch.setattr(litellm, "acompletion", gateway)
    service = _service("openai", "glm-5.3-flash")

    result = await _complete(service, _pdf_media_ref(tmp_path))

    assert result.failure() is not None
    assert len(gateway.requests) == 1


async def test_a_rejection_of_a_request_without_media_is_not_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = _Gateway(refuses=(), always=True)
    monkeypatch.setattr(litellm, "acompletion", gateway)
    service = _service("openai", "glm-5.3-flash")

    result = await service.complete(
        [{"role": "user", "content": "hello"}],
        deadline=create_local_deadline(5.0),
        stream_idle_timeout_seconds=1.0,
        model_name=service.model_name,
    )

    assert result.failure().code is ProviderErrorCode.INVALID_CONFIGURATION
    assert len(gateway.requests) == 1
    with pytest.raises(Exception, match="mapped"):
        litellm.get_model_info("openai/glm-5.3-flash")


# ── A stated capability and a rejection ─────────────────────────────────────

_IMAGE = MediaPresentationKind.DIRECT_IMAGE
_PROVIDER_MESSAGE = "fixture provider: this input was refused, reference 51c2"
# Names only. The exception classes resolve on the call that raises them, so
# collecting this module does not import LiteLLM.
_REJECTION_KINDS = (
    "bad_request",
    "not_found",
    "unprocessable",
    "content_policy",
)
# Who states image input for the model: litellm's own table, or the operator
# for a model litellm does not describe.
_STATED_BY: dict[str, tuple[str, bool | None]] = {
    "litellm": ("gpt-4o", None),
    "operator": ("glm-5.3-flash", True),
}


def _rejection_class(kind: str) -> type[Exception]:
    """The LiteLLM exception for one named rejection, loaded on this call."""

    classes: dict[str, type[Exception]] = {
        "bad_request": litellm.BadRequestError,
        "not_found": litellm.NotFoundError,
        "unprocessable": litellm.UnprocessableEntityError,
        "content_policy": litellm.ContentPolicyViolationError,
    }
    return classes[kind]


def _provider_rejection(
    kind: str = "bad_request", message: str = _PROVIDER_MESSAGE
) -> Exception:
    """A deterministic rejection carrying the provider's own error body."""
    arguments: dict[str, object] = {"model": "m", "llm_provider": "openai"}
    if kind == "unprocessable":
        arguments["response"] = SimpleNamespace(
            status_code=422, headers={}, request=None
        )
    error = _rejection_class(kind)("refused by the fixture", **arguments)
    error.body = {  # type: ignore[attr-defined]
        "message": message,
        "type": "invalid_request_error",
        "code": "fixture_refused",
        "param": "input",
    }
    return error


class _Provider:
    """A fake endpoint that refuses the requests `refuses` selects."""

    def __init__(
        self,
        *,
        refuses: Callable[[list[str]], bool],
        error: Callable[[], Exception] = _provider_rejection,
    ) -> None:
        self._refuses = refuses
        self._error = error
        self.requests: list[list[dict[str, object]]] = []

    async def __call__(self, **kwargs: object) -> object:
        messages = kwargs.get("messages")
        if not isinstance(messages, list):
            raise AssertionError("completion kwargs must include messages")
        parts: list[dict[str, object]] = []
        for message in messages:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if isinstance(block, dict):
                    parts.append({str(key): value for key, value in block.items()})
        self.requests.append(parts)
        if self._refuses([str(part["type"]) for part in parts]):
            raise self._error()
        return _response("ok")

    def part_types(self, request: int) -> list[str]:
        return [str(part["type"]) for part in self.requests[request]]

    def texts(self, request: int) -> list[str]:
        return [str(part["text"]) for part in self.requests[request] if "text" in part]


def _shown_image(tmp_path: Path, name: str, shade: int) -> dict[str, object]:
    payload = solid_png(shade, shade, shade)
    path = tmp_path / name
    path.write_bytes(payload)
    return _media_ref(path, "image/png")


def _showing(*blocks: dict[str, object]) -> list[LLMMessage]:
    return [{"role": "user", "content": [{"type": "text", "text": "look"}, *blocks]}]


def _sha(block: dict[str, object]) -> str:
    return str(block["sha256"])


def _proven(*blocks: dict[str, object]) -> MediaHistory:
    return MediaHistory(
        items=tuple(
            MediaItemHistory(sha256=_sha(block), showings=1, proven=(_IMAGE,))
            for block in blocks
        )
    )


async def _ask(
    service: LiteLLMService,
    messages: list[LLMMessage],
    history: MediaHistory | None = None,
):
    return await service.complete(
        messages,
        deadline=create_local_deadline(5.0),
        stream_idle_timeout_seconds=1.0,
        model_name=service.model_name,
        request_kwargs={} if history is None else {MEDIA_HISTORY_KEY: history},
    )


def _vision(model_name: str) -> object:
    return litellm.get_model_info(f"openai/{model_name}").get("supports_vision")


@pytest.mark.parametrize("retry_succeeds", [True, False])
@pytest.mark.parametrize("rejection", sorted(_REJECTION_KINDS))
@pytest.mark.parametrize("stated_by", sorted(_STATED_BY))
async def test_a_rejection_does_not_rewrite_a_stated_image_capability(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stated_by: str,
    rejection: str,
    retry_succeeds: bool,
) -> None:
    model_name, statement = _STATED_BY[stated_by]
    service = _service("openai", model_name, supports_image_input=statement)
    config = _model_config("openai", model_name, supports_image_input=statement)
    rows_before = litellm_media_capabilities(config)
    table_key = f"openai/{model_name}"
    table_before = litellm.model_cost.get(table_key)
    table_before = (
        dict(table_before) if isinstance(table_before, dict) else table_before
    )
    provider = _Provider(
        refuses=lambda types: not retry_succeeds or "image_url" in types,
        error=lambda: _provider_rejection(rejection),
    )
    monkeypatch.setattr(litellm, "acompletion", provider)

    result = await _ask(service, _showing(_shown_image(tmp_path, "new.png", 10)))

    assert len(provider.requests) == 2
    assert provider.part_types(0) == ["text", "image_url"]
    assert provider.part_types(1) == ["text", "text"]
    assert litellm_media_capabilities(config) == rows_before
    assert DIRECT_IMAGE_MEDIA_CAPABILITY in rows_before
    assert litellm.model_cost.get(table_key) == table_before
    if retry_succeeds:
        assert result.unwrap().media_delivery is not None
    else:
        # Refused with and without the image: the image was not what was
        # refused, and the provider's failure is the request's.
        assert result.failure().code is ProviderErrorCode.INVALID_CONFIGURATION


async def test_a_new_image_is_withheld_and_a_proven_one_is_still_sent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    proven = _shown_image(tmp_path, "proven.png", 10)
    new = _shown_image(tmp_path, "new.png", 200)
    provider = _Provider(refuses=lambda types: types.count("image_url") == 2)
    monkeypatch.setattr(litellm, "acompletion", provider)
    service = _service("openai", "gpt-4o")

    result = await _ask(service, _showing(proven, new), _proven(proven))

    assert len(provider.requests) == 2
    assert provider.part_types(0) == ["text", "image_url", "image_url"]
    assert provider.part_types(1) == ["text", "image_url", "text"]
    assert provider.requests[1][1] == provider.requests[0][1]
    report = result.unwrap().media_delivery
    assert report is not None
    assert report.model == service.model_name
    assert report.sent == (MediaItemPresentation(sha256=_sha(proven), kind=_IMAGE),)
    assert report.refused == (MediaItemPresentation(sha256=_sha(new), kind=_IMAGE),)
    assert report.rejection == MediaRejection(
        status=400,
        message=_PROVIDER_MESSAGE,
        code="fixture_refused",
        type="invalid_request_error",
        param="input",
    )


async def test_a_refused_item_is_not_offered_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    proven = _shown_image(tmp_path, "proven.png", 10)
    refused = _shown_image(tmp_path, "refused.png", 200)
    rejection = MediaRejection(status=400, message=_PROVIDER_MESSAGE)
    history = MediaHistory(
        items=(
            *_proven(proven).items,
            MediaItemHistory(
                sha256=_sha(refused),
                showings=1,
                refused=(
                    MediaRefusal(
                        kind=_IMAGE,
                        rejection=rejection,
                        withdrawn_with=(_sha(refused),),
                    ),
                ),
            ),
        )
    )
    provider = _Provider(refuses=lambda types: types.count("image_url") == 2)
    monkeypatch.setattr(litellm, "acompletion", provider)
    service = _service("openai", "gpt-4o")

    result = await _ask(service, _showing(proven, refused), history)

    assert len(provider.requests) == 1
    assert provider.part_types(0) == ["text", "image_url", "text"]
    (standing_in,) = provider.texts(0)[1:]
    assert "refused.png" in standing_in
    assert _PROVIDER_MESSAGE in standing_in
    assert str(rejection.status) in standing_in
    report = result.unwrap().media_delivery
    assert report is not None
    assert report.sent == (MediaItemPresentation(sha256=_sha(proven), kind=_IMAGE),)
    assert report.refused == ()
    assert report.rejection is None


@pytest.mark.asyncio
async def test_a_refused_item_is_withheld_on_the_responses_path_too(
    tmp_path: Path,
) -> None:
    # Media is planned on the neutral messages, before either wire projection.
    proven = _shown_image(tmp_path, "proven.png", 10)
    refused = _shown_image(tmp_path, "refused.png", 200)
    history = MediaHistory(
        items=(
            *_proven(proven).items,
            MediaItemHistory(
                sha256=_sha(refused),
                showings=1,
                refused=(
                    MediaRefusal(
                        kind=_IMAGE,
                        rejection=MediaRejection(status=400, message=_PROVIDER_MESSAGE),
                        withdrawn_with=(_sha(refused),),
                    ),
                ),
            ),
        )
    )
    service = _service("responses", "gpt-4o")
    messages = _showing(proven, refused)

    kwargs = await _sent_request(
        service,
        messages,
        temperature=0.0,
        kwargs={},
        timeout=60.0,
        media_history=history,
    )

    parts = kwargs["input"][0]["content"]
    assert [part["type"] for part in parts] == [
        "input_text",
        "input_image",
        "input_text",
    ]
    assert _PROVIDER_MESSAGE in parts[2]["text"]


async def test_the_same_bytes_shown_again_are_sent_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    refused = _shown_image(tmp_path, "refused.png", 200)
    history = MediaHistory(
        items=(
            MediaItemHistory(
                sha256=_sha(refused),
                showings=1,
                refused=(
                    MediaRefusal(
                        kind=_IMAGE,
                        rejection=MediaRejection(status=400, message="earlier"),
                        withdrawn_with=(_sha(refused),),
                    ),
                ),
            ),
        )
    )
    provider = _Provider(refuses=lambda types: False)
    monkeypatch.setattr(litellm, "acompletion", provider)
    service = _service("openai", "gpt-4o")

    result = await _ask(service, _showing(refused, dict(refused)), history)

    # The first showing is covered by the history; the second is new.
    assert provider.part_types(0) == ["text", "text", "image_url"]
    report = result.unwrap().media_delivery
    assert report is not None
    assert report.sent == (MediaItemPresentation(sha256=_sha(refused), kind=_IMAGE),)


async def test_images_new_together_are_refused_together_and_told_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first = _shown_image(tmp_path, "first.png", 10)
    second = _shown_image(tmp_path, "second.png", 200)
    provider = _Provider(refuses=lambda types: "image_url" in types)
    monkeypatch.setattr(litellm, "acompletion", provider)
    service = _service("openai", "gpt-4o")

    result = await _ask(service, _showing(first, second))

    assert provider.part_types(1) == ["text", "text", "text"]
    standing_in = provider.texts(1)[1:]
    assert ["first.png" in text for text in standing_in] == [True, False]
    assert ["second.png" in text for text in standing_in] == [True, True]
    assert [_PROVIDER_MESSAGE in text for text in standing_in] == [True, False]
    report = result.unwrap().media_delivery
    assert report is not None
    assert report.sent == ()
    assert report.refused == (
        MediaItemPresentation(sha256=_sha(first), kind=_IMAGE),
        MediaItemPresentation(sha256=_sha(second), kind=_IMAGE),
    )


async def test_a_rejection_with_nothing_new_settles_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first = _shown_image(tmp_path, "first.png", 10)
    second = _shown_image(tmp_path, "second.png", 200)
    provider = _Provider(refuses=lambda types: "image_url" in types)
    monkeypatch.setattr(litellm, "acompletion", provider)
    service = _service("openai", "gpt-4o")

    result = await _ask(service, _showing(first, second), _proven(first, second))

    assert len(provider.requests) == 2
    assert provider.part_types(1) == ["text", "text", "text"]
    # Both were accepted before, so neither is what was refused: nothing is
    # reported, and the next request offers them again.
    assert result.unwrap().media_delivery is None
    assert _vision("gpt-4o") is True


async def test_a_new_native_pdf_goes_one_fallback_down_and_stays_there(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    document = _pdf_media_ref(tmp_path)
    provider = _Provider(refuses=lambda types: "file" in types)
    monkeypatch.setattr(litellm, "acompletion", provider)
    service = _service("openai", "gpt-4o")
    pdf_before = litellm.get_model_info("openai/gpt-4o").get("supports_pdf_input")

    result = await _ask(service, _showing(document))

    assert provider.part_types(0) == ["text", "file"]
    assert provider.part_types(1) == ["text", "image_url", "text"]
    assert _PROVIDER_MESSAGE in provider.texts(1)[-1]
    report = result.unwrap().media_delivery
    assert report is not None
    native = MediaPresentationKind.DIRECT_DOCUMENT
    pages = MediaPresentationKind.PDF_RENDERED_PAGES
    assert report.refused == (
        MediaItemPresentation(sha256=_sha(document), kind=native),
    )
    assert report.sent == (MediaItemPresentation(sha256=_sha(document), kind=pages),)
    assert (
        litellm.get_model_info("openai/gpt-4o").get("supports_pdf_input") == pdf_before
    )
    assert pdf_before is True

    assert report.rejection is not None
    history = MediaHistory(
        items=(
            MediaItemHistory(
                sha256=_sha(document),
                showings=1,
                proven=(pages,),
                refused=(
                    MediaRefusal(
                        kind=native,
                        rejection=report.rejection,
                        withdrawn_with=(_sha(document),),
                    ),
                ),
            ),
        )
    )
    await _ask(service, _showing(document), history)

    assert len(provider.requests) == 3
    assert provider.part_types(2) == ["text", "image_url", "text"]


async def test_the_providers_message_is_the_masked_whole_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    long_message = "refused " * 1_000
    provider = _Provider(
        refuses=lambda types: "image_url" in types,
        error=lambda: _provider_rejection(message=long_message),
    )
    monkeypatch.setattr(litellm, "acompletion", provider)
    service = _service("openai", "gpt-4o")

    result = await _ask(service, _showing(_shown_image(tmp_path, "new.png", 10)))

    report = result.unwrap().media_delivery
    assert report is not None and report.rejection is not None
    assert report.rejection.message == long_message.strip()
    assert len(report.rejection.message) > 2_000


async def test_a_rejection_masks_every_credential_the_request_carried(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secret_access_key = "fixture-aws-secret-access-key-51c2"  # pragma: allowlist secret
    bearer_token = "fixture-bearer-token-9d07"  # pragma: allowlist secret
    provider = _Provider(
        refuses=lambda types: "image_url" in types,
        error=lambda: _provider_rejection(
            message=(
                f"signed with {secret_access_key}, "
                f"authorized as Bearer {bearer_token}, and refused"
            )
        ),
    )
    monkeypatch.setattr(litellm, "acompletion", provider)
    service = _service(
        "openai",
        "gpt-4o",
        args={
            "aws_secret_access_key": secret_access_key,
            "extra_headers": {"Authorization": f"Bearer {bearer_token}"},
        },
    )

    result = await _ask(service, _showing(_shown_image(tmp_path, "new.png", 10)))

    report = result.unwrap().media_delivery
    assert report is not None and report.rejection is not None
    assert report.rejection.message == (
        f"signed with {CREDENTIAL_MASK}, authorized as {CREDENTIAL_MASK}, and refused"
    )


async def test_a_rejection_without_a_parsed_body_keeps_the_response_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # litellm's Responses route raises with no `body`; the exception it wraps
    # carries the response text.
    response_text = (
        '{"error": {"message": "' + _PROVIDER_MESSAGE + '", "code": "fixture_refused"}}'
    )

    def _wrapped() -> Exception:
        inner = RuntimeError("transport")
        inner.message = response_text  # type: ignore[attr-defined]
        outer = litellm.BadRequestError(
            "litellm wrapped it", model="m", llm_provider="openai"
        )
        outer.__cause__ = inner
        return outer

    provider = _Provider(refuses=lambda types: "image_url" in types, error=_wrapped)
    monkeypatch.setattr(litellm, "acompletion", provider)
    service = _service("openai", "gpt-4o")

    result = await _ask(service, _showing(_shown_image(tmp_path, "new.png", 10)))

    report = result.unwrap().media_delivery
    assert report is not None and report.rejection is not None
    assert report.rejection.message == _PROVIDER_MESSAGE
    assert report.rejection.code == "fixture_refused"
    assert report.rejection.status == 400


async def test_the_history_never_reaches_the_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    proven = _shown_image(tmp_path, "proven.png", 10)
    sent: list[dict[str, object]] = []

    async def _record(**kwargs: object) -> object:
        sent.append(kwargs)
        return _response("ok")

    monkeypatch.setattr(litellm, "acompletion", _record)
    service = _service("openai", "gpt-4o")

    await _ask(service, _showing(proven), _proven(proven))

    assert MEDIA_HISTORY_KEY not in sent[0]


# ── A rejection that was not about the media ────────────────────────────────
# An upstream that refuses something else in the request, for instance an
# `include` it does not serve, refuses the retry as well.


async def test_a_refusal_of_something_else_leaves_a_stated_capability_and_surfaces(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    provider = _Provider(refuses=lambda types: True)
    monkeypatch.setattr(litellm, "acompletion", provider)
    service = _service("openai", "gpt-4o")
    rows_before = litellm_media_capabilities(_model_config("openai", "gpt-4o"))

    result = await _ask(service, _showing(_shown_image(tmp_path, "new.png", 10)))

    assert len(provider.requests) == 2
    failure = result.failure()
    assert failure.code is ProviderErrorCode.INVALID_CONFIGURATION
    assert litellm_media_capabilities(_model_config("openai", "gpt-4o")) == rows_before
    assert _vision("gpt-4o") is True


async def test_a_refusal_of_something_else_preserves_an_unknown_models_capabilities(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    provider = _Provider(refuses=lambda types: True)
    monkeypatch.setattr(litellm, "acompletion", provider)
    service = _service("openai", "glm-5.3-flash")

    result = await _ask(service, _showing(_shown_image(tmp_path, "new.png", 10)))

    assert len(provider.requests) == 2
    assert result.failure().code is ProviderErrorCode.INVALID_CONFIGURATION
    assert DIRECT_IMAGE_MEDIA_CAPABILITY in litellm_media_capabilities(
        service.model_config
    )


async def test_a_refusal_beside_an_operator_statement_is_completion_owned(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    provider = _Provider(refuses=lambda types: "image_url" in types)
    monkeypatch.setattr(litellm, "acompletion", provider)
    service = _service("openai", "glm-5.3-flash", supports_pdf_input=True)
    table_key = "openai/glm-5.3-flash"
    table_before = litellm.model_cost.get(table_key)

    result = await _ask(service, _showing(_shown_image(tmp_path, "new.png", 10)))

    assert result.unwrap().content == "ok"
    assert litellm.model_cost.get(table_key) == table_before
    assert DIRECT_DOCUMENT_MEDIA_CAPABILITY in litellm_media_capabilities(
        service.model_config
    )
    report = result.unwrap().media_delivery
    assert report is not None and len(report.refused) == 1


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
