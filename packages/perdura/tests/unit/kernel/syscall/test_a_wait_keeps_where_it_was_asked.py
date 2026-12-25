"""A wait for a WorkItem looks for ends from the position of its request on.

The request and the start of a call mostly land in one commit, and later
commits write its next stages, so the position has to stay through all of them.
"""

from pathlib import Path

import pytest
from helpers.lived_context import open_lived_context
from perdura.abi.execution.syscall import OperationPhase
from perdura.kernel.context.delegation import AWAIT_WORK_COMPLETION
from perdura.primitive.identities import MessageId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.work")]


@pytest.mark.parametrize(
    "phase", [OperationPhase.REQUEST_COMMITTED, OperationPhase.EXECUTING]
)
async def test_a_wait_keeps_the_position_of_its_request(
    tmp_path: Path, phase: OperationPhase
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    try:
        call = await context.calls(
            await context.runs("code"),
            AWAIT_WORK_COMPLETION,
            {"context_id": str(context.store.context_id), "work_item_id": "own"},
            phase=phase,
        )
        found = await context.store.log.get(MessageId(f"{call.operation_id}:requested"))
        assert found is not None
        asked_at, *_ = found
        assert call.request_position == asked_at

        ended = await context.breaks(call)
        assert ended.request_position == asked_at
    finally:
        await context.close()
