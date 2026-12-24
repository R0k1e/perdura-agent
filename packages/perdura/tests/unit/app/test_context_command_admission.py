"""Runtime admission leaves the provider's own syscall ceiling intact.

A Command other than a delivery's is admitted without reading its Context's
state at all.
"""

from unittest.mock import AsyncMock, Mock

import anyio
import pytest
from helpers.held_loop_clock import held_loop_clock
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall_budget import (
    RESERVE_SECONDS,
    SyscallBudget,
    SyscallCeiling,
    syscall_ceiling,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_command_admission import (
    ContextCommandActorPort,
    ContextCommandAdmission,
)
from perdura.app.context_transport_preparation import ContextTransportPreparation
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)

_CEILING_SECONDS = 0.05
_RECORD_SECONDS = 0.2


@pytest.mark.anyio
@pytest.mark.parametrize("record_wait", ("receipt",))
async def test_runtime_admission_wait_does_not_spend_the_provider_ceiling(
    record_wait: str,
) -> None:
    owner = ContextId("owner")
    state = ContextState(
        record=ContextRecord(
            context_id=owner,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="test",
        ),
    )
    receipt = AppendReceipt(
        first_position=LogPosition(1),
        last_position=LogPosition(1),
        message_ids=(MessageId("title-changed"),),
    )

    async def read_receipt(*args: object) -> None:
        if record_wait == "receipt":
            clock.advance(_RECORD_SECONDS)

    async def snapshot(*args: object) -> ContextState:
        if record_wait == "snapshot":
            clock.advance(_RECORD_SECONDS)
        return state

    actors = Mock(spec=ContextCommandActorPort)
    actors.read_command_receipt = AsyncMock(side_effect=read_receipt)
    actors.snapshot = AsyncMock(side_effect=snapshot)
    actors.submit = AsyncMock(return_value=receipt)
    admission = ContextCommandAdmission(
        actors=actors,
        coordinator=ContextAdmissionCoordinator(),
        transports=Mock(spec=ContextTransportPreparation),
    )
    command = Command(
        command_id=CommandId("change-title"),
        name=CHANGE_CONTEXT_METADATA,
        data=ChangeContextMetadata(
            context_id=owner,
            expected_revision=0,
            title="Changed title",
            message_id=MessageId("title-changed"),
            occurred_at=OccurredAt(1),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test"),
            ),
        ),
    )
    with held_loop_clock() as clock:
        entered_at = anyio.current_time()
        budget = SyscallBudget(
            ceiling=SyscallCeiling.INLINE,
            remaining_seconds=30 + RESERVE_SECONDS,
            available_seconds=30,
            allowed_seconds=_CEILING_SECONDS,
        )
        committed = None
        provider_finished = False
        with (
            anyio.move_on_after(_CEILING_SECONDS) as scope,
            syscall_ceiling(scope, budget, entered_at=entered_at),
        ):
            committed = await admission.submit(
                owner, command, deadline=LocalDeadline(entered_at + 30)
            )
            # The runtime wait restores the provider's original allowance.
            assert scope.deadline == pytest.approx(clock() + _CEILING_SECONDS)
            clock.advance(_RECORD_SECONDS)
            await anyio.sleep_forever()
            provider_finished = True

    assert committed == receipt
    actors.submit.assert_awaited_once_with(
        owner, command, deadline=LocalDeadline(entered_at + 30)
    )
    assert scope.cancelled_caught
    assert not provider_finished
    actors.snapshot.assert_not_awaited()
