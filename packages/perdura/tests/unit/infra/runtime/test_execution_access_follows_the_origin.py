"""Execution access follows the live call that asks for it.

The real access owner decides, on the rows of a Context whose code ran by the
Host's own Commands. Preparation may precede the effect barrier; a provider
command may not.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from helpers.context_store import CONTEXT
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.kernel.context.code_run_state import CodeRunClaim
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import MessageId, OccurredAt, OperationId, RunId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]


class _OpenContexts:
    async def require_context_access_held(self, context_id: object) -> None:
        return None


@asynccontextmanager
async def _calling(
    tmp_path: Path, phase: OperationPhase
) -> AsyncIterator[tuple[LivedContext, CodeRunClaim, NativeOperationRecord]]:
    """Running code whose call has reached `phase`."""

    context = await open_lived_context(tmp_path / "domain.db")
    claim = await context.runs("code")
    call = await context.calls(claim, "communication.channel.send", {}, phase=phase)
    try:
        yield context, claim, call
    finally:
        await context.close()


def _caller(call: NativeOperationRecord) -> ContextCaller:
    return ContextCaller(
        context_id=CONTEXT, run_id=None, operation_id=call.operation_id
    )


def _access(
    context: LivedContext, root: Path, coordinator: ContextAdmissionCoordinator
) -> LocalContextExecutionAccess:
    return LocalContextExecutionAccess(
        contexts=context,
        commands=MagicMock(),
        configurations=_OpenContexts(),
        coordinator=coordinator,
        deadline=LocalDeadline.idle_only,
        instance_root=root,
    )


async def test_a_provider_command_waits_for_the_effect_barrier(tmp_path: Path) -> None:
    async with _calling(tmp_path, OperationPhase.REQUEST_COMMITTED) as opened:
        context, _claim, call = opened
        coordinator = ContextAdmissionCoordinator()
        access = _access(context, tmp_path, coordinator)
        async with coordinator.hold():
            prepared = await access.preparation_state(_caller(call))
            assert prepared == await context.now()
            with pytest.raises(ContextAccessDenied):
                await access.snapshot(_caller(call))


async def test_a_call_that_executes_reaches_its_provider(tmp_path: Path) -> None:
    async with _calling(tmp_path, OperationPhase.EXECUTING) as (context, _claim, call):
        coordinator = ContextAdmissionCoordinator()
        access = _access(context, tmp_path, coordinator)
        async with coordinator.hold():
            assert await access.snapshot(_caller(call)) == await context.now()


async def _settles(
    context: LivedContext, claim: CodeRunClaim, call: NativeOperationRecord
) -> None:
    settled = call.model_copy(
        update={
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.FAILED,
            "terminal_message_id": MessageId("call-ended"),
            "terminal_at": OccurredAt(11),
        }
    )
    await context.store.step(lambda tx: tx.put(settled))


async def _code_ends(
    context: LivedContext, claim: CodeRunClaim, call: NativeOperationRecord
) -> None:
    await _settles(context, claim, call)
    await context.ends(claim)


async def _instructions_change(
    context: LivedContext, claim: CodeRunClaim, call: NativeOperationRecord
) -> None:
    await context.is_told("Do something else instead.")


async def _closes(
    context: LivedContext, claim: CodeRunClaim, call: NativeOperationRecord
) -> None:
    await context.store.step(
        lambda tx: tx.put(
            tx.context.model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
        )
    )


@pytest.mark.parametrize(
    "happens", [_settles, _code_ends, _instructions_change, _closes]
)
async def test_code_without_a_live_source_reaches_nothing(
    tmp_path: Path,
    happens: Callable[
        [LivedContext, CodeRunClaim, NativeOperationRecord], Awaitable[None]
    ],
) -> None:
    async with _calling(tmp_path, OperationPhase.EXECUTING) as (context, claim, call):
        await happens(context, claim, call)
        coordinator = ContextAdmissionCoordinator()
        access = _access(context, tmp_path, coordinator)
        async with coordinator.hold():
            with pytest.raises(ContextAccessDenied):
                await access.snapshot(_caller(call))
            with pytest.raises(ContextAccessDenied):
                await access.preparation_state(_caller(call))


async def test_a_caller_is_only_the_code_that_made_the_call(tmp_path: Path) -> None:
    """Neither another call nor a Run of a released build passes for the code."""

    async with _calling(tmp_path, OperationPhase.EXECUTING) as (context, _claim, call):
        coordinator = ContextAdmissionCoordinator()
        access = _access(context, tmp_path, coordinator)
        for another in (
            {"run_id": RunId("run")},
            {"operation_id": OperationId("another")},
        ):
            async with coordinator.hold():
                with pytest.raises(ContextAccessDenied):
                    await access.snapshot(_caller(call).model_copy(update=another))
