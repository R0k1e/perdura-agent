"""A parent reads its settled workspace's outcome without loading its history.

Personal opens a workspace and keeps its handle. The workspace keeps an hourly
timer, so Perdura keeps it open, and returns its goal; Personal hears the
outcome. After a Host restart, Personal's next Step reads the kept handle's
result, which the workspace's returned goal settles, read from its current
state: the workspace loads none of its history.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import converse, permitted_personal_context
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_OPEN_AND_KEEP_THE_HANDLE = execute_python_turn(
    "Handing it off and keeping its handle.",
    'reading_list = await workspace.open("Keep the reading list")\nreturn',
)

_KEEP_A_TIMER_AND_RETURN = execute_python_turn(
    "Keeping an hourly check and returning.",
    """await events.subscribe(
    source=events.source.timer.every(3600.0, max_fires=24),
    action=events.action.msg(text="Check the reading list."),
)
return""",
)

_HEAR_THE_OUTCOME = execute_python_turn("The workspace returned.", "return")

_READ_THE_RESULT = execute_python_turn(
    "Reading what the workspace returned.",
    """kept = await reading_list.result()
assert kept is None, kept
return""",
)


def _children(host: LaneHost, parent_id: str) -> set[str]:
    directory = host_server_state(host.app).services.runtime.state.contexts
    return {
        str(entry.intent.context_id)
        for entry in directory.entries
        if entry.intent.parent_context_id == ContextId(parent_id)
    }


def _settled(state: ContextState) -> bool:
    return bool(state.runs) and all(
        run.phase in SETTLED_RUN_PHASES for run in state.runs
    )


async def test_a_parent_reads_a_returned_workspace_without_its_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with pytest.MonkeyPatch.context() as first_host:
        async with scripted_inference(
            root,
            first_host,
            (_OPEN_AND_KEEP_THE_HANDLE, _KEEP_A_TIMER_AND_RETURN, _HEAR_THE_OUTCOME),
        ) as inference:
            async with open_lane_host(root) as host:
                personal_id = await permitted_personal_context(host)
                await converse(host, personal_id, "Keep the reading list")
                (workspace_id,) = _children(host, personal_id)
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=workspace_id,
                    predicate=lambda state: state.record.goal_outcome is not None
                    and _settled(state),
                    what="the workspace to return its goal",
                )
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=personal_id,
                    predicate=lambda state: inference.unserved_turns == 0
                    and len(state.runs) >= 2
                    and _settled(state),
                    what="Personal to hear the workspace's outcome",
                )

    async with scripted_inference(root, monkeypatch, (_READ_THE_RESULT,)) as inference:
        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            workspace = ContextId(workspace_id)

            asked = await converse(host, personal_id, "What did the workspace say?")
            personal = await runtime.current(ContextId(personal_id))
            assert personal.run(asked).phase is RunPhase.SUCCEEDED, personal.run(asked)
            assert inference.unserved_turns == 0

            assert isinstance(await runtime.current(workspace), CurrentContextState)
            assert runtime.contexts.history_loads(workspace) == 0
