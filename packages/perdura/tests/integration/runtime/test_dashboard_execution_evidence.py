"""Execution evidence as the Dashboard reads it from a running Host."""

from pathlib import Path

import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference

pytestmark = pytest.mark.anyio


async def test_repeated_calls_locate_their_own_operations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = """first = await work.create("First", done_when="Done")
second = await work.create("Second", done_when="Done")
await first.cancel()
await second.cancel()"""
    async with scripted_inference(
        tmp_path, monkeypatch, (code_tool_turn("Work", code), "Done.")
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Do both")
            response = await host.http.get(f"/ui-api/v1/contexts/{context}/code-runs")
            assert response.status_code == 200
            operations = response.json()["items"][0]["operations"]
            calls = [item for item in operations if item["name"] == "work.create"]
            assert {item["source_line"] for item in calls} == {1, 2}
            for line in (1, 2):
                on_line = [item for item in calls if item["source_line"] == line]
                (parent,) = (
                    item for item in on_line if item["parent_operation_id"] is None
                )
                assert any(
                    item["parent_operation_id"] == parent["operation_id"]
                    for item in on_line
                )
