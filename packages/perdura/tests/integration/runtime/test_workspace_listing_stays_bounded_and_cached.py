"""Workspace listing appears in volatile state without repeating per turn or breaking cache."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import converse, first_turn_ends
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    scripted_inference,
)
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk._generated.models import Folder
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]


async def test_workspace_listing_shows_once_in_volatile_state_and_keeps_prefix_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "report.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (workspace / "docs").mkdir()
    (workspace / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")

    responses = (
        code_tool_turn("Check workspace.", "1 + 1"),
        "Checked.",
        "Second answer.",
    )
    async with (
        scripted_inference(store_root, monkeypatch, responses) as inference,
        open_lane_host(store_root) as host,
    ):
        created = await host.sdk.contexts.create(
            ContextCreateRequest(
                instructions="Inspect the workspace.",
                spec=ContextCreateSpec(
                    model_id=SCRIPTED_MODEL_ID,
                    mcp_servers=[],
                    folder=Folder(root=str(workspace)),
                ),
            ),
            idempotency_key=IdempotencyKey("workspace-listing-cache"),
        )
        assert isinstance(created, Success), created
        context_id = str(created.unwrap().context_id)
        await first_turn_ends(host, context_id)
        await converse(host, context_id, "One more question.")
        payloads = list(inference.received_payloads)

    first_open = payloads[0]["messages"]
    assert "[workspace_files]" not in first_open[0]["content"]
    assert "[workspace_files]" not in first_open[1]["content"]
    assert "[workspace_files]" in first_open[2]["content"]
    assert "report.csv" in first_open[2]["content"]
    assert "docs/" in first_open[2]["content"]
    assert "docs/guide.md" in first_open[2]["content"]

    tool_turn = payloads[1]["messages"]
    assert len(tool_turn) == 5
    assert "[workspace_files]" not in tool_turn[-1]["content"]

    second_open = payloads[2]["messages"]
    assert second_open[0]["content"] == first_open[0]["content"]
    assert second_open[1]["content"] == first_open[1]["content"]
