"""A rejected image neither rewrites a stated capability nor is offered again.

Contract (decision a-rejected-image-does-not-rewrite-a-stated-capability),
through the Public HTTP run API with a real sandbox, the real litellm service
and a scripted local endpoint, on the configuration the defect was observed
on: model `gpt-5.6-terra` on the `responses` provider, where a shown image is
an `input_image` part inside the `function_call_output` of its code call.

An image that does not decode is refused by `show()` and never reaches a
request. An image that decodes and that the endpoint refuses is sent once: the
request is sent once more without it, every later request carries the
endpoint's own error where it was, images the endpoint accepted before keep
being sent, and litellm's statement about the model is unchanged. What was
refused is read from the committed Context log, so an inference that goes on
under a Host opened again on the same instance builds the same request.
"""

from __future__ import annotations

import base64
import io
import struct
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import TypedDict

import httpx
import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import (
    PARK_PROGRAM,
    parked,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token, open_test_http_client
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    ExecutePythonTurn,
    ProviderRefusal,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    owned_context_permissions,
    read_written_json_object,
)
from perdura.abi.json import JsonObject
from perdura.plugins.builtin.litellm.sdk import bind as _litellm_bind
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from PIL import Image
from pydantic import TypeAdapter
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

litellm = _litellm_bind("litellm")
ResponsesAPIResponse = _litellm_bind(
    "litellm.types.llms.openai", "ResponsesAPIResponse"
)

_MODEL = "gpt-5.6-terra"
_LITELLM_MODEL = f"openai/{_MODEL}"
_REFUSAL_STATUS = 400
_REFUSAL_MESSAGE = "fixture-endpoint: image payload refused, reference 7f3a9c"
_JSON_OBJECT = TypeAdapter(JsonObject)


def _solid_png(colour: tuple[int, int, int]) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), colour).save(buffer, "PNG")
    return buffer.getvalue()


def _chunk(kind: bytes, body: bytes) -> bytes:
    return (
        struct.pack(">I", len(body))
        + kind
        + body
        + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
    )


def _png_with_short_image_data() -> bytes:
    """A PNG whose signature, header and checksums are valid and whose image
    data inflates to less than its 480x480 header requires."""
    header = struct.pack(">IIBBBBB", 480, 480, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(b"\x00" * 14_880))
        + _chunk(b"IEND", b"")
    )


_ACCEPTED_PNG = _solid_png((200, 30, 30))
_REFUSED_PNG = _solid_png((30, 30, 200))
_LATER_PNG = _solid_png((30, 200, 30))
_UNDECODABLE_PNG = _png_with_short_image_data()

_KNOWN_IMAGES = {
    base64.b64encode(_ACCEPTED_PNG).decode("ascii"): "accepted.png",
    base64.b64encode(_REFUSED_PNG).decode("ascii"): "refused.png",
    base64.b64encode(_LATER_PNG).decode("ascii"): "later.png",
    base64.b64encode(_UNDECODABLE_PNG).decode("ascii"): "result.png",
}


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="This producer inserts only scenario-owned image paths and display options into the fixed presentation probe.",
)
def _show_turn(name: str, payload: bytes, binding: str) -> ExecutePythonTurn:
    """Write one file into the workspace, show it, and bind what happened."""
    return execute_python_turn(
        f"Writing {name} and showing it.",
        f"""from pathlib import Path

_path = Path(me.workspace) / {name!r}
with open(_path, "wb") as _stream:
    _stream.write({payload!r})
del _stream
try:
    _shown = await show(path=str(_path))
    {binding} = {{"type": _shown["type"], "media_type": _shown["media_type"]}}
except Exception as _exc:
    _error = getattr(_exc, "error", None)
    {binding} = {{
        "refused": True,
        "code": str(getattr(_error, "code", "")),
        "category": str(getattr(getattr(_error, "category", ""), "value", "")),
        "details": {{
            str(_key): str(_value)
            for _key, _value in dict(getattr(_error, "details", None) or {{}}).items()
        }},
    }}""",
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The only generated syntax is a scenario step binding whose suffix is an integer supplied by this test.",
)
def _idle_turn(index: int) -> ExecutePythonTurn:
    return execute_python_turn(
        "Taking one further CodeRun.", f"later_step_{index} = {index}"
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Bindings name values already created by the image scenario; this producer emits only a report dictionary and JSON file return.",
)
def _report_turn(*bindings: str) -> ExecutePythonTurn:
    fields = ", ".join(f"{binding!r}: {binding}" for binding in bindings)
    return execute_python_turn(
        "Reporting what each show did.",
        f"report = {{{fields}}}\n" + written_report_return(),
    )


def _parts(payload: object) -> Iterator[JsonObject]:
    """Every content part of a request body, on either wire.

    Responses carries a code call's result as the `output` list of a
    `function_call_output` item and a message as a `content` list; Chat
    Completions carries both as a message's `content` list.
    """
    if not isinstance(payload, dict):
        return
    body = _JSON_OBJECT.validate_python(payload)
    for source in ("input", "messages"):
        items = body.get(source, [])
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            for key in ("output", "content"):
                value = item.get(key)
                if isinstance(value, list):
                    yield from (part for part in value if isinstance(part, dict))


def _image_name(part: JsonObject) -> str | None:
    """The fixture image a part carries, or None for a part that is no image."""
    if part.get("type") not in ("input_image", "image_url"):
        return None
    raw = part.get("image_url")
    url = raw.get("url") if isinstance(raw, dict) else raw
    if not isinstance(url, str) or ";base64," not in url:
        return "<unrecognised image>"
    return _KNOWN_IMAGES.get(url.split(";base64,", 1)[1], "<unknown image>")


class _ObservedRequest(TypedDict):
    images: list[str]
    texts: list[str]
    refused: bool


class _Endpoint(QueuedInferenceServer):
    """Refuses every request that carries one named image, as a provider does."""

    def __init__(self, responses: tuple[ScriptedTurn, ...], *, refuses: str) -> None:
        super().__init__(responses)
        self._refuses = refuses
        self.requests: list[_ObservedRequest] = []

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        images: list[str] = []
        texts: list[str] = []
        for part in _parts(request.payload):
            name = _image_name(part)
            if name is not None:
                images.append(name)
            text = part.get("text")
            if isinstance(text, str):
                texts.append(text)
        refused = self._refuses in images
        if (
            not refused
            and (answer := super()._answer_outside_the_script(request)) is not None
        ):
            # The request after a written report only ends the inference.
            return answer
        self.requests.append({"images": images, "texts": texts, "refused": refused})
        if not refused:
            return None
        return ProviderRefusal(
            status=_REFUSAL_STATUS,
            body={
                "error": {
                    "message": _REFUSAL_MESSAGE,
                    "type": "invalid_request_error",
                    "param": "input",
                    "code": "fixture_image_refused",
                }
            },
        )


@pytest.fixture(autouse=True)
def isolated_litellm_model_table(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Each test owns an isolated LiteLLM model metadata table."""
    table = {
        key: dict(entry) if isinstance(entry, dict) else entry
        for key, entry in litellm.model_cost.items()
    }
    monkeypatch.setattr(litellm, "model_cost", table)
    name = next(iter(litellm.model_cost))
    litellm.register_model(
        {name: dict(litellm.model_cost[name])}, persist_across_reloads=False
    )
    yield
    monkeypatch.undo()
    name = next(iter(litellm.model_cost))
    litellm.register_model(
        {name: dict(litellm.model_cost[name])}, persist_across_reloads=False
    )


async def _run(
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    programs: tuple[ExecutePythonTurn, ...],
    *,
    refuses: str,
    model: str = _MODEL,
) -> tuple[JsonObject, list[_ObservedRequest]]:
    store_root.mkdir(parents=True, exist_ok=True)
    # The CodeRuns only write and show workspace files, which needs no WorkItem.
    with _Endpoint(programs, refuses=refuses) as endpoint:
        await configure_local_provider(
            store_root,
            endpoint.port,
            monkeypatch,
            provider="responses",
            model_name=model,
        )
        async with open_test_http_client(store_root) as client:
            run = await execute_agent_program(
                client,
                "render images and check them",
                permissions=owned_context_permissions(),
            )

            context_id = ContextId(run.context_id)

            report = await read_written_json_object(
                store_root, context_id, context="rejected image run"
            )

            return (report, endpoint.requests)


def _states_vision() -> object:
    return litellm.get_model_info(_LITELLM_MODEL).get("supports_vision")


@pytest.mark.anyio
async def test_a_media_run_preserves_the_standard_sdk_serialization_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, requests = await _run(
        tmp_path / "instance",
        monkeypatch,
        (
            _show_turn("accepted.png", _ACCEPTED_PNG, "shown"),
            _report_turn("shown"),
        ),
        refuses="never-refused.png",
    )
    assert report["shown"] == {"type": "media", "media_type": "image/png"}
    assert requests[-1]["images"] == ["accepted.png"]
    response = ResponsesAPIResponse.model_validate(
        {
            "id": "resp_after_media",
            "created_at": 1,
            "output": [],
            "usage": {"input_tokens": 18, "output_tokens": 7, "total_tokens": 25},
        }
    )
    dumped = response.model_dump(mode="json", exclude={"usage"}, by_alias=True)
    assert dumped["id"] == "resp_after_media"
    assert "usage" not in dumped


@pytest.mark.anyio
async def test_a_rejected_image_for_an_unknown_model_preserves_other_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = "perdura-unknown-media-fixture"
    key = f"openai/{model}"
    media_fields = (
        "supports_vision",
        "supports_pdf_input",
        "supports_audio_input",
        "supports_video_input",
    )
    before = {
        field: (litellm.model_cost.get(key) or {}).get(field) for field in media_fields
    }
    report, requests = await _run(
        tmp_path / "instance",
        monkeypatch,
        (
            _show_turn("accepted.png", _ACCEPTED_PNG, "accepted_show"),
            _show_turn("refused.png", _REFUSED_PNG, "refused_show"),
            _show_turn("later.png", _LATER_PNG, "later_show"),
            _report_turn("accepted_show", "refused_show", "later_show"),
        ),
        refuses="refused.png",
        model=model,
    )
    assert report["later_show"] == {"type": "media", "media_type": "image/png"}
    assert requests[-1]["images"] == ["accepted.png", "later.png"]
    assert {
        field: (litellm.model_cost.get(key) or {}).get(field) for field in media_fields
    } == before


@pytest.mark.anyio
async def test_an_undecodable_image_is_refused_at_show_and_never_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stated_before = _states_vision()

    report, requests = await _run(
        tmp_path / "instance",
        monkeypatch,
        (
            _show_turn("result.png", _UNDECODABLE_PNG, "first_show"),
            _show_turn("later.png", _LATER_PNG, "second_show"),
            _report_turn("first_show", "second_show"),
        ),
        refuses="result.png",
    )

    first_show = report["first_show"]
    assert isinstance(first_show, dict)
    assert first_show.get("refused") is True
    assert first_show["code"] == "media_boundary_error"
    assert first_show["category"] == "validation"
    details = first_show["details"]
    assert isinstance(details, dict)
    assert details["expected_media_type"] == "image/png"
    assert details["actual_media_type"] == "application/octet-stream"
    assert details["plan_kind"] == "unsupported"
    assert report["second_show"] == {"type": "media", "media_type": "image/png"}
    assert [request["refused"] for request in requests] == [False] * len(requests)
    carried = [name for request in requests for name in request["images"]]
    assert set(carried) == {"later.png"}
    assert stated_before is True
    assert _states_vision() is True


@pytest.mark.anyio
async def test_an_image_the_provider_refuses_is_sent_once_and_then_withdrawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stated_before = _states_vision()

    report, requests = await _run(
        tmp_path / "instance",
        monkeypatch,
        (
            _show_turn("accepted.png", _ACCEPTED_PNG, "accepted_show"),
            _show_turn("refused.png", _REFUSED_PNG, "refused_show"),
            _idle_turn(1),
            _idle_turn(2),
            _show_turn("later.png", _LATER_PNG, "later_show"),
            _report_turn("accepted_show", "refused_show", "later_show"),
        ),
        refuses="refused.png",
    )

    media = {"type": "media", "media_type": "image/png"}
    assert report == {
        "accepted_show": media,
        "refused_show": media,
        "later_show": media,
    }
    refused_at = [index for index, request in enumerate(requests) if request["refused"]]
    assert len(refused_at) == 1
    rejected = requests[refused_at[0]]
    assert sorted(rejected["images"]) == ["accepted.png", "refused.png"]
    after = requests[refused_at[0] + 1 :]
    # The retry and the three CodeRuns after it: each is one request, none
    # repeats the refused image, and each still carries the image accepted
    # before it.
    assert len(after) == 4
    for request in after:
        assert "accepted.png" in request["images"]
        standing_in = [
            text
            for text in request["texts"]
            if "refused.png" in text
            and str(_REFUSAL_STATUS) in text
            and _REFUSAL_MESSAGE in text
        ]
        assert len(standing_in) == 1
    assert "later.png" in requests[-1]["images"]
    assert stated_before is True
    assert _states_vision() is True


# Waits inline on a file no one writes: the first Host closes while it runs,
# and the inference goes on under the next Host.
_WAIT = execute_python_turn(
    "Waiting for a file that is never written.",
    """import asyncio
from pathlib import Path

_release = Path(me.workspace) / "never-written"
while not _release.exists():
    await asyncio.sleep(0.05)""",
)
_END = execute_python_turn("Ending the inference.", PARK_PROGRAM)


@pytest.mark.anyio
async def test_a_host_opened_again_sends_what_the_first_one_settled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    store_root.mkdir(parents=True)
    script = (
        _show_turn("accepted.png", _ACCEPTED_PNG, "accepted_show"),
        _show_turn("refused.png", _REFUSED_PNG, "refused_show"),
        # The request that decides the next CodeRun is the first to carry the
        # refused image: it is rejected, retried, and its answer waits.
        _WAIT,
        _idle_turn(1),
        _END,
    )
    with _Endpoint(script, refuses="refused.png") as endpoint:
        await configure_local_provider(
            store_root,
            endpoint.port,
            monkeypatch,
            provider="responses",
            model_name=_MODEL,
        )
        first_host = create_test_http_app(store_root)
        async with first_host.router.lifespan_context(first_host):
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=first_host),
                token=http_app_token(first_host),
            ) as client:
                started_result = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="show two images, then wait",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:rejected-image-restart"),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()
                context_id = ContextId(started.context_id)
                await wait_for_context_state(
                    host_server_state(first_host),
                    context_id=str(context_id),
                    predicate=lambda snapshot: len(snapshot.code_runs) == 3
                    and bool(snapshot.running_code),
                    what="the third CodeRun to wait",
                )
        sent_by_the_first_host = len(endpoint.requests)

        # The inference goes on under a new Host, which rebuilds its requests
        # from the committed log.
        second_host = create_test_http_app(store_root)
        async with second_host.router.lifespan_context(second_host):
            execution_state = await wait_for_context_state(
                host_server_state(second_host),
                context_id=str(context_id),
                predicate=lambda snapshot: parked(snapshot)
                and len(snapshot.code_run_ends) == 5,
                what="the inference to end under the second Host",
            )
            assert run_outcome(execution_state).status is RunOutcomeStatus.RETURNED
        requests = endpoint.requests

    before, after = (
        requests[:sent_by_the_first_host],
        requests[sent_by_the_first_host:],
    )
    assert [request["refused"] for request in before].count(True) == 1
    # The request after the waiting CodeRun and the one after the last.
    assert len(after) == 2, after
    for request in after:
        assert request["refused"] is False
        assert request["images"] == ["accepted.png"]
        standing_in = [
            text
            for text in request["texts"]
            if "refused.png" in text and _REFUSAL_MESSAGE in text
        ]
        assert len(standing_in) == 1
    assert _states_vision() is True


@pytest.mark.anyio
async def test_a_new_inference_remembers_the_provider_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        _show_turn("refused.png", _REFUSED_PNG, "refused_show"),
        "Seen.",
        "Next.",
    )
    with _Endpoint(script, refuses="refused.png") as endpoint:
        await configure_local_provider(
            tmp_path,
            endpoint.port,
            monkeypatch,
            provider="responses",
            model_name=_MODEL,
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Show the image.")
        async with open_lane_host(tmp_path) as host:
            await converse(host, context, "What happened?")
        assert [r["refused"] for r in endpoint.requests] == [False, True, False, False]
        assert any(_REFUSAL_MESSAGE in text for text in endpoint.requests[-1]["texts"])
