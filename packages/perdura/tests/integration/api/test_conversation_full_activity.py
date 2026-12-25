"""Conversation full activity interleaves messages and CodeRuns on a real Host."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]


async def test_conversation_full_activity_interleaves_real_code_runs_and_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Create work item.",
                "item = await work.create('Audit logs', done_when='Summary sent.')\nchecked = 42",
                title="Create audit work item",
            ),
            code_tool_turn(
                "Inspect silently.",
                "checked",
                title="Check current count",
            ),
            code_tool_turn(
                "Try bad key.",
                "{'ok': 1}['missing']",
                title="Read missing key",
            ),
            code_tool_turn(
                "Send reply.",
                "await me.dashboard.send('Audit complete.')",
                title="Reply to operator",
            ),
            "Done.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            channel = str(operator_channel_id(ContextId(context)))
            await post_directed_message(host, context, "Please audit the logs.")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: len(state.code_run_ends) == 4 and parked(state),
                what="all four CodeRuns to settle",
            )

            # Conversation-only (default) omits activity and returns only messages.
            convo_resp = await host.http.get(
                f"/ui-api/v1/contexts/{context}/channels/{channel}/messages"
            )
            assert convo_resp.status_code == 200, convo_resp.text
            convo_body = convo_resp.json()
            assert convo_body["activity"] is None
            assert len(convo_body["messages"]) == 2

            # Full activity interleaves messages and CodeRuns with recorded facts.
            full_resp = await host.http.get(
                f"/ui-api/v1/contexts/{context}/channels/{channel}/messages",
                params={"include_activity": "true", "limit": 50},
            )
            assert full_resp.status_code == 200, full_resp.text
            full_body = full_resp.json()
            assert full_body["has_more"] is False
            activity = list(reversed(full_body["activity"]))

            kinds = [entry["kind"] for entry in activity]
            assert kinds[0] == "message"
            assert kinds.count("code_run") == 4
            assert kinds.count("message") == 2

            code_runs = [
                entry["code_run"] for entry in activity if entry["kind"] == "code_run"
            ]
            by_title = {row["title"]: row for row in code_runs}
            created = by_title["Create audit work item"]
            assert created["head_call"] is not None
            assert "work.create" in created["head_call"]
            assert created["wake_kind"] == "message"
            assert created["namespace_change_counts"] is not None
            assert created["namespace_change_counts"]["variables"] >= 1
            assert any(op["name"] == "work.create" for op in created["operations"])
            assert created["execution_ms"] is not None

            silent = by_title["Check current count"]
            assert silent["head_call"] is None
            assert silent["namespace_change_counts"] == {
                "variables": 0,
                "functions": 0,
                "handles": 0,
            }
            assert silent["operations"] == []

            failed = by_title["Read missing key"]
            assert failed["status"] == "failed"

            # Paged reads cover the exact same sequence with no duplicates or gaps.
            paged = []
            cursor = None
            while True:
                params: dict[str, object] = {"include_activity": "true", "limit": 2}
                if cursor is not None:
                    params["cursor"] = cursor
                page_resp = await host.http.get(
                    f"/ui-api/v1/contexts/{context}/channels/{channel}/messages",
                    params=params,
                )
                assert page_resp.status_code == 200, page_resp.text
                page = page_resp.json()
                paged.extend(page["activity"])
                if not page["has_more"]:
                    break
                cursor = page["next_cursor"]
                assert cursor is not None
            assert [item["order_key"] for item in paged] == [
                item["order_key"] for item in full_body["activity"]
            ]
