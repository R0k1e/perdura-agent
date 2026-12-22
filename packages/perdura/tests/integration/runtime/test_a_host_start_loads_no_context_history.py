"""A Host start reads current state only: no Context loads its history.

Personal opens a workspace and keeps its handle. After its execution settles,
a legacy workspace is reclaimed and a native continuing workspace stays open.
On restart, the workspace and Personal both reconcile from current state;
none of them loads a history.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import converse, permitted_personal_context
from helpers.execution_path import native_execution
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.kernel.context import actor as actor_module
from perdura.kernel.context.state import CurrentContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_RECONCILIATION_DWELL_SECONDS = 4.0
_GOAL = "Check the reading list once"

_OPEN_AND_KEEP_THE_HANDLE = execute_python_turn(
    "Handing it off and keeping its handle.",
    f"reading_list = await workspace.open({_GOAL!r})\n" + return_expression(),
)
_RETURN = execute_python_turn("Nothing more to do.", return_expression())


def _children(host: LaneHost, parent_id: str) -> set[str]:
    directory = host_server_state(host.app).services.runtime.state.contexts
    return {
        str(entry.intent.context_id)
        for entry in directory.entries
        if entry.intent.parent_context_id == ContextId(parent_id)
    }


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent script opens a workspace and finishes its execution; the test restarts a prepared Host and reads its current state without dependency acquisition.",
)
async def test_a_restarted_host_loads_no_context_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(
        root, monkeypatch, (_OPEN_AND_KEEP_THE_HANDLE, _RETURN)
    ) as inference:
        async with open_lane_host(root) as host:
            personal_id = await permitted_personal_context(host)
            await converse(host, personal_id, _GOAL)
            (workspace_id,) = _children(host, personal_id)
            if native_execution():
                workspace = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=workspace_id,
                    predicate=lambda state: bool(state.runs)
                    and all(run.phase in SETTLED_RUN_PHASES for run in state.runs),
                    what="the continuing workspace inference to finish",
                )
                assert workspace.record.lifecycle is ContextLifecycle.OPEN
            else:
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=workspace_id,
                    predicate=lambda state: state.record.lifecycle
                    is ContextLifecycle.CLOSED,
                    what="Perdura to close the returned workspace",
                )
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal_id,
                predicate=lambda state: inference.unserved_turns == 0
                and bool(state.runs)
                and all(run.phase in SETTLED_RUN_PHASES for run in state.runs),
                what="Personal to go idle",
            )

    async with scripted_inference(root, monkeypatch, ()):
        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            # Startup reconciliation of the closed workspace runs after the
            # Host reports ready; give it time to touch every Context.
            await anyio.sleep(_RECONCILIATION_DWELL_SECONDS)
            for context_id in (personal_id, workspace_id):
                state = await runtime.current(ContextId(context_id))
                assert isinstance(state, CurrentContextState), context_id
                assert runtime.contexts.history_loads(ContextId(context_id)) == 0
            expected = (
                ContextLifecycle.OPEN if native_execution() else ContextLifecycle.CLOSED
            )
            assert (
                await runtime.current(ContextId(workspace_id))
            ).record.lifecycle is expected


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent script opens a workspace and finishes its execution; the test reads and drops Host history without launching an Agent command or acquiring dependencies.",
)
async def test_a_loaded_history_is_dropped_once_the_context_is_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(
        root, monkeypatch, (_OPEN_AND_KEEP_THE_HANDLE, _RETURN)
    ) as inference:
        async with open_lane_host(root) as host:
            personal_id = await permitted_personal_context(host)
            await converse(host, personal_id, _GOAL)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal_id,
                predicate=lambda state: inference.unserved_turns == 0
                and bool(state.runs)
                and all(run.phase in SETTLED_RUN_PHASES for run in state.runs),
                what="Personal to go idle",
            )

    monkeypatch.setattr(actor_module, "HISTORY_IDLE_SECONDS", 1.0)
    async with scripted_inference(root, monkeypatch, ()):
        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            context = ContextId(personal_id)
            assert not isinstance(
                await runtime.contexts.snapshot(context), CurrentContextState
            )
            assert runtime.contexts.history_loads(context) == 1
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not isinstance(
                    await runtime.current(context), CurrentContextState
                ):
                    await anyio.sleep(0.25)
