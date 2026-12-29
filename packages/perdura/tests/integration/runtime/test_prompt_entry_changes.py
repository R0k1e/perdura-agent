"""Measure the updates a Host sends between publications."""

import json
import re
from itertools import pairwise
from pathlib import Path

import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import (
    converse,
    first_turn_ends,
    permitted_workspace_context,
)
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.lived_instance import PackedInstance
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import allow_instance_leavings
from perdura.abi.execution.workdir import AGENT_INSTRUCTIONS_FILENAME
from perdura.abi.plugin.events import EventSubscriptionOrigin, FileEventSource
from perdura.infra.persistence.context.layout import (
    context_shared_root,
    context_workspace_root,
)
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey

pytestmark = pytest.mark.anyio

_PRIVATE = "Check the original receipt."
_SHARED = "Keep the original invoice."
_REVISED = "Keep the revised invoice."
_FIRST = "Verify the ledger against the book."
_SECOND = "Sort the receipts by date."


def _skill(root: Path, name: str, body: str) -> Path:
    folder = root / name
    folder.mkdir()
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Review {name}.\n---\n\n{body}\n"
    )
    return folder


def _messages(payload: object) -> list[dict]:
    assert isinstance(payload, dict)
    return payload["messages"]


def _prefix(payload: object) -> bytes:
    messages = _messages(payload)
    end = next(i for i, m in enumerate(messages) if "[Input]" in str(m["content"]))
    return b"".join(json.dumps(m, ensure_ascii=False).encode() for m in messages[:end])


def _updates(payload: object) -> list[str]:
    return [
        update
        for message in _messages(payload)
        for update in re.findall(
            r"(?ms)^\[e_\w+ update\]\n(.*?)(?=\n\n\[e_|\Z)", str(message["content"])
        )
    ]


def _added(before: object, after: object) -> str:
    old, new = _updates(before), _updates(after)
    assert new[: len(old)] == old
    return "\n\n".join(new[len(old) :])


async def _workspace(host: LaneHost, root: Path) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Reconcile the accounts.",
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                plugins=[
                    _skill(root, "ledger", _FIRST),
                    _skill(root, "receipts", _SECOND),
                ],
                skill_eager_activation=["ledger"],
                mcp_servers=[],
            ),
        ),
        idempotency_key=IdempotencyKey("review"),
    )
    context = str(created.unwrap().context_id)
    await first_turn_ends(host, context)
    return context


async def _wait_for_instruction_change(
    host: LaneHost, context: str, count: int
) -> None:
    """Let the workspace watch deliver this edit before starting other work."""

    def answered_change(view: ContextView) -> bool:
        watch = next(
            (
                record
                for record in view.subscriptions
                if record.subscription.origin is EventSubscriptionOrigin.RUNTIME
                and isinstance(record.subscription.source, FileEventSource)
                and record.subscription.source.paths == (AGENT_INSTRUCTIONS_FILENAME,)
            ),
            None,
        )
        if watch is None or watch.fire_count != count:
            return False
        firing = view.last_firing(watch.subscription.subscription_id)
        return (
            firing is not None
            and any(
                inference.lifecycle is not None
                for inference in view.inferences_reading(firing)
            )
            and parked(view)
        )

    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=answered_change,
        what=f"the Agent to answer instruction change {count}",
    )


async def test_only_changed_instructions_reach_the_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    async with (
        scripted_inference(
            store,
            monkeypatch,
            (
                "Ready.",
                "Read.",
                code_tool_turn(
                    "Sort.", 'await skill.activate("receipts")', background=True
                ),
                "Sorting.",
                "Sorted.",
                "Read the revision.",
                code_tool_turn(
                    "Finish.", 'await skill.deactivate("receipts")', background=True
                ),
                "Finishing.",
                "Finished.",
                code_tool_turn("Publish.", 'await me.maintain("Update the books")'),
                "Requested.",
                "Published.",
                "Done.",
            ),
        ) as inference,
        open_lane_host(store) as host,
    ):
        context = await _workspace(host, tmp_path)
        private = context_shared_root(store, ContextId(context)) / "AGENTS.md"
        shared = context_workspace_root(store, ContextId(context)) / "AGENTS.md"
        private.write_text(_PRIVATE)
        shared.write_text(_SHARED)
        await _wait_for_instruction_change(host, context, 1)
        start = inference.received_payloads[-1]
        await converse(host, context, "Sort the receipts.")
        await wait_for_context_state(
            host_server_state(host.app),
            context_id=context,
            predicate=lambda view: len(view.code_run_ends) == 1
            and len(view.inferences) >= 4
            and parked(view),
            what="the answer to the background activation",
        )
        activated = inference.received_payloads[-1]
        shared.write_text(_REVISED)
        await _wait_for_instruction_change(host, context, 2)
        revised = inference.received_payloads[-1]
        await converse(host, context, "Finish sorting.")
        await wait_for_context_state(
            host_server_state(host.app),
            context_id=context,
            predicate=lambda view: len(view.code_run_ends) == 2
            and len(view.inferences) >= 7
            and parked(view),
            what="the answer to the background deactivation",
        )
        disabled = inference.received_payloads[-1]
        await converse(host, context, "Publish the changes.")
        await wait_for_context_state(
            host_server_state(host.app),
            context_id=context,
            predicate=lambda view: view.sections.head.published_version > 0,
            what="publication",
        )
        await converse(host, context, "Check the books.")
        published = inference.received_payloads[-1]

    for before, after in pairwise((start, activated, revised, disabled)):
        assert _prefix(after).startswith(_prefix(before))
    added = _added(start, activated)
    edited = _added(activated, revised)
    removed = _added(revised, disabled)
    assert added.count(_SECOND) == 1
    assert "plugin-authoring" not in added + removed
    assert edited.count(_REVISED) == 1
    assert "skill: receipts withdrawn" in removed
    for change in (added, edited, removed):
        assert all(text not in change for text in (_FIRST, _PRIVATE, _SHARED))
    assert _SECOND not in edited + removed
    assert _REVISED not in removed
    assert not _updates(published)
    for text in (_FIRST, _PRIVATE, _REVISED):
        assert _prefix(published).count(text.encode()) == 1
    assert _SECOND.encode() not in _prefix(published)


async def test_the_result_that_activated_a_skill_tells_it_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    async with (
        scripted_inference(
            store,
            monkeypatch,
            (
                "Ready.",
                code_tool_turn("Sort.", 'await skill.activate("receipts")'),
                code_tool_turn(
                    "Locate the instructions.",
                    'print([e["id"] for e in me.context.tail if e["text"].strip().endswith("by date.")])',
                ),
                "Sorted.",
                "Checked.",
            ),
        ) as inference,
        open_lane_host(store) as host,
    ):
        context = await _workspace(host, tmp_path)
        await converse(host, context, "Sort the receipts.")
        await converse(host, context, "Check the order.")
    _, before, result, checked, later = inference.received_payloads
    assert _messages(result)[: len(_messages(before))] == _messages(before)
    assert json.dumps(_messages(result)).count(_SECOND) == 1
    assert _prefix(later).startswith(_prefix(before))
    assert _messages(checked)[: len(_messages(result))] == _messages(result)
    assert json.dumps(_messages(checked)).count(_SECOND) == 1
    (entry,) = re.findall(r"\be_\w+", str(_messages(checked)[-1]["content"]))
    assert entry.encode() in _prefix(later)
    assert _prefix(later).count(_SECOND.encode()) == 1
    assert _added(before, later).count(_SECOND) == 1


async def test_only_changed_capabilities_and_grants_reach_the_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with (
        scripted_inference(
            tmp_path,
            monkeypatch,
            ("Ready.", "Enabled.", "Disabled.", "Granted.", "Revoked."),
        ) as inference,
        open_lane_host(tmp_path) as host,
    ):
        context = await permitted_workspace_context(host)
        path = f"/ui-api/v1/contexts/{context}/plugins"
        catalog = (await host.http.get("/ui-api/v1/plugins/catalog")).json()
        package = next(
            item for item in catalog["packages"] if item["name"] == "tool-shell"
        )
        unchanged = ("network", "localhost:41001")
        await allow_instance_leavings(host.http, (unchanged,), idempotency_key="base")
        for index, decision in enumerate(("disable", "bind", "disable")):
            listed = (await host.http.get(path)).json()
            changed = await host.http.patch(
                f"{path}/tool-shell/binding",
                json={
                    "expected_revision": listed["revision"],
                    "decision": decision,
                    **(
                        {"version": package["latest_version"]}
                        if decision == "bind"
                        else {}
                    ),
                },
                headers=headers(f"shell-{index}", f"shell-{index}"),
            )
            assert changed.status_code == 200, changed.text
            await converse(host, context, f"Check the tools {index}.")
        given = ("network", "localhost:41002")
        for index, entries in enumerate(((unchanged, given), (unchanged,))):
            await allow_instance_leavings(
                host.http, entries, idempotency_key=f"allow-{index}"
            )
            await converse(host, context, f"Check the permissions {index}.")

    requests = inference.received_payloads
    for before, after in pairwise(requests):
        assert _prefix(after).startswith(_prefix(before))
    enabled, disabled, granted, revoked = (_added(a, b) for a, b in pairwise(requests))
    assert "shell" in enabled and "shell" in disabled
    assert "shell withdrawn" in disabled
    assert "agents.create" not in enabled + disabled
    assert "plugin-authoring" not in enabled + disabled
    for change in (enabled, disabled):
        assert all(entry.startswith("[Capabilities]") for entry in change.split("\n\n"))
    assert given[1] in granted and given[1] in revoked
    assert f"{given[1]} withdrawn" in revoked
    assert unchanged[1] not in granted + revoked


async def test_an_upgraded_context_compares_files_by_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packed = PackedInstance("released_granted_work_1", tmp_path, monkeypatch)
    context = ContextId(packed.ids["reviewer_id"])
    async with (
        scripted_inference(
            packed.root, monkeypatch, ("Read.", "Revised.")
        ) as inference,
        packed.opened() as host,
    ):
        private = context_shared_root(packed.root, context) / "AGENTS.md"
        shared = context_workspace_root(packed.root, context) / "AGENTS.md"
        private.write_text(_PRIVATE)
        shared.write_text(_SHARED)
        await converse(host, str(context), "Read the files.")
        first = inference.received_payloads[-1]
        shared.write_text(_REVISED)
        await converse(host, str(context), "Read the revision.")
        second = inference.received_payloads[-1]
    assert _prefix(second).startswith(_prefix(first))
    change = _added(first, second)
    assert _REVISED in change and _PRIVATE not in change
