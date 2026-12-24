"""Who a Context is and whether it works, read from its rows."""

from pathlib import Path

from helpers.context_store import CONTEXT, open_context_store
from helpers.work_rows import queued_inference
from perdura.abi.context import ContextExecutionStatus
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.kernel.context.code_run_state import (
    InferenceAdmission,
    InferenceLifecycle,
    InferencePhase,
)
from perdura.kernel.context.current_state_records import ContextReclaimArchive
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import INFERENCE, ContextTransaction
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import MessageId, OccurredAt


def _ended(name: str, phase: InferencePhase) -> InferenceAdmission:
    failure = RunFailure(
        category=ErrorCategory.POLICY_DENIED,
        developer=DeveloperDiagnostic(summary="Stopped"),
        agent_sentence="Stopped",
        exit_code=1,
    )
    lifecycle = InferenceLifecycle(
        phase=phase,
        failure=failure if phase is InferencePhase.FAILED else None,
        terminal_message_id=MessageId(f"{name}:end"),
        settled_at=OccurredAt(3.0),
    )
    return queued_inference(name).model_copy(update={"lifecycle": lifecycle})


async def test_a_context_works_until_its_last_turn_has_ended(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    status = context_execution_status
    assert await store.read(status) is ContextExecutionStatus.IDLE

    await store.step(lambda tx: tx.put(_ended("one", InferencePhase.SUCCEEDED)))
    assert await store.read(status) is ContextExecutionStatus.IDLE
    await store.step(lambda tx: tx.put(queued_inference("two")))
    assert await store.read(status) is ContextExecutionStatus.WORKING
    await store.step(lambda tx: tx.put(_ended("two", InferencePhase.FAILED)))
    assert await store.read(status) is ContextExecutionStatus.FAILED

    # Maintenance is no turn: it neither works for a person nor hides a failure.
    maintenance = queued_inference("three").model_copy(update={"maintenance": True})
    await store.step(lambda tx: tx.put(maintenance))
    assert await store.read(status) is ContextExecutionStatus.FAILED

    def pause(tx: ContextTransaction) -> None:
        tx.put(tx.context.model_copy(update={"paused": True}))

    await store.step(pause)
    assert await store.read(status) is ContextExecutionStatus.PAUSED
    assert len(await store.read(lambda rows: rows.all(INFERENCE))) == 3
    await store.log.close()


async def test_what_a_context_is_now_holds_no_history(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db")

    async def now() -> ContextNow:
        return await store.log.read_rows(
            lambda rows, position: context_now(ContextRows(rows, position))
        )

    before = await now()
    await store.step(lambda tx: tx.put(_ended("one", InferencePhase.SUCCEEDED)))
    after = await now()
    assert after.record == before.record
    assert (after.record.context_id, after.reclaim_archived) == (CONTEXT, False)
    assert after.position > before.position

    await store.step(lambda tx: tx.put(ContextReclaimArchive()))
    assert (await now()).reclaim_archived
    await store.log.close()
