"""An Agent's Handle reads exact records by id, as `me.history(refs=...)` does.

On a real Host one CodeRun leaves a record; the next reads it by its
CodeRun id through `me.history` and through the Agent's own Handle.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    code_tool_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.sdk import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_KEEP = "history_refs_marker = 'kept-by-the-first-code'\nhistory_refs_marker"

_READ = (
    "agent = me.get(me.context_id)\n"
    "hits = await agent.search('history_refs_marker', plane='code', limit=1)\n"
    "refs = [hits[0]['code_run_id']]\n"
    "through_handle = await agent.history(refs=refs)\n"
    "through_me = await me.history(refs=refs)\n"
    "report = {'refs': refs, 'handle': through_handle, 'me': through_me}\n"
    + written_report_return()
)


async def test_the_handle_reads_the_records_its_refs_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        code_tool_turn("Keep a record.", _KEEP),
        code_tool_turn("Read it by id.", _READ),
    )
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Keep and read a record")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda current: len(current.code_runs.settled) == 2
                and parked(current),
                what="both CodeRuns to settle",
            )
            assert all(
                item.outcome is CodeRunOutcome.SUCCEEDED
                for item in state.code_runs.settled
            ), [(item.outcome, item.detail) for item in state.code_runs.settled]
            report = await read_written_json_object(
                tmp_path, ContextId(context), context="history refs report"
            )
    assert report["handle"] == report["me"], report
    (row,) = report["handle"]["items"]
    assert row["ref"] == report["refs"][0], row
    assert "kept-by-the-first-code" in str(row), row
