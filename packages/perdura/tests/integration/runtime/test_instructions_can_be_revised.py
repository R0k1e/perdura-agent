"""The operator revises a Context's instructions; history keeps every version."""

import ast
from pathlib import Path

import pytest
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.native_inference_inputs import native_current_inputs
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.json import JsonObject
from perdura.kernel.context.code_run_state import CodeRunOutcome

pytestmark = pytest.mark.contract_family("runtime.context")

_ORIGINAL = "Return two paths."
_REVISED = "Return two revised paths."
_LATER = "Return two paths after the revision."


def _standing_instructions(payload: object) -> list[str]:
    """What the native model actually reads as its standing instructions."""

    assert isinstance(payload, dict)
    texts: list[str] = []
    for message in payload["messages"]:
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts.extend(
                part["text"]
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
    instructions: list[str] = []
    for text in texts:
        lines = text.splitlines()
        instructions.extend(
            lines[index + 1]
            for index, line in enumerate(lines[:-1])
            if line.startswith("[") and line.endswith(" instructions]")
        )
    return instructions


async def _history(host: LaneHost, path: str) -> list[JsonObject]:
    records: list[JsonObject] = []
    after = 0
    while True:
        page = await host.http.get(path, params={"after_position": after, "limit": 200})
        assert page.status_code == 200, page.text
        body = page.json()
        batch = body["records"]
        assert isinstance(batch, list)
        records.extend(item for item in batch if isinstance(item, dict))
        cursor = body["next_after_position"]
        if cursor is None:
            return records
        assert isinstance(cursor, int)
        after = cursor


async def _patch_instructions(
    host: LaneHost, context_id: str, instructions: str, key: str
) -> JsonObject:
    current = await host.http.get(f"/ui-api/v1/contexts/{context_id}")
    assert current.status_code == 200, current.text
    changed = await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}",
        json={
            "expected_revision": current.json()["revision"],
            "instructions": instructions,
        },
        headers=headers(key, key),
    )
    assert changed.status_code == 200, changed.text
    return changed.json()


@pytest.mark.anyio
async def test_instructions_are_revised_between_inferences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "revise-instructions"
    turns = (
        code_tool_turn("Read my initial instructions.", "me.instructions"),
        "The initial instructions are read.",
        code_tool_turn("Read my revised instructions.", "me.instructions"),
        "The revision is read.",
        code_tool_turn("Read my current instructions again.", "me.instructions"),
        "The revision remains current.",
        code_tool_turn("Read my later instructions.", "me.instructions"),
        "The later revision is read.",
    )

    async with scripted_inference(store_root, monkeypatch, turns) as inference:
        async with open_lane_host(store_root) as host:
            created = await host.http.post(
                "/api/v1/contexts",
                json={
                    "instructions": _ORIGINAL,
                    "spec": {"model_id": "fake-model", "mcp_servers": []},
                },
                headers=headers("public-create", "public-create"),
            )
            assert created.status_code == 200, created.text
            context_id = created.json()["context_id"]
            state = host_server_state(host.app)

            async def ended(text: str):
                return await wait_for_context_state(
                    state,
                    context_id=context_id,
                    predicate=lambda snapshot: any(
                        note.text == text for note in snapshot.code_runs.notes
                    ),
                    what=f"the inference to end with {text!r}",
                )

            first = await ended("The initial instructions are read.")
            assert first.record.instructions == _ORIGINAL
            first_patch = await _patch_instructions(
                host, context_id, _REVISED, "revise-while-idle"
            )
            assert first_patch["instructions"] == _REVISED
            observed = await ended("The revision is read.")
            assert observed.record.instructions == _REVISED
            continued = await post_directed_message(
                host, context_id, "Continue after the revision"
            )
            await ended("The revision remains current.")
            second_patch = await _patch_instructions(
                host, context_id, _LATER, "revise-after-inference"
            )
            assert second_patch["instructions"] == _LATER
            woken = await ended("The later revision is read.")
            detail = await host.http.get(f"/ui-api/v1/contexts/{context_id}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["instructions"] == _LATER
            assert all(
                settled.outcome is CodeRunOutcome.SUCCEEDED
                for settled in woken.code_runs.settled
            )
            assert [
                ast.literal_eval(settled.value_excerpt)
                for settled in woken.code_runs.settled
            ] == [_ORIGINAL, _REVISED, _REVISED, _LATER]
            notes = woken.code_runs.notes
            assert (
                len(notes) == 4 and len({note.input_message_id for note in notes}) == 4
            )
            assert str(notes[2].input_message_id) == continued
            context_history = await _history(
                host, f"/ui-api/v1/contexts/{context_id}/history/messages"
            )
            instance_history = await _history(
                host, "/ui-api/v1/instance/history/messages"
            )
            payloads = list(inference.received_payloads)
            inputs = native_current_inputs(inference)

    assert inference.request_count == 8
    assert [_standing_instructions(payload) for payload in payloads[::2]] == [
        [_ORIGINAL],
        [_REVISED],
        [_REVISED],
        [_LATER],
    ]
    assert inputs[2]["instructions_revision"] == {
        "previous_instructions": _ORIGINAL,
        "instructions": _REVISED,
    }
    assert "instructions_revision" not in inputs[4]
    assert inputs[6]["instructions_revision"] == {
        "previous_instructions": _REVISED,
        "instructions": _LATER,
    }
    metadata = [
        row["data"]
        for row in context_history
        if row["message_name"] == "context.metadata_changed"
    ]
    assert [
        (row.get("previous_instructions"), row.get("instructions"))
        for row in metadata
        if row.get("previous_instructions") is not None
    ] == [
        (_ORIGINAL, _REVISED),
        (_REVISED, _LATER),
    ]
    originals = [
        row["data"]["instructions"]
        for row in instance_history
        if row["message_name"] == "instance.context_provisioning"
        and row["data"].get("context_id") == context_id
    ]
    assert originals == [_ORIGINAL]
