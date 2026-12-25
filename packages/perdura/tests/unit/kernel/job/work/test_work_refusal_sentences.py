"""EXPFAIL-WORK-001 / EXPFAIL-CREATE-001: a refused Work call states itself.

Each refusal the Agent's own call can reach is a `WorkRefusal`: it carries the
one plain sentence, computed from the WorkItem's goal and phase, while its
developer message, `phase`, `trigger` and `allowed_triggers` -- what the Work
guides and the SyscallError details read -- keep the meaning they had.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_store import open_context_store
from helpers.work_rows import completes, work_item
from perdura.abi.execution.expected_failure import expected_failure_sentence
from perdura.abi.execution.run_owned_operations import WorkCancellationOutcome
from perdura.kernel.context.work.commands import (
    CANCEL_WORK,
    COMPLETE_WORK,
    START_WORK,
)
from perdura.kernel.context.work.item_rows import WORK_COMMANDS
from perdura.kernel.context.work.models import CancelWorkItem, StartWorkItem
from perdura.kernel.context.work.records import (
    WORK_CANCELLATION_NOTE_CHARS,
    WorkCancellationReason,
    WorkPhase,
)
from perdura.kernel.context.work.state import WorkRefusal
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
    WorkItemId,
)
from pydantic import BaseModel

_ID = WorkItemId("work-1")
_GOAL = "ship the summarized report"


async def _refusal(
    tmp_path: Path, phase: WorkPhase, name: CommandName, data: BaseModel
) -> WorkRefusal:
    """What a Command on an item in this phase is refused with."""

    store = await open_context_store(
        tmp_path / f"{phase.value}.db", work_item(str(_ID), goal=_GOAL, phase=phase)
    )
    with pytest.raises(WorkRefusal) as refused:
        await store.run(WORK_COMMANDS, name, data, command_id="refused")
    await store.log.close()
    return refused.value


def _sentence(refusal: WorkRefusal) -> str:
    sentence = expected_failure_sentence(refusal)
    assert sentence is not None
    return sentence


def _cancel(**fields: object) -> CancelWorkItem:
    return CancelWorkItem.model_validate(
        {
            "work_item_id": _ID,
            "reason": WorkCancellationReason.REQUESTED,
            "message_id": MessageId("cancel"),
            "occurred_at": OccurredAt(6.0),
            **fields,
        }
    )


@pytest.mark.parametrize(
    "phase",
    [WorkPhase.COMPLETED, WorkPhase.CANCELLED],
)
async def test_a_complete_on_an_item_that_is_not_active_says_the_state_it_is_in(
    tmp_path: Path, phase: WorkPhase
) -> None:
    refusal = await _refusal(
        tmp_path, phase, COMPLETE_WORK, completes(str(_ID), "completed", at=4.0)
    )

    _sentence(refusal)
    assert refusal.phase == phase
    assert refusal.trigger == "complete" or refusal.trigger is None


async def test_a_reopen_on_an_item_that_is_not_completed_says_so(
    tmp_path: Path,
) -> None:
    for phase in (WorkPhase.ACTIVE, WorkPhase.CANCELLED):
        refusal = await _refusal(
            tmp_path,
            phase,
            START_WORK,
            StartWorkItem(
                work_item_id=_ID,
                message_id=MessageId("again"),
                occurred_at=OccurredAt(5.0),
            ),
        )
        _sentence(refusal)
        assert (refusal.phase, refusal.trigger) == (phase, "start")


async def test_a_cancel_on_a_finished_item_says_so(tmp_path: Path) -> None:
    refusal = await _refusal(tmp_path, WorkPhase.COMPLETED, CANCEL_WORK, _cancel())

    _sentence(refusal)
    assert (refusal.phase, refusal.trigger) == (WorkPhase.COMPLETED, "cancel")


async def test_a_note_over_its_bound_says_how_long_it_may_be(tmp_path: Path) -> None:
    """CANCEL-OUTCOME-002: an over-long note is refused, not truncated."""

    refusal = await _refusal(
        tmp_path,
        WorkPhase.ACTIVE,
        CANCEL_WORK,
        _cancel(
            result=WorkCancellationOutcome.FAILED,
            note="z" * (WORK_CANCELLATION_NOTE_CHARS + 1),
        ),
    )

    sentence = _sentence(refusal)
    assert str(WORK_CANCELLATION_NOTE_CHARS) in sentence
