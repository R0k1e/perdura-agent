"""What native code shows stays in the sealed tail until Maintenance.

Each test drives a native Host with a scripted provider and reads the images
in the requests the provider received. Code that ends within the code tool's
wait gives its images in the tool result; code that ends in the background
gives them with the input that reports its end. A Host that restarts in
between gives them again from what was recorded, and never twice.
"""

from __future__ import annotations

import base64
import json
from itertools import pairwise
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import (
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.inference_phases import SETTLED_PHASES
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    ProviderRefusal,
    ScriptedModel,
    ScriptedTurn,
    UnmeasuredInferenceServer,
    code_tool_turn,
    scripted_inference,
    write_scripted_models,
)
from helpers.raster_fixtures import declared_png, solid_png
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
)
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.context_sections import MEDIA_CHARS
from perdura.primitive.identities import ContextId
from PIL import Image

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

# A model each provider route can attach images for.
_MODEL = "gpt-5.6-terra"
_PHOTO = solid_png(200, 30, 30, side=8)
_PHOTO_DATA = base64.b64encode(_PHOTO).decode("ascii")
_OVERLOADED = ProviderRefusal(
    status=503,
    body={"error": {"message": "The model is overloaded.", "type": "overloaded"}},
)
# One pixel more than the decoder accepts, declared by the header alone.
assert Image.MAX_IMAGE_PIXELS is not None
_OVERSIZED = declared_png(Image.MAX_IMAGE_PIXELS // 2 + 1, 2)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program shows two fixed fixture images and reports what happened.",
)
def _show_program() -> str:
    """Show the photo and an image above the decoder limit; report both."""

    return (
        f"photo = me.workspace / 'photo.png'\n"
        f"photo.write_bytes({_PHOTO!r})\n"
        f"big = me.workspace / 'big.png'\n"
        f"big.write_bytes({_OVERSIZED!r})\n"
        "shown = await show(path=str(photo))\n"
        "try:\n"
        "    await show(path=str(big))\n"
        "    refused = None\n"
        "except Exception as failure:\n"
        "    refused = str(getattr(getattr(failure, 'error', None), 'code', ''))\n"
        "documented = 'not available to code' not in str(await man('show'))\n"
        "[shown['type'], refused, 'show' in me.tools, documented]"
    )


_SHOW = _show_program()


def _images(payload: object) -> list[str]:
    """The base64 data of every image part in a request, in request order."""

    found: list[str] = []

    def walk(value: object) -> None:
        if isinstance(value, dict):
            if value.get("type") in {"image_url", "input_image"}:
                raw = value.get("image_url")
                url = raw.get("url") if isinstance(raw, dict) else raw
                found.append(str(url).split(";base64,", 1)[-1])
                return
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(payload)
    return found


async def _state(host: LaneHost, context: str) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda _snapshot: True,
        what="its current state",
    )


async def _all_settled(host: LaneHost, context: str, runs: int) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda snapshot: len(snapshot.inference_facts) == runs
        and all(fact.phase in SETTLED_PHASES for fact in snapshot.inference_facts),
        what=f"{runs} settled inferences",
    )


@pytest.mark.parametrize("provider", ["openai", "responses"])
async def test_an_image_code_shows_within_its_wait_is_in_the_tool_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    script: tuple[ScriptedTurn, ...] = (
        code_tool_turn("Show the photo.", _SHOW),
        "I see it.",
        "Nothing more.",
        "Still here.",
    )
    async with scripted_inference(
        tmp_path, monkeypatch, script, provider=provider, model_name=_MODEL
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Show me the photo")
            await converse(host, context, "Anything else?")
        async with open_lane_host(tmp_path) as host:
            await converse(host, context, "And after restart?")
            state = await _state(host, context)
        (settled,) = state.code_run_ends
        assert settled.outcome is CodeRunOutcome.SUCCEEDED, (
            settled.traceback or settled.detail
        )
        assert settled.value_excerpt == (
            "['media', 'media_boundary_error', True, True]"
        )
        first, answer, later, restarted = inference.received_payloads
        # The catalog names show with its signature.
        assert "show(source: object = None" in json.dumps(first)
        assert _images(first) == []
        # The accepted photo stays in the sealed tail across a restart.
        assert _images(answer) == [_PHOTO_DATA]
        assert _images(later) == [_PHOTO_DATA]
        assert _images(restarted) == [_PHOTO_DATA]


async def test_a_text_page_stays_where_code_showed_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script: tuple[ScriptedTurn, ...] = (
        code_tool_turn(
            "Show the page.",
            "page = me.workspace / 'page.txt'\n"
            "page.write_text('orchid' + ' purple')\n"
            "await show(path=str(page))",
        ),
        "I see it.",
        "Seen again.",
    )
    async with scripted_inference(
        tmp_path, monkeypatch, script, model_name=_MODEL
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Show the page.")
            await converse(host, context, "And now?")
        _, answer, later = inference.received_payloads
        assert "orchid purple" in json.dumps(answer)
        assert "orchid purple" in json.dumps(later)


async def test_a_removed_photo_is_named_after_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script: tuple[ScriptedTurn, ...] = (
        code_tool_turn("Show the photo.", _SHOW),
        code_tool_turn("Maintain.", "await me.maintain('clear the tail')"),
        "Requested.",
        code_tool_turn("Clear the tail.", "me.context.tail[:] = []"),
        "Maintained.",
        "Seen again.",
    )
    async with scripted_inference(
        tmp_path, monkeypatch, script, model_name=_MODEL
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Show the photo.")
            await _all_settled(host, context, 2)
            await converse(host, context, "And now?")
        later = inference.received_payloads[-1]
        assert not _images(later)
        assert "photo.png" in json.dumps(later)
        assert "await show(path=" in json.dumps(later)


async def test_an_image_code_shows_in_the_background_comes_with_its_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script: tuple[ScriptedTurn, ...] = (
        code_tool_turn("Show the photo.", _SHOW, background=True),
        "Waiting for it.",
        "I see it.",
        "Seen again.",
    )
    async with scripted_inference(
        tmp_path, monkeypatch, script, model_name=_MODEL
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Show me the photo")
            await _all_settled(host, context, 2)
            await converse(host, context, "And now?")
        submitted, told_running, woken, later = inference.received_payloads
        assert _images(later) == [_PHOTO_DATA]
        assert _images(submitted) == []
        assert _images(told_running) == []
        assert _images(woken) == [_PHOTO_DATA]


async def _stop_during_a_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> anyio.Event:
    """Make the next refused request wait long to retry, and say when it waits."""

    await set_instance_settings(
        tmp_path,
        (
            "--retry",
            json.dumps({"max_attempts": 5, "wait_min": 50.0, "wait_max": 50.0}),
        ),
    )
    waiting = anyio.Event()
    publish = BindableRuntimeDiagnosticSink.publish

    def observe(
        self: BindableRuntimeDiagnosticSink, diagnostic: RuntimeDiagnosticDraft
    ) -> None:
        if diagnostic.code is RuntimeDiagnosticCode.INFERENCE_RETRY:
            waiting.set()
        publish(self, diagnostic)

    monkeypatch.setattr(BindableRuntimeDiagnosticSink, "publish", observe)
    return waiting


@pytest.mark.parametrize("background", [False, True], ids=["inline", "background"])
async def test_a_restarted_host_shows_the_image_once_from_its_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, background: bool
) -> None:
    waiting = await _stop_during_a_retry(tmp_path, monkeypatch)
    shown = code_tool_turn("Show the photo.", _SHOW, background=background)
    script: tuple[ScriptedTurn, ...] = (
        (shown, "Waiting for it.", _OVERLOADED, "I see it.")
        if background
        else (shown, _OVERLOADED, "I see it.")
    )
    async with scripted_inference(
        tmp_path, monkeypatch, script, model_name=_MODEL
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Show me the photo")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await waiting.wait()
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            await view_context(server.services.runtime, ContextId(context))
            state = await _all_settled(host, context, 2 if background else 1)
        assert all(
            fact.phase is RunPhase.SUCCEEDED for fact in state.inference_facts
        ), state.inference_facts
        refused, answered = inference.received_payloads[-2:]
        assert _images(refused) == [_PHOTO_DATA]
        assert _images(answered) == [_PHOTO_DATA]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program shows one fixed fixture image a counted number of times.",
)
def _show_many_program(times: int) -> str:
    return (
        f"photo = me.workspace / 'photo.png'\n"
        f"photo.write_bytes({_PHOTO!r})\n"
        f"for _ in range({times:d}):\n"
        "    await show(path=str(photo))\n"
        "'shown'"
    )


class _MeasuredPhoto(UnmeasuredInferenceServer):
    def input_tokens(self, request_payload: object) -> int:
        return 10000 if _images(request_payload) else 0


async def test_measured_input_counts_the_photo_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    with _MeasuredPhoto(
        (code_tool_turn("Show.", _show_many_program(1)), "Seen.")
    ) as server:
        await write_scripted_models(
            tmp_path, server.port, (ScriptedModel(model_name=_MODEL),)
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            run = await converse(host, context, "Show me the photo")
            state = await _state(host, context)
            path = f"/ui-api/v1/contexts/{context}/inferences/{run}/requests"
            requests = (await host.http.get(path)).json()["items"]
            last = next(item for item in requests if item["turn"] == 1)
            recorded = (await host.http.get(f"{path}/{last['request_id']}")).json()
        _, sent = server.received_payloads
        assert _images(sent) == [_PHOTO_DATA]
        assert isinstance(sent, dict)
        messages = recorded["messages"]
        chars = sum(a["role"] == b["role"] == "user" for a, b in pairwise(messages))
        for message in messages:
            content = message["content"]
            chars += (
                len(content)
                if isinstance(content, str)
                else sum(len(part["text"]) for part in content if "text" in part)
            )
        chars += sum(
            len(call["function"]["arguments"])
            for message in sent["messages"]
            for call in message.get("tool_calls") or ()
        )
        model = state.inferences[0].model_id
        assert state.sections.head.chars_per_token[model] == pytest.approx(
            (chars + MEDIA_CHARS) / 10000
        )


async def test_images_that_do_not_fit_are_carried_on_after_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Images take room in a request; those it cannot hold reach the next one.

    Twelve images do not fit the context, so the inference that called the
    code ends full without sending them. The inference that goes on after
    Maintenance carries as many as fit and names the rest.
    """

    script: tuple[ScriptedTurn, ...] = (
        code_tool_turn("Show the photos.", _show_many_program(12)),
        "Maintained.",
        "I see them.",
    )
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    with UnmeasuredInferenceServer(script) as inference:
        await write_scripted_models(
            tmp_path,
            inference.port,
            (ScriptedModel(model_name=_MODEL, context_window=15_000, max_tokens=1024),),
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Show me the photos")
            state = await _all_settled(host, context, 3)
    facts = state.inference_facts
    assert {fact.phase for fact in facts} == {RunPhase.SUCCEEDED}, facts
    assert any(admission.maintenance for admission in state.inferences)
    submitted, maintained, continued = inference.received_payloads[:3]
    assert _images(submitted) == []
    assert _images(maintained) == []
    carried = _images(continued)
    assert carried and set(carried) == {_PHOTO_DATA}, json.dumps(continued)[-3000:]
    assert len(carried) < 12
    left_out = _left_out(continued)
    assert left_out["left_out"] == 12 - len(carried)
    items = left_out["items"]
    assert isinstance(items, list)
    assert all(str(item).endswith("photo.png") for item in items)


async def test_one_code_run_gives_at_most_twenty_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script: tuple[ScriptedTurn, ...] = (
        code_tool_turn("Show the photos.", _show_many_program(25)),
        "I see them.",
    )
    async with scripted_inference(
        tmp_path, monkeypatch, script, model_name=_MODEL
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Show me the photos")
            state = await _state(host, context)
    (record,) = state.code_runs
    assert len(record.shown) == 25
    answered = inference.received_payloads[1]
    assert _images(answered) == [_PHOTO_DATA] * 20
    left_out = _left_out(answered)
    assert left_out["left_out"] == 5
    items = left_out["items"]
    assert isinstance(items, list) and len(items) == 5


def _left_out(payload: object) -> dict[str, object]:
    """The note a request carries for shown items it left out."""

    def strings(value: object) -> list[str]:
        if isinstance(value, str):
            return [value]
        if isinstance(value, dict):
            return [text for item in value.values() for text in strings(item)]
        if isinstance(value, list):
            return [text for item in value for text in strings(item)]
        return []

    for text in strings(payload):
        start = text.find('{"left_out"')
        if start >= 0:
            note, _ = json.JSONDecoder().raw_decode(text, start)
            assert isinstance(note, dict)
            return note
    raise AssertionError("no shown item was left out")
