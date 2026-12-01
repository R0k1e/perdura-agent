"""Personal reads idle once a handed-off job is delivered and forwarded.

Personal hands a comparison to a workspace. The workspace completes a Work
item with the file and waits; the delivered result reaches Personal as a
notice. Personal fetches and forwards the file, thanks the workspace, which
then returns, and parks once the result is in. The Dashboard reads Personal
as idle, and automatic Run names expose no Host path.

The workspace returns only after Personal has taken the delivery, so the
delivery alone starts Personal's second Run. The person's request is the
only Run named from a message. The result then reaches Personal during the
second Run's Step or after its park; either way Personal takes one more Step
for it.
"""

from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import (
    converse,
    personal_context_id,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    NamingAnswer,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import RunRecord

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_HAND_OFF = execute_python_turn(
    "Hand the comparison to a workspace.",
    'job = await workspace.open("Write the framework comparison.")\nreturn',
)
_CHILD_DELIVERS = execute_python_turn(
    "Complete the comparison and wait for thanks.",
    """from pathlib import Path
comparison = await work.create(
    "Write the framework comparison",
    refs=[me.context],
    done_when="The comparison file is ready to share.",
)
await comparison.start()
path = Path(me.workspace) / "framework-comparison.md"
path.write_text("# Comparison\\n")
await comparison.complete(title="Framework comparison", files=[path])
await suspend()""",
)
_CHILD_RETURNS = execute_python_turn("Thanked; return.", "return")
_FETCH_AND_FORWARD = execute_python_turn(
    "Fetch the file, forward it, thank the workspace and park.",
    """from pathlib import Path
listed = await workspace.list(include_archived=True)
rows = await listed[0].deliveries()
row, = rows
assert row["kind"] == "result"
assert row["name"] == "framework-comparison.md"
written = await listed[0].fetch(row)
assert Path(written).read_bytes() == b"# Comparison\\n"
await me.dashboard.send("Here is the comparison.", files=[written])
await listed[0].send("Thanks, it is forwarded.")
await suspend()""",
)
_RESULT_IN = execute_python_turn("The workspace returned; park.", "await suspend()")


def _named_automatically(state: ContextState, run: RunRecord) -> bool:
    """The person's request and any message-started Run get names."""

    return state.runs[0] is run or run.invocation.communication_origin is not None


async def _progress(host: LaneHost, context_id: str) -> dict:
    response = await host.http.get(f"/ui-api/v1/contexts/{context_id}/progress")
    assert response.status_code == 200, response.text
    return response.json()


async def test_a_delivered_and_forwarded_handoff_reads_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    turns = (
        _HAND_OFF,
        _CHILD_DELIVERS,
        _FETCH_AND_FORWARD,
        _CHILD_RETURNS,
        _RESULT_IN,
    )
    async with scripted_inference(root, monkeypatch, turns) as inference:
        for label in (
            "Compare frameworks",
            "Write the comparison",
            "Comparison delivered",
            "Thanks received",
            "Spare",
        ):
            inference.naming_answers.append(NamingAnswer(run_name=label))
        async with open_lane_host(root) as host:
            personal_id = await personal_context_id(host)
            await converse(host, personal_id, "Compare two frameworks for me.")
            parked = await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal_id,
                # Naming runs beside each Run and lands after it, so the park
                # alone does not say the named Runs carry their names yet.
                predicate=lambda state: inference.unserved_turns == 0
                and not any(
                    run.phase not in {RunPhase.WAITING, RunPhase.SUCCEEDED}
                    for run in state.runs
                )
                and all(
                    state.recorded_name(run.invocation.run_id) is not None
                    for run in state.runs
                    if _named_automatically(state, run)
                ),
                what="Personal to park and name its Runs once the result is in",
            )
            progress = await _progress(host, personal_id)
            with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not progress["waits_only_for_reply"]:
                    await anyio.sleep(0.3)
                    progress = await _progress(host, personal_id)
            detail = [
                (run["phase"], run["name"], run["name_source"])
                for run in progress["runs"]
            ]
            assert progress["waits_only_for_reply"], detail
            named = {
                str(run.invocation.run_id): _named_automatically(parked, run)
                for run in parked.runs
            }
            # The result joins the delivery's Run, or starts one after it.
            assert len(progress["runs"]) in {2, 3}, detail
            assert sum(named.values()) == 1, detail
            assert [run["name_source"] for run in progress["runs"]] == [
                "auto" if named[run["run_id"]] else None for run in progress["runs"]
            ], detail
            assert not any("/" in run["name"] for run in progress["runs"]), detail
