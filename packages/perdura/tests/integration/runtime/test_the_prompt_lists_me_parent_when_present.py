"""[Me] names me.parent in one line when the Context has a parent, and omits it for Personal."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import (
    converse,
    first_turn_ends,
    permitted_workspace_context,
    personal_context_id,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]


def _me_section(payload: object) -> str:
    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    text = "\n".join(
        message["content"]
        for message in messages
        if message.get("role") == "user" and isinstance(message.get("content"), str)
    )
    return text.split("[Me]\n", 1)[1].split("\n\n[", 1)[0]


def _agent_header(payload: object) -> str:
    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    text = "\n".join(
        message["content"]
        for message in messages
        if message.get("role") == "user" and isinstance(message.get("content"), str)
    )
    return text.split("[Agent]\n", 1)[1].splitlines()[0]


async def test_me_section_names_me_parent_for_workspace_and_child_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spawn_child = (
        "child = await agents.create('Check parent link.')\nstr(child.context_id)\n"
    )
    responses = (
        "Personal reply.",
        code_tool_turn("Create a child agent.", spawn_child),
        "Done.",
        "Ready.",
    )
    store_root = tmp_path / "instance"
    async with (
        scripted_inference(store_root, monkeypatch, responses) as inference,
        open_lane_host(store_root) as host,
    ):
        personal_id = await personal_context_id(host)
        await converse(host, personal_id, "Hi personal.")
        workspace_id = await permitted_workspace_context(host)
        await converse(host, workspace_id, "Spawn a child.")
        runtime = host_server_state(host.app).services.runtime
        (child_ctx,) = runtime.state.contexts.descendant_context_ids(
            ContextId(workspace_id)
        )
        child_id = str(child_ctx)
        await first_turn_ends(host, child_id)
        payloads = list(inference.received_payloads)

    by_context: dict[str, str] = {}
    for payload in payloads:
        header = _agent_header(payload)
        for role_id in (personal_id, workspace_id, child_id):
            if f"Context {role_id}," in header:
                by_context.setdefault(role_id, _me_section(payload))

    assert personal_id in by_context
    assert workspace_id in by_context
    assert child_id in by_context

    # Personal has no parent.
    assert "me.parent" not in by_context[personal_id]

    # Workspace's parent is Personal: one line in [Me].
    ws_parent_lines = [
        line for line in by_context[workspace_id].splitlines() if "me.parent" in line
    ]
    assert len(ws_parent_lines) == 1
    assert personal_id in ws_parent_lines[0]

    # Child's parent is Workspace: one line in [Me].
    child_parent_lines = [
        line for line in by_context[child_id].splitlines() if "me.parent" in line
    ]
    assert len(child_parent_lines) == 1
    assert workspace_id in child_parent_lines[0]
