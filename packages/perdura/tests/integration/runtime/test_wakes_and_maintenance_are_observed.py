"""An operator reads why a Context woke and what its Maintenance did.

A real Host answers scripted turns: a message whose background CodeRun wakes a
second inference that replies, a message the model only remarks on, a
Maintenance that folds the tail, and a message answered by reading one folded
record back. `perdura observe wakes` and `observe maintenance` report them.
"""

from __future__ import annotations

import json
from pathlib import Path
from time import time

import anyio
import pytest
from anyio import to_thread
from helpers.context_view import ContextView
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.idle_maintenance import worth_folding
from helpers.queued_inference import (
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura import __main__ as cli_entrypoint
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.kernel.context.maintenance_effect import maintenance_runs
from perdura.primitive.identities import ContextId, OccurredAt

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]


async def _observe(
    root: Path, capsys: pytest.CaptureFixture[str], *arguments: str
) -> dict[str, object]:
    capsys.readouterr()
    exit_code = await to_thread.run_sync(
        cli_entrypoint.main, ["--instance", str(root), "observe", *arguments]
    )
    output = capsys.readouterr()
    assert exit_code == 0, output.err
    return json.loads(output.out)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed CodeRuns sleep, send a dashboard Message, edit the context and read history; they acquire no external process or dependency.",
)
async def test_wakes_and_a_maintenance_are_reported_from_recorded_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fold = execute_python_turn(
        "Folding the tail.",
        "refs = [ref for entry in me.context.tail for ref in entry['sources']]\n"
        "me.context.history.append(\n"
        "    {'kind': 'history', 'text': 'Invoices were discussed.', 'sources': refs}\n"
        ")\n"
        "me.context.tail[:] = []\n",
    )
    read_back = execute_python_turn(
        "Reading a folded record back.",
        "await me.history(refs=[me.context.history[0]['sources'][0]])",
    )
    turns = (
        code_tool_turn(
            "Working in the background.",
            "import asyncio\nawait asyncio.sleep(0.2)\n'ready'",
            background=True,
        ),
        "Started.",
        execute_python_turn("Reporting.", "await me.dashboard.send('ready')"),
        "Done.",
        "Nothing to do.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns) as inference:
        async with open_lane_host(tmp_path) as host:
            context_id = await personal_context_id(host)
            state = host_server_state(host.app)
            runtime = state.services.runtime
            assert isinstance(runtime, ContextHostRuntime)

            async def settled(admissions: int) -> ContextView:
                return await wait_for_context_state(
                    state,
                    context_id=context_id,
                    predicate=lambda snapshot: len(snapshot.inferences) == admissions
                    and snapshot.active_inference is None,
                    what=f"{admissions} settled inferences",
                )

            await converse(host, context_id, worth_folding("Check the invoices"))
            await settled(2)
            await converse(host, context_id, "Thanks")
            await settled(3)
            inference.load((fold, "Maintained.", read_back, "Read."))
            await runtime.conversations.reconcile_idle_maintenance(
                ContextId(context_id), OccurredAt(time() + 3600)
            )
            await settled(4)
            await converse(host, context_id, "What did we say?")
            final = await settled(5)
            stored = await runtime.snapshot(ContextId(context_id))

            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                wakes = await _observe(tmp_path, capsys, "wakes", "--since", "1h")
                limited = await _observe(
                    tmp_path,
                    capsys,
                    "wakes",
                    "--context-id",
                    context_id,
                    "--limit",
                    "2",
                )
                maintenance = await _observe(tmp_path, capsys, "maintenance")

    summary = wakes["summary"]
    rows = wakes["rows"]
    # The test admits the Maintenance with a time an hour ahead, its idle
    # deadline, so it sorts after the message answered later.
    assert [row["reasons"] for row in rows] == [
        ["message"],
        ["code_run_settled"],
        ["message"],
        ["message"],
        ["maintenance_due"],
    ]
    assert [row["empty"] for row in rows] == [False, False, True, False, False]
    assert [row["model_calls"] for row in rows] == [2, 2, 1, 2, 2]
    assert rows[1]["messages_sent"] == 1
    assert rows[4]["context_edits"] == 1
    assert {row["inference_id"] for row in rows} == {
        str(item.origin.operation_id) for item in final.inferences
    }
    assert all(row["inputs"] for row in rows)
    assert (summary["empty"], summary["succeeded"]) == (1, 5)
    # The background result's inference counts for the message that began it.
    assert summary["events_by_category"] == {"user_message": 3}
    assert summary["model_calls_per_event"] == pytest.approx(7 / 3)
    assert summary["max_model_calls_per_event"] == 4
    assert summary["model_calls_without_event"] == 2
    assert [row["inference_id"] for row in limited["rows"]] == [
        row["inference_id"] for row in rows[-2:]
    ]
    assert limited["omitted_rows"] == 3
    assert limited["summary"] == summary

    (run,) = maintenance["rows"]
    assert run["inference_id"] == rows[4]["inference_id"]
    assert run["before_tokens"] > run["after_tokens"] > 0
    assert run["folded_entries"] > 0
    assert run["folded_refs"] > 0
    assert (run["read_back_calls"], run["read_back_refs"]) == (1, 1)
    assert run["read_back_share"] == pytest.approx(1 / run["folded_refs"])
    # A settlement recorded without the effect is listed without its sizes.
    (unmeasured,) = maintenance_runs(stored, {})
    assert (unmeasured.phase, unmeasured.before_tokens) == ("succeeded", None)
