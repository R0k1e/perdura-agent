"""The operator revises a Context's instructions; history keeps every version."""

import ast
from pathlib import Path

import pytest
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    STEP_REPORT_FILE_PREFIX,
    execute_python_turn,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.json import JsonObject
from perdura.kernel.execution.models import StepTerminalKind
from perdura.kernel.run.models import RunPhase
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.contract_family("runtime.context")

_ORIGINAL = "Return two paths."
_REVISED = "Return two revised paths."
_LATER = "Return two paths after the revision."


def _revision_items_code(name: str, *, then: str) -> str:
    return (
        "import json\n"
        "from pathlib import Path\n"
        "revisions = [\n"
        "    {\n"
        '        "message_id": item.meta["message_id"],\n'
        '        "name": item.meta["name"],\n'
        '        "gist": item.gist,\n'
        "    }\n"
        "    for item in me.mailbox[me.step]\n"
        '    if item.meta["name"] == "context.metadata_changed"\n'
        "]\n"
        f"{name} = {{"
        '"revisions": revisions, '
        '"instructions": me.instructions, '
        '"current_ids": [item.meta["message_id"] for item in me.mailbox[me.step]]'
        "}\n"
        f'(Path(me.agentdir) / f"{STEP_REPORT_FILE_PREFIX}{{me.step}}.json")'
        f'.write_text(json.dumps({name}), encoding="utf-8")\n'
        f"{then}\n"
    )


def _instructions_lines(payload: object) -> list[str]:
    """Every instructions binding in one provider request's data plane."""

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
    return [
        ast.literal_eval(line.split(" = ", 1)[1].split("  # ", 1)[0])
        for text in texts
        for line in text.splitlines()
        if line.startswith("me.instructions = ")
    ]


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
async def test_instructions_are_revised_while_parked_and_after_a_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "revise-instructions"
    turns = (
        execute_python_turn("Waiting for more.", "await suspend()"),
        execute_python_turn(
            "Reading the revision.",
            _revision_items_code("first_revision", then="await suspend()"),
        ),
        execute_python_turn(
            "Confirming the revision is gone, then returning.",
            _revision_items_code(
                "later_mailbox",
                then='return {"paths": ["a.md", "b.md"]}',
            ),
        ),
        execute_python_turn(
            "Reading the revision after the return.",
            _revision_items_code(
                "after_return",
                then='return {"paths": ["c.md", "d.md"]}',
            ),
        ),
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
            owner = ContextId(context_id)
            state = host_server_state(host.app)
            first = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda snapshot: bool(snapshot.steps)
                and snapshot.steps[0].terminal is not None,
                what="the first Step to suspend before the revision",
            )
            assert first.steps[0].terminal is not None
            assert first.steps[0].terminal.kind is StepTerminalKind.COMPLETED
            first_patch = await _patch_instructions(
                host, context_id, _REVISED, "revise-while-parked"
            )
            assert first_patch["instructions"] == _REVISED
            observed = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda snapshot: len(snapshot.steps) >= 2
                and snapshot.steps[1].terminal is not None,
                what="the Agent to see the first revision",
            )
            assert observed.record.instructions == _REVISED
            first_report = await read_written_json_object(
                store_root,
                owner,
                context="first instructions revision mailbox",
                step_index=int(observed.steps[1].seq),
            )
            await post_directed_message(host, context_id, "Continue after the revision")
            returned = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda snapshot: len(snapshot.steps) >= 3
                and snapshot.steps[2].terminal is not None
                and snapshot.runs[-1].phase is RunPhase.SUCCEEDED,
                what="the Run to return after the later Step",
            )
            later_report = await read_written_json_object(
                store_root,
                owner,
                context="later Step mailbox after the first revision",
                step_index=int(returned.steps[2].seq),
            )
            second_patch = await _patch_instructions(
                host, context_id, _LATER, "revise-after-return"
            )
            assert second_patch["instructions"] == _LATER
            woken = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda snapshot: len(snapshot.steps) >= 4
                and snapshot.steps[3].terminal is not None
                and snapshot.runs[-1].phase is RunPhase.SUCCEEDED,
                what="the Agent to return after the later revision",
            )
            detail = await host.http.get(f"/ui-api/v1/contexts/{context_id}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["instructions"] == _LATER
            after_report = await read_written_json_object(
                store_root,
                owner,
                context="instructions revision after the return",
                step_index=int(woken.steps[3].seq),
            )
            context_history = await _history(
                host, f"/ui-api/v1/contexts/{context_id}/history/messages"
            )
            instance_history = await _history(
                host, "/ui-api/v1/instance/history/messages"
            )
            payloads = list(inference.received_payloads)

    # [Me] carries the current instructions as a Python binding.
    assert _instructions_lines(payloads[0])[-1] == _ORIGINAL
    assert _instructions_lines(payloads[1])[-1] == _REVISED
    first_revisions = first_report["revisions"]
    assert isinstance(first_revisions, list)
    assert len(first_revisions) == 1
    first_item = first_revisions[0]
    assert first_item["name"] == "context.metadata_changed"
    assert first_item["gist"] == {
        "previous_instructions": _ORIGINAL,
        "instructions": _REVISED,
    }
    assert first_report["instructions"] == _REVISED
    first_id = first_item["message_id"]
    later_ids = later_report["current_ids"]
    assert isinstance(later_ids, list)
    assert first_id not in later_ids
    assert later_report["revisions"] == []
    after_revisions = after_report["revisions"]
    assert isinstance(after_revisions, list)
    assert len(after_revisions) == 1
    assert after_revisions[0]["name"] == "context.metadata_changed"
    assert after_revisions[0]["gist"] == {
        "previous_instructions": _REVISED,
        "instructions": _LATER,
    }
    assert after_revisions[0]["message_id"] != first_id
    assert after_report["instructions"] == _LATER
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
