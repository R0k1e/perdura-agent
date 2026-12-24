"""What native code shows reaches the model once, when its code ends.

Each test drives a native Host with a scripted provider and reads the images
in the requests the provider received. Code that ends within the code tool's
wait gives its images in the tool result; code that ends in the background
gives them with the input that reports its end. A Host that restarts in
between gives them again from what was recorded, and never twice.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import (
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    ProviderRefusal,
    QueuedInferenceServer,
    ScriptedModel,
    ScriptedTurn,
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
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId
from PIL import Image

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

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


async def _state(host: LaneHost, context: str) -> ContextState:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda _snapshot: True,
        what="its current state",
    )


async def _all_settled(host: LaneHost, context: str, runs: int) -> ContextState:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda snapshot: len(inference_read_facts(snapshot)) == runs
        and all(
            fact.phase in SETTLED_RUN_PHASES for fact in inference_read_facts(snapshot)
        ),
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
    )
    async with scripted_inference(
        tmp_path, monkeypatch, script, provider=provider, model_name=_MODEL
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Show me the photo")
            await converse(host, context, "Anything else?")
            state = await _state(host, context)
        (settled,) = state.code_runs.settled
        assert settled.outcome is CodeRunOutcome.SUCCEEDED, (
            settled.traceback or settled.detail
        )
        assert settled.value_excerpt == (
            "['media', 'media_boundary_error', True, True]"
        )
        first, answer, later = inference.received_payloads
        # The catalog names show with its signature.
        assert "show(source: object = None" in json.dumps(first)
        assert _images(first) == []
        # The photo, once; the image above the decoder limit, never.
        assert _images(answer) == [_PHOTO_DATA]
        assert _images(later) == []


async def test_an_image_code_shows_in_the_background_comes_with_its_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script: tuple[ScriptedTurn, ...] = (
        code_tool_turn("Show the photo.", _SHOW, background=True),
        "Waiting for it.",
        "I see it.",
    )
    async with scripted_inference(
        tmp_path, monkeypatch, script, model_name=_MODEL
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Show me the photo")
            await _all_settled(host, context, 2)
        submitted, told_running, woken = inference.received_payloads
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
            await server.services.runtime.snapshot(ContextId(context))
            state = await _all_settled(host, context, 2 if background else 1)
        assert all(
            fact.phase is RunPhase.SUCCEEDED for fact in inference_read_facts(state)
        ), inference_read_facts(state)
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
    with QueuedInferenceServer(script) as inference:
        await write_scripted_models(
            tmp_path,
            inference.port,
            (ScriptedModel(model_name=_MODEL, context_window=15_000),),
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Show me the photos")
            state = await _all_settled(host, context, 3)
    facts = inference_read_facts(state)
    assert {fact.phase for fact in facts} == {RunPhase.SUCCEEDED}, facts
    assert any(admission.maintenance for admission in state.code_runs.admissions)
    submitted, maintained, continued = inference.received_payloads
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
    (record,) = state.code_runs.records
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
