"""A model change is one delta of a retained conversation, including across restart."""

from pathlib import Path

import pytest
from helpers.conversation_runs import (
    converse,
    first_step_full_context,
    personal_context_id,
)
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    SCRIPTED_PROVIDER_API_KEY,
    QueuedInferenceServer,
    ScriptedModel,
    code_tool_turn,
    execute_python_turn,
    write_scripted_models,
)
from helpers.recorded_step import RecordedStepPrompt

pytestmark = pytest.mark.contract_family("runtime.context")
_OTHER_MODEL_ID = "other-model"


def _model_changes(prompt: RecordedStepPrompt) -> list[tuple[str, str]]:
    changes = []
    for message in prompt.full_context:
        if not isinstance(message.content, str):
            continue
        for line in message.content.splitlines():
            if line.startswith("# model: "):
                previous, current = line.removeprefix("# model: ").split(" → ")
                changes.append((previous, current))
    return changes


@pytest.mark.anyio
@pytest.mark.parametrize(
    "previous_native", (False, True), ids=("legacy-step", "native-turn")
)
async def test_a_native_inference_names_a_model_change_once_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, previous_native: bool
) -> None:
    if previous_native:
        monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
        first_turns = (code_tool_turn("Record the first input.", "None"), "Remembered.")
    else:
        monkeypatch.delenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", raising=False)
        first_turns = (execute_python_turn("Record the first input.", "return"),)
    turns = (
        *first_turns,
        code_tool_turn("Read the next input after the change.", "None"),
        "The next input is read.",
        code_tool_turn("Continue on the current model.", "None"),
        "The conversation continues.",
    )
    with QueuedInferenceServer(turns) as inference:
        monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
        await write_scripted_models(
            tmp_path,
            inference.port,
            (
                ScriptedModel(),
                ScriptedModel(model_id=_OTHER_MODEL_ID, model_name=_OTHER_MODEL_ID),
            ),
        )
        async with open_lane_host(tmp_path) as host:
            context_id = await personal_context_id(host)
            first_run = await converse(host, context_id, "Remember the first input")
            if previous_native:
                first = await first_step_full_context(host, context_id, first_run)
                assert _model_changes(first) == []
            settings_path = f"/ui-api/v1/contexts/{context_id}/settings"
            current = await host.http.get(settings_path)
            assert current.status_code == 200, current.text
            changed = await host.http.patch(
                settings_path,
                json={
                    "expected_revision": current.json()["revision"],
                    "patch": {"models": {"default_model_id": _OTHER_MODEL_ID}},
                },
                headers=headers("model-change", "model-change"),
            )
            assert changed.status_code == 200, changed.text
        monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
        async with open_lane_host(tmp_path) as restarted:
            changed_run = await converse(restarted, context_id, "Read the second input")
            changed_prompt = await first_step_full_context(
                restarted, context_id, changed_run
            )
            repeated_run = await converse(restarted, context_id, "Read the third input")
            repeated_prompt = await first_step_full_context(
                restarted, context_id, repeated_run
            )
            assert _model_changes(changed_prompt) == [
                (SCRIPTED_MODEL_ID, _OTHER_MODEL_ID)
            ]
            assert _model_changes(repeated_prompt) == []
    assert inference.request_count == len(turns)
    assert inference.exhausted_requests == 0
    first_payload = inference.received_payloads[0]
    changed_payload = inference.received_payloads[len(first_turns)]
    repeated_payload = inference.received_payloads[len(first_turns) + 2]
    assert (
        isinstance(first_payload, dict) and first_payload["model"] == SCRIPTED_MODEL_ID
    )
    assert (
        isinstance(changed_payload, dict)
        and changed_payload["model"] == _OTHER_MODEL_ID
    )
    assert (
        isinstance(repeated_payload, dict)
        and repeated_payload["model"] == _OTHER_MODEL_ID
    )
