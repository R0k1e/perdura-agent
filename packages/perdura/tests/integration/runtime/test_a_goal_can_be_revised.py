"""The operator revises a Context goal; history keeps every version."""

import ast
from pathlib import Path

import pytest
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    post_directed_message,
)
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
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_ORIGINAL_GOAL = "Return two paths."
_REVISED_GOAL = "Return two revised paths."
_REOPENED_GOAL = "Return two paths after the revision."
_ARGS = {"source": "public"}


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
        '"args": me.context.args, '
        '"goal": me.goal, '
        '"current_ids": [item.meta["message_id"] for item in me.mailbox[me.step]]'
        "}\n"
        f'(Path(me.agentdir) / f"{STEP_REPORT_FILE_PREFIX}{{me.step}}.json")'
        f'.write_text(json.dumps({name}), encoding="utf-8")\n'
        f"{then}\n"
    )


def _goal_lines(payload: object) -> list[str]:
    """Every goal binding in one provider request's data plane."""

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
        if line.startswith("me.goal = ")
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


async def _patch_goal(
    host: LaneHost, context_id: str, goal: str, key: str
) -> JsonObject:
    current = await host.http.get(f"/ui-api/v1/contexts/{context_id}")
    assert current.status_code == 200, current.text
    changed = await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}",
        json={"expected_revision": current.json()["revision"], "goal": goal},
        headers=headers(key, key),
    )
    assert changed.status_code == 200, changed.text
    return changed.json()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The ending parameter selects fixed valueless or valued return statements in this goal-revision scenario.",
)
@pytest.mark.anyio
@pytest.mark.parametrize(
    ("ending", "status"),
    (
        ("return", "returned"),
        ("return None", "returned"),
        ('raise RunFailed("data unavailable")', "failed"),
    ),
)
async def test_an_untyped_settled_goal_reopens_and_completes_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str, status: str
) -> None:
    store_root = tmp_path / "reopen-untyped-goal"
    revised_goal = "Complete the revised report."
    turns = (
        execute_python_turn("Settling the original goal.", ending),
        execute_python_turn(
            "Reading the revision of the settled goal.",
            _revision_items_code("revision", then="await suspend()"),
        ),
        execute_python_turn(
            "Completing the revised goal after observing its notice.",
            _revision_items_code("later_mailbox", then="return"),
        ),
    )
    async with scripted_inference(store_root, monkeypatch, turns) as inference:
        async with open_lane_host(store_root) as host:
            await permitted_personal_context(host)
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"name": "Untyped work", "goal": "Complete the report."},
                headers=headers("create-untyped", "create-untyped"),
            )
            assert created.status_code == 200, created.text
            context_id = created.json()["context_id"]
            owner = ContextId(context_id)
            state = host_server_state(host.app)
            await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda snapshot: snapshot.record.goal_outcome is not None,
                what="the opening run to settle the original untyped goal",
            )
            original = await host.http.get(f"/api/v1/contexts/{context_id}/result")
            assert original.status_code == 200, original.text
            assert original.json()["status"] == status
            signature = state.services.runtime.resident_state(
                owner
            ).record.goal_signature
            assert signature.return_contract is None

            await _patch_goal(host, context_id, revised_goal, "reopen-untyped")
            reopened = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda snapshot: len(snapshot.steps) >= 2
                and snapshot.steps[1].terminal is not None,
                what="the Agent to read the untyped goal revision and suspend",
            )
            assert reopened.record.goal_outcome is None
            assert reopened.record.goal_signature == signature
            pending = await host.http.get(f"/api/v1/contexts/{context_id}/result")
            assert pending.status_code == 200, pending.text
            assert pending.json()["status"] == "pending"
            assert pending.json()["output"] is None
            assert pending.json()["error"] is None
            report = await read_written_json_object(
                store_root, owner, context="untyped revision notice", step_index=1
            )
            revisions = report["revisions"]
            assert isinstance(revisions, list)
            assert len(revisions) == 1
            assert revisions[0]["gist"] == {
                "previous_goal": "Complete the report.",
                "goal": revised_goal,
            }
            assert report["goal"] == revised_goal
            # [Me] carries the current goal as a Python binding.
            opening, revision_step = inference.received_payloads[:2]
            assert _goal_lines(opening)[-1] == "Complete the report."
            assert _goal_lines(revision_step)[-1] == revised_goal

            await converse(host, context_id, "Complete the revised goal")
            completed = await host.http.get(f"/api/v1/contexts/{context_id}/result")
            assert completed.status_code == 200, completed.text
            assert completed.json()["status"] == "returned"
            assert completed.json()["output"] is None
            assert completed.json()["error"] is None
            later = await read_written_json_object(
                store_root,
                owner,
                context="mailbox after untyped revision",
                step_index=2,
            )
            assert later["revisions"] == []
            assert revisions[0]["message_id"] not in later["current_ids"]


@pytest.mark.anyio
async def test_a_goal_is_revised_before_and_after_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "revise-goal"
    turns = (
        execute_python_turn(
            "Observing the Context arguments.",
            'assert me.context.args == {"source": "public"}\nawait suspend()',
        ),
        execute_python_turn(
            "Reading the goal revision.",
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
            "Reading the revision after settlement.",
            _revision_items_code(
                "reopened_revision",
                then='return {"paths": ["c.md", "d.md"]}',
            ),
        ),
    )
    async with scripted_inference(store_root, monkeypatch, turns):
        async with open_lane_host(store_root) as host:
            created = await host.http.post(
                "/api/v1/contexts",
                json={
                    "goal": _ORIGINAL_GOAL,
                    "args": _ARGS,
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
            signature = first.record.goal_signature
            first_patch = await _patch_goal(
                host, context_id, _REVISED_GOAL, "revise-before-settlement"
            )
            assert first_patch["goal"] == _REVISED_GOAL
            observed = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda snapshot: len(snapshot.steps) >= 2
                and snapshot.steps[1].terminal is not None,
                what="the Agent to see the first goal revision",
            )
            assert observed.record.goal == _REVISED_GOAL
            assert observed.record.goal_outcome is None
            assert observed.record.goal_signature == signature
            first_report = await read_written_json_object(
                store_root,
                owner,
                context="first goal revision mailbox",
                step_index=int(observed.steps[1].seq),
            )
            await post_directed_message(host, context_id, "Continue after the revision")
            settled = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda snapshot: len(snapshot.steps) >= 3
                and snapshot.steps[2].terminal is not None
                and snapshot.record.goal_outcome is not None,
                what="the Context to return after the later Step",
            )
            later_report = await read_written_json_object(
                store_root,
                owner,
                context="later Step mailbox after the first revision",
                step_index=int(settled.steps[2].seq),
            )
            returned = await host.http.get(f"/api/v1/contexts/{context_id}/result")
            assert returned.status_code == 200, returned.text
            assert returned.json()["status"] == "returned"
            assert returned.json()["output"] == {"paths": ["a.md", "b.md"]}
            second_patch = await _patch_goal(
                host, context_id, _REOPENED_GOAL, "revise-after-settlement"
            )
            assert second_patch["goal"] == _REOPENED_GOAL
            pending = await host.http.get(f"/api/v1/contexts/{context_id}/result")
            assert pending.status_code == 200, pending.text
            assert pending.json()["status"] == "pending"
            assert pending.json()["output"] is None
            reopened = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda snapshot: len(snapshot.steps) >= 4
                and snapshot.steps[3].terminal is not None
                and snapshot.record.goal_outcome is not None,
                what="the Agent to return after the reopened goal",
            )
            settled_again = await host.http.get(f"/api/v1/contexts/{context_id}/result")
            assert settled_again.status_code == 200, settled_again.text
            assert settled_again.json()["status"] == "returned"
            assert settled_again.json()["output"] == {"paths": ["c.md", "d.md"]}
            detail = await host.http.get(f"/ui-api/v1/contexts/{context_id}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["goal"] == _REOPENED_GOAL
            assert reopened.record.goal_signature == signature
            after_report = await read_written_json_object(
                store_root,
                owner,
                context="goal revision after settlement",
                step_index=int(reopened.steps[3].seq),
            )
            context_history = await _history(
                host, f"/ui-api/v1/contexts/{context_id}/history/messages"
            )
            instance_history = await _history(
                host, "/ui-api/v1/instance/history/messages"
            )

    first_revisions = first_report["revisions"]
    assert isinstance(first_revisions, list)
    assert len(first_revisions) == 1
    first_item = first_revisions[0]
    assert first_item["name"] == "context.metadata_changed"
    assert first_item["gist"] == {
        "previous_goal": _ORIGINAL_GOAL,
        "goal": _REVISED_GOAL,
    }
    first_id = first_item["message_id"]
    assert first_report["args"] == _ARGS
    later_ids = later_report["current_ids"]
    assert isinstance(later_ids, list)
    assert first_id not in later_ids
    assert later_report["revisions"] == []
    after_revisions = after_report["revisions"]
    assert isinstance(after_revisions, list)
    assert len(after_revisions) == 1
    assert after_revisions[0]["name"] == "context.metadata_changed"
    assert after_revisions[0]["gist"] == {
        "previous_goal": _REVISED_GOAL,
        "goal": _REOPENED_GOAL,
    }
    assert after_revisions[0]["message_id"] != first_id
    metadata = [
        row["data"]
        for row in context_history
        if row["message_name"] == "context.metadata_changed"
    ]
    assert [
        (row.get("previous_goal"), row.get("goal"))
        for row in metadata
        if row.get("previous_goal") is not None
    ] == [
        (_ORIGINAL_GOAL, _REVISED_GOAL),
        (_REVISED_GOAL, _REOPENED_GOAL),
    ]
    originals = [
        row["data"]["goal"]
        for row in instance_history
        if row["message_name"] == "instance.context_provisioning"
        and row["data"].get("context_id") == context_id
    ]
    assert originals == [_ORIGINAL_GOAL]
