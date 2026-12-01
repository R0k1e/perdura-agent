"""Withdraw waits through native Run aggregation and real Context reducers."""

from pathlib import Path

import pytest
from helpers.native_run_operation_boundary import (
    NativeProviderContext,
    NativeRunOperationBoundary,
)
from perdura.abi.execution.run_owned_operations import WorkOperation
from perdura.abi.execution.work_operations import parse_work_request
from perdura.kernel.context.scheduling.models import (
    ScheduleId,
    SchedulePhase,
    SchedulePurpose,
    ScheduleRecord,
    ScheduleState,
    WorkDeadlineTarget,
)
from perdura.kernel.context.work.commands import WITHDRAW_WORK_WAIT
from perdura.kernel.context.work.models import (
    DeadlineWorkWait,
    WithdrawWorkWait,
    WorkItemRecord,
    WorkPhase,
    WorkState,
    WorkWaitRegistration,
)
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    WorkItemId,
)

_WORK_ITEM = WorkItemId("work-1")
_REGISTRATION = MessageId("wait-registration-1")
_SCHEDULE = ScheduleId("wait-deadline-1")


class _CapturingAccess(NativeRunOperationBoundary):
    def __init__(self, root: Path, state):
        super().__init__(root)
        work, schedules = state
        self.state = self.state.model_copy(
            update={"work": work, "schedules": schedules}
        )


def _state(*, phase: WorkPhase, with_wait: bool, with_schedule: bool):
    registration = (
        WorkWaitRegistration(
            run_id=RunId("run-0"),
            registration_id=_REGISTRATION,
            registration_position=LogPosition(4),
            wait=DeadlineWorkWait(due_at=OccurredAt(30)),
        )
        if with_wait
        else None
    )
    work = WorkState(
        items=(
            WorkItemRecord(
                work_item_id=_WORK_ITEM,
                context_id=ContextId("long-context"),
                goal="hold a deadline wait",
                phase=phase,
                active_wait=registration,
            ),
        )
    )
    schedules = (
        ScheduleState(
            schedules=(
                ScheduleRecord(
                    schedule_id=_SCHEDULE,
                    purpose=SchedulePurpose.WORK_DEADLINE,
                    due_at=OccurredAt(30),
                    target=WorkDeadlineTarget(
                        registration_id=_REGISTRATION, work_item_id=_WORK_ITEM
                    ),
                    phase=SchedulePhase.PENDING,
                ),
            )
        )
        if with_schedule
        else ScheduleState()
    )
    return work, schedules


async def _withdraw(access):
    executor = access.executor(
        WorkOperation.WITHDRAW_WAIT.value,
        {"work_item_id": str(_WORK_ITEM)},
        operation_id=OperationId("withdrawal"),
    )
    context = NativeProviderContext(executor)
    prepared = await executor.prepare_work(
        WorkOperation.WITHDRAW_WAIT,
        parse_work_request(
            WorkOperation.WITHDRAW_WAIT, {"work_item_id": str(_WORK_ITEM)}
        ),
        context,
    )
    try:
        await context.require_permissions(
            prepared.requirements, ownership=prepared.ownership
        )
        return await prepared.invoke(context)
    finally:
        prepared.close()


@pytest.mark.anyio
async def test_withdrawal_submits_the_command_carrying_the_held_registration(
    tmp_path,
) -> None:
    access = _CapturingAccess(
        tmp_path, _state(phase=WorkPhase.ACTIVE, with_wait=True, with_schedule=True)
    )

    await _withdraw(access)

    assert [command.name for command in access.commands] == [WITHDRAW_WORK_WAIT]
    data = access.commands[0].data
    assert isinstance(data, WithdrawWorkWait)
    # The registration comes from the WorkItem's own held wait, not from the
    # caller: withdraw() takes no argument, so nothing else could supply it.
    assert data.work_item_id == _WORK_ITEM
    assert data.registration_id == _REGISTRATION
    # A pending deadline is present, so its cancellation gets a stable id --
    # the kernel decision refuses the pair in either inconsistent direction.
    assert data.deadline_cancel_message_id is not None
    assert data.message_id != data.deadline_cancel_message_id


@pytest.mark.anyio
async def test_withdrawing_a_wait_holding_no_schedule_carries_no_cancellation_id(
    tmp_path,
) -> None:
    access = _CapturingAccess(
        tmp_path, _state(phase=WorkPhase.ACTIVE, with_wait=True, with_schedule=False)
    )

    await _withdraw(access)

    data = access.commands[0].data
    assert isinstance(data, WithdrawWorkWait)
    assert data.deadline_cancel_message_id is None


@pytest.mark.anyio
async def test_withdrawing_when_nothing_is_awaited_commits_nothing_and_states_that(
    tmp_path,
) -> None:
    """The state this call asks for already holds, so it is not a refusal.

    It commits no Command at all and answers with the item's own state, which
    shows no wait -- the answer the Agent needed.
    """

    access = _CapturingAccess(
        tmp_path, _state(phase=WorkPhase.ACTIVE, with_wait=False, with_schedule=False)
    )

    view = await _withdraw(access)

    assert access.commands == []
    assert isinstance(view, dict)
    assert view["active_wait"] is None
    assert view["active_wait_display"] == ""
    assert view["phase"] == WorkPhase.ACTIVE.value
