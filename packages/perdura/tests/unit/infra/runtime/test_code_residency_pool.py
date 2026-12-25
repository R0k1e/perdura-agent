"""A full pool reclaims the resident CodeRun process idle longest, never a busy one."""

import anyio
import pytest
from perdura.infra.runtime.code_residency_pool import CodeResidencyPool
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_BOUND_SECONDS = 5.0


async def test_a_full_pool_reclaims_the_process_idle_longest() -> None:
    pool = CodeResidencyPool(2)
    first, second, third = ContextId("first"), ContextId("second"), ContextId("third")
    admitted = anyio.Event()
    async with pool.hold(first), pool.hold(second):
        older = pool.idle(first)
        newer = pool.idle(second)
        assert not older.is_set() and not newer.is_set()

        async def admit_third() -> None:
            async with pool.hold(third):
                admitted.set()

        async with anyio.create_task_group() as group:
            group.start_soon(admit_third)
            with anyio.fail_after(_BOUND_SECONDS):
                await older.wait()
            assert not newer.is_set()
            assert not admitted.is_set()
            # The reclaimed process closes: its place goes to the waiter.
            group.cancel_scope.cancel()


async def test_a_busy_process_is_asked_to_close_only_once_idle() -> None:
    pool = CodeResidencyPool(1)
    busy, waiting = ContextId("busy"), ContextId("waiting")
    async with pool.hold(busy):
        async with anyio.create_task_group() as group:

            async def admit() -> None:
                async with pool.hold(waiting):
                    pass

            group.start_soon(admit)
            await anyio.wait_all_tasks_blocked()
            # Running code, it holds its place however long another waits.
            # Once idle while another waits, it is asked at once.
            reclaim = pool.idle(busy)
            assert reclaim.is_set()
            pool.busy(busy)
            group.cancel_scope.cancel()


async def test_a_context_has_a_process_from_its_place_to_its_end() -> None:
    pool = CodeResidencyPool(1)
    owner = ContextId("owner")
    assert not pool.holds(owner)
    async with pool.hold(owner):
        assert pool.holds(owner)
        pool.idle(owner)
        # Idle, it still keeps its names and its shell.
        assert pool.holds(owner)
        assert not pool.holds(ContextId("other"))
    assert not pool.holds(owner)
