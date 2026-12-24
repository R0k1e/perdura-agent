"""A memory write that did not happen says so and names a way that works."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import converse, permitted_workspace_context
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.memory")]


async def test_the_file_that_a_failed_write_names_is_found_as_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    responses = (
        execute_python_turn(
            "Save under a name that is refused.",
            'await wiki.write("index.md", "Zebras are fed hay at dawn.")',
        ),
        execute_python_turn(
            "Write the document as a file.",
            'store = me.workspace / "memory"\n'
            "store.mkdir(exist_ok=True)\n"
            '(store / "zebra-feeding.md").write_text(\n'
            '    "---\\ntype: insight\\ntitle: Zebra feeding\\n"\n'
            '    "description: Use when feeding the zebras\\n---\\n\\n"\n'
            '    "Zebras are fed hay at dawn.\\n",\n'
            '    encoding="utf-8",\n'
            ")\nNone",
        ),
        execute_python_turn(
            "Search for it.",
            '[hit["path"] for hit in await wiki.search("zebras hay", limit=5)]',
        ),
        "Saved.",
    )
    async with scripted_inference(store_root, monkeypatch, ()) as inference:
        async with open_lane_host(store_root) as host:
            context_id = await permitted_workspace_context(host)
            for response in responses:
                inference.enqueue_response(response)
            await converse(host, context_id, "Remember when the zebras are fed.")
            state = host_server_state(host.app).services.runtime.resident_state(
                ContextId(context_id)
            )
            result = inference.received_payloads[1]["messages"][-1]["content"]

    failed, written, found = state.code_runs.settled
    assert failed.outcome is CodeRunOutcome.FAILED
    told = json.loads(result)["traceback"].splitlines()[-1]
    assert "not saved" in told
    assert "me.workspace/memory" in told
    assert written.outcome is CodeRunOutcome.SUCCEEDED, written.traceback
    assert found.value_excerpt == "['zebra-feeding.md']", found.traceback
