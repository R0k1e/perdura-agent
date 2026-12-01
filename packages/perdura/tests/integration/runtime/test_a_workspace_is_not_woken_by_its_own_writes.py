"""A workspace Agent that writes and suspends waits for real input.

Each Step writes the same note and parks. The receipt of the first write is
read by the Step a directed message wakes, never as the wake itself, and a
rewrite that leaves the note as it was leaves no receipt for the next Step.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import (
    permitted_workspace_context,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.step_write_receipt import (
    STEP_WRITE_RECEIPT,
    StepWriteReceipt,
)
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import MessageId

pytestmark = pytest.mark.contract_family("runtime.context")

_WRITE_AND_SUSPEND = """from pathlib import Path
(Path(me.workspace) / "note.txt").write_text("one line\\n", encoding="utf-8")
await suspend()"""


def _parked_after(state: ContextState, steps: int) -> bool:
    return (
        len(state.steps) == steps
        and state.steps[-1].terminal is not None
        and bool(state.runs)
        and state.runs[-1].phase is RunPhase.WAITING
    )


def _names(
    state: ContextState, message_ids: tuple[MessageId, ...]
) -> list[MessageName]:
    return [state.inbox.frame(message_id).meta.name for message_id in message_ids]


def _receipts(state: ContextState, step: StepProjection) -> list[StepWriteReceipt]:
    return [
        StepWriteReceipt.model_validate(state.inbox.frame(message_id).payload)
        for message_id in step.inbox_message_ids
        if state.inbox.frame(message_id).meta.name == STEP_WRITE_RECEIPT
    ]


@pytest.mark.anyio
async def test_a_workspace_agent_is_woken_by_messages_not_by_its_own_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "own-writes"
    turns = (
        execute_python_turn("Writing the note and waiting.", _WRITE_AND_SUSPEND),
        execute_python_turn("Writing the same note and waiting.", _WRITE_AND_SUSPEND),
        execute_python_turn("Waiting for the next message.", "await suspend()"),
    )
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            server = host_server_state(host.app)

            await post_directed_message(host, workspace, "Write the note.")
            first = await wait_for_context_state(
                server,
                context_id=workspace,
                predicate=lambda state: _parked_after(state, 1),
                what="the writing Step parked its Task",
            )
            assert first.steps[0].terminal is not None
            assert first.steps[0].terminal.error is None

            await post_directed_message(host, workspace, "Write it again.")
            second = await wait_for_context_state(
                server,
                context_id=workspace,
                predicate=lambda state: _parked_after(state, 2),
                what="the Step the second message woke parked its Task",
            )
            woken = second.steps[1]
            assert STEP_WRITE_RECEIPT not in _names(second, woken.wake_message_ids)
            assert woken.wake_message_ids
            (receipt,) = _receipts(second, woken)
            assert receipt.step_id == second.steps[0].step_id
            assert receipt.receipt.counts.changed_total == 1
            assert [entry.path for entry in receipt.receipt.changed] == ["note.txt"]

            await post_directed_message(host, workspace, "Anything else?")
            third = await wait_for_context_state(
                server,
                context_id=workspace,
                predicate=lambda state: _parked_after(state, 3),
                what="the Step the third message woke parked its Task",
            )
            assert _receipts(third, third.steps[2]) == []
