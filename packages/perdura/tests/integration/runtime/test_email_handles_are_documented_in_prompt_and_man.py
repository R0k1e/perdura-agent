"""Awaitable Handles that yield another Handle keep their downstream Handles in [Capabilities] and man()."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import converse, permitted_workspace_context
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.kernel.context.code_run_state import CodeRunOutcome

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.plugins")]


def _system_text(payload: object) -> str:
    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    return "\n".join(
        message["content"]
        for message in messages
        if message.get("role") == "system" and isinstance(message.get("content"), str)
    )


async def test_email_handle_and_email_message_handle_reach_capabilities_and_man(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inspect_code = (
        "email_doc = await man('EmailHandle')\n"
        "msg_doc = await man('EmailMessageHandle')\n"
        "mod_doc = await man('comms.email')\n"
        "('list_folders' in email_doc, 'download_attachment' in msg_doc, 'EmailHandle' in mod_doc, 'EmailMessageHandle' in mod_doc)\n"
    )
    responses = (
        code_tool_turn("Read email handle documentation.", inspect_code),
        "Done.",
    )
    store_root = tmp_path / "instance"
    async with (
        scripted_inference(store_root, monkeypatch, responses) as inference,
        open_lane_host(store_root) as host,
    ):
        context_id = await permitted_workspace_context(host)
        await converse(host, context_id, "Check email tools.")
        state = await view_context(
            host_server_state(host.app).services.runtime, context_id
        )
        first_payload = inference.received_payloads[0]

    system = _system_text(first_payload)
    assert "EmailConnectHandle" in system
    assert "EmailHandle" in system
    assert "EmailMessageHandle" in system
    assert "list_folders" in system
    assert "download_attachment" in system

    (run_end,) = state.code_run_ends
    assert run_end.outcome is CodeRunOutcome.SUCCEEDED, run_end.traceback
    assert run_end.value_excerpt == "(True, True, True, True)"
