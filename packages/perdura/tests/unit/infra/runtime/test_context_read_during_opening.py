"""A read that meets a Context being opened waits for the opening, and only then."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace

import anyio
import pytest
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_OWNER = ContextId("opening")


class _Harness:
    def __init__(self, phase: ContextProvisioningPhase) -> None:
        self.coordinator = ContextAdmissionCoordinator()
        self.phase = phase
        self.reads = LocalOperatorContextReads(
            instance=SimpleNamespace(
                control_plane_fault=None,
                state=SimpleNamespace(contexts=self),
            ),
            contexts=self,
            configurations=SimpleNamespace(admission_settled=self.coordinator.settled),
            bindings=SimpleNamespace(),
        )

    def entry(self, _context_id: ContextId) -> SimpleNamespace:
        return SimpleNamespace(phase=self.phase)

    def require_available(self, _context_id: ContextId) -> None:
        """No owner failed here."""

    async def read(
        self, context_id: ContextId, question: Callable[[object], str]
    ) -> str:
        if self.phase is not ContextProvisioningPhase.READY:
            raise ContextRuntimeUnavailableError(context_id)
        return question("rows")

    async def read_into(self, answers: list[str]) -> None:
        answers.append(
            await self.reads.read(SimpleNamespace(), _OWNER, lambda rows: f"of {rows}")
        )


@pytest.fixture(autouse=True)
def _operator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        LocalOperatorContextReads,
        "authorize_operator_call",
        staticmethod(lambda call: None),
    )


async def test_a_read_during_opening_answers_once_the_opening_is_done() -> None:
    harness = _Harness(ContextProvisioningPhase.INTENT)
    answers: list[str] = []
    async with anyio.create_task_group() as group:
        async with harness.coordinator.hold():
            group.start_soon(harness.read_into, answers)
            await anyio.wait_all_tasks_blocked()
            assert answers == []
            harness.phase = ContextProvisioningPhase.READY
    assert answers == ["of rows"]


async def _finishes_without_blocking(work: Callable[[], Awaitable[None]]) -> bool:
    """Whether `work` ended before it ever had to wait on anything."""
    finished = anyio.Event()

    async def run() -> None:
        await work()
        finished.set()

    async with anyio.create_task_group() as group:
        group.start_soon(run)
        await anyio.wait_all_tasks_blocked()
        ended = finished.is_set()
        group.cancel_scope.cancel()
    return ended


async def test_an_intent_nobody_is_opening_is_refused_without_waiting() -> None:
    harness = _Harness(ContextProvisioningPhase.INTENT)

    async def read() -> None:
        with pytest.raises(ContextRuntimeUnavailableError):
            await harness.read_into([])

    assert await _finishes_without_blocking(read)


async def test_a_stalled_opening_still_ends_in_the_owners_refusal() -> None:
    harness = _Harness(ContextProvisioningPhase.INTENT)

    async def read_while_opening() -> None:
        async with harness.coordinator.hold():
            with pytest.raises(ContextRuntimeUnavailableError):
                await harness.read_into([])

    assert await _finishes_without_blocking(read_while_opening)


async def test_a_read_inside_the_admission_hold_does_not_wait_on_itself() -> None:
    harness = _Harness(ContextProvisioningPhase.INTENT)

    async def read_inside_hold() -> None:
        async with harness.coordinator.hold():
            with pytest.raises(ContextRuntimeUnavailableError):
                await harness.read_into([])

    assert await _finishes_without_blocking(read_inside_hold)


async def test_a_ready_read_does_not_wait_on_admission() -> None:
    harness = _Harness(ContextProvisioningPhase.READY)
    answers: list[str] = []
    async with harness.coordinator.hold():
        async with anyio.create_task_group() as group:
            group.start_soon(harness.read_into, answers)
    assert answers == ["of rows"]
