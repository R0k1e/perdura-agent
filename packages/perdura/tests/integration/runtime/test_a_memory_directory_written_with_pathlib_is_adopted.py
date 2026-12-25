"""A memory store an Agent creates with ordinary file writes is adopted.

In the Personal Context, one scripted CodeRun creates the memory directory and
a document with pathlib instead of `wiki.write`; the next CodeRun searches the
store and records what it found. The inference succeeds rather than failing as
an infrastructure error.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import converse, permitted_personal_context
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.contract_family("runtime.memory")

_WRITE_WITH_PATHLIB = execute_python_turn(
    "Saving a note with plain file writes.",
    """store = me.userdir / "memory"
store.mkdir()
(store / "zebra-feeding.md").write_text(
    "---\\ntype: insight\\ntitle: Zebra feeding\\n"
    "description: Use when feeding the zebras\\n---\\n\\n"
    "Zebras are fed hay at dawn.\\n",
    encoding="utf-8",
)""",
)

_SEARCH = execute_python_turn(
    "Searching the note and recording what was found.",
    """found = await wiki.search("zebras hay", limit=5)
(me.userdir / "found.txt").write_text(",".join(hit["path"] for hit in found))""",
)

_RETURN = execute_python_turn("Done.", return_expression())


@pytest.mark.anyio
async def test_a_pathlib_memory_directory_is_searched_by_the_next_code_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    turns = (_WRITE_WITH_PATHLIB, _SEARCH, _RETURN)
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            personal_id = await permitted_personal_context(host)
            inference = await converse(host, personal_id, "Keep a note about zebras")
            state = host_server_state(host.app)
            snapshot = await view_context(
                state.services.runtime, ContextId(personal_id)
            )
            (fact,) = (
                item
                for item in snapshot.inference_facts
                if str(item.inference_id) == inference
            )
            assert fact.phase is RunPhase.SUCCEEDED, fact.error

    userdir = context_workspace_root(root, ContextId(personal_id))
    assert (userdir / "found.txt").read_text(encoding="utf-8") == "zebra-feeding.md"
