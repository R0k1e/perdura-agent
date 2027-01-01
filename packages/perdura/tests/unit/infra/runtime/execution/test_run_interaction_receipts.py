"""A call of code replays its interaction's SQLite receipt without a new card."""

from helpers.code_call_operations import (
    communication_services,
    open_code_call_context,
    run_interaction,
)
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.execution.syscall import OperationPhase
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.rows import MESSAGE


async def test_reconciled_interaction_replays_the_real_sqlite_receipt(tmp_path):
    context = await open_code_call_context(tmp_path)
    arguments = {
        "channel_id": str(operator_channel_id(context.context_id)),
        "title": "Continue?",
        "body": "Release",
    }
    operation = InteractionOperation.REQUEST_CONFIRMATION
    call = await context.records_call(
        operation.value, arguments, phase=OperationPhase.EXECUTING
    )
    executor = context.executor(call, services=communication_services(context))

    async def held():
        return context.held.store.position, await context.rows(
            lambda rows: rows.all(MESSAGE)
        )

    try:
        _position, initial = await held()
        first = await run_interaction(executor, operation, arguments)
        before = await held()
        replayed = await run_interaction(executor, operation, arguments)
        assert first == replayed
        assert await held() == before
        assert executor.call.committed_message_ids == (first["request_message_id"],)
        assert len(before[1]) == len(initial) + 1
    finally:
        await context.held.close()
