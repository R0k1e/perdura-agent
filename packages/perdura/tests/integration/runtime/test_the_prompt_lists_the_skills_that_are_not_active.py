"""Every inference is told which installed Skills it has not activated."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import converse, first_turn_ends
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = pytest.mark.anyio

_INSTALLED = tuple(f"vendor-{index:02}" for index in range(30))


def _package(root: Path) -> Path:
    marker = root / ".claude-plugin"
    marker.mkdir(parents=True)
    (marker / "plugin.json").write_text(
        json.dumps(
            {"name": "vendors", "version": "1.0.0", "description": "Vendor work."}
        ),
        encoding="utf-8",
    )
    for name in _INSTALLED:
        skill = root / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {f'Work with {name}. ' * 40}\n---\n\n"
            f"# {name}\n",
            encoding="utf-8",
        )
    return root


def _text(payload: object) -> str:
    assert isinstance(payload, dict)
    return "\n".join(
        message["content"]
        for message in payload["messages"]
        if isinstance(message["content"], str)
    )


def _listed(payload: object) -> tuple[dict[str, str], int]:
    """The Skills one request lists with their text, and how many it leaves out."""

    lines: dict[str, str] = {}
    left_out = 0
    for section in _text(payload).split("[Skills not active]")[1:]:
        body = section.split("\n\n", 1)[0]
        if body.startswith(" "):
            removed = body.split()[0]
            if removed == "more":
                left_out = 0
            else:
                lines.pop(removed)
            continue
        lines.update(re.findall(r"^([a-z0-9-]+): (.+)$", body, re.MULTILINE))
        if more := re.search(r"^(\d+) more: ", body, re.MULTILINE):
            left_out = int(more[1])
    return lines, left_out


async def test_a_skill_is_listed_in_each_prompt_until_it_is_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    responses = (
        execute_python_turn("Activate one Skill.", 'await skill.activate("vendor-00")'),
        "Activated.",
        "Nothing changed.",
        "Nothing changed again.",
    )
    store_root = tmp_path / "instance"
    async with (
        scripted_inference(store_root, monkeypatch, responses) as inference,
        open_lane_host(store_root) as host,
    ):
        created = await host.sdk.contexts.create(
            ContextCreateRequest(
                instructions="Work with the vendors.",
                spec=ContextCreateSpec(
                    model_id=SCRIPTED_MODEL_ID,
                    mcp_servers=[],
                    sandbox=SandboxMode.FULL_ACCESS,
                    plugins=[_package(tmp_path / "vendors")],
                ),
            ),
            idempotency_key=IdempotencyKey("list-the-skills"),
        )
        assert isinstance(created, Success), created
        context_id = str(created.unwrap().context_id)
        await first_turn_ends(host, context_id)
        await converse(host, context_id, "Go on.")
        await converse(host, context_id, "And now?")
        state = await view_context(
            host_server_state(host.app).services.runtime, context_id
        )
        payloads = list(inference.received_payloads)

    (activation,) = state.code_run_ends
    assert activation.outcome is CodeRunOutcome.SUCCEEDED, activation.traceback
    before, left_out = _listed(payloads[0])
    # Both the package's Skills and the one this Host ships are named before
    # the Agent has called anything, and the rest is counted.
    assert {"vendor-00", "plugin-authoring"} <= before.keys()
    assert left_out == len(_INSTALLED) + 1 - len(before)
    # The Skill for an app is found by the words a person uses for one.
    assert "Build an app" in before["plugin-authoring"]
    # A Workspace can make helpers, and its own part of the prompt says so.
    own_part = _text(payloads[0]).split("[Agent]\nContext", 1)[1].split("\n\n", 1)[0]
    assert "agents.create(" in own_part
    # Every description is longer than its line.
    assert all(text.endswith("…") for text in before.values())

    assert payloads[0]["messages"][:2] == payloads[2]["messages"][:2]
    after, left_out_after = _listed(payloads[2])
    assert "vendor-00" not in after
    assert before.keys() - after.keys() == {"vendor-00"}
    assert len(after) == len(before)
    for name in before.keys() & after.keys():
        assert _text(payloads[2]).count(before[name]) == 1
    assert left_out_after == left_out - 1
    assert _listed(payloads[3]) == (after, left_out_after)


async def test_a_skill_displaced_from_the_list_is_still_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    responses = (
        execute_python_turn("Put it back.", 'await skill.deactivate("vendor-00")'),
        "Deactivated.",
        "Read the list.",
        execute_python_turn("Use it.", 'await skill.activate("vendor-00")'),
        "Activated.",
        "Read the list again.",
        "The package is gone.",
    )
    store = tmp_path / "instance"
    async with (
        scripted_inference(store, monkeypatch, responses) as inference,
        open_lane_host(store) as host,
    ):
        created = await host.sdk.contexts.create(
            ContextCreateRequest(
                instructions="Work with the vendors.",
                spec=ContextCreateSpec(
                    model_id=SCRIPTED_MODEL_ID,
                    plugins=[_package(tmp_path / "vendors")],
                    skill_eager_activation=["vendor-00"],
                    mcp_servers=[],
                ),
            ),
            idempotency_key=IdempotencyKey("displaced-skill"),
        )
        assert isinstance(created, Success), created
        context = str(created.unwrap().context_id)
        await first_turn_ends(host, context)
        opening = inference.received_payloads[0]
        await converse(host, context, "What is available now?")
        displaced = inference.received_payloads[-1]
        await converse(host, context, "Use the first Skill again.")
        await converse(host, context, "Which Skills are left?")
        restored = inference.received_payloads[-1]
        path = f"/ui-api/v1/contexts/{context}/plugins"
        current = await host.http.get(path)
        assert current.status_code == 200, current.text
        removed = await host.http.patch(
            f"{path}/vendors/binding",
            json={
                "expected_revision": current.json()["revision"],
                "decision": "disable",
            },
            headers=headers("disable-vendors", "disable-vendors"),
        )
        assert removed.status_code == 200, removed.text
        await converse(host, context, "Which Skills remain after removal?")
        withdrawn = inference.received_payloads[-1]

    before, count = _listed(opening)
    after, remaining = _listed(displaced)
    assert len(before) == len(after) == 24
    assert remaining == count + 1
    (last,) = before.keys() - after.keys()
    assert last in _INSTALLED
    assert after.keys() - before.keys() == {"vendor-00"}
    assert _listed(restored) == (before, count)
    assert last not in _listed(withdrawn)[0]
    for payload in (displaced, restored, withdrawn):
        assert payload["messages"][:2] == opening["messages"][:2]
    statuses = re.findall(rf"\[Skills not active\] {last} (\w+)", _text(withdrawn))
    assert statuses == ["unlisted", "withdrawn"]
