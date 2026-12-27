"""Which resident CodeRun processes close to make room, and never a busy one."""

import anyio
import pytest
from perdura.infra.runtime.code_residency_pool import CodeResidencyPool
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_BOUND_SECONDS = 5.0


async def test_a_full_pool_reclaims_the_process_idle_longest() -> None:
    pool = CodeResidencyPool(2, 0)
    first, second, third = ContextId("first"), ContextId("second"), ContextId("third")
    admitted = anyio.Event()
    async with pool.hold(first), pool.hold(second):
        older = pool.idle(first, None)
        newer = pool.idle(second, None)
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
    pool = CodeResidencyPool(1, 0)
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
            reclaim = pool.idle(busy, None)
            assert reclaim.is_set()
            pool.busy(busy)
            group.cancel_scope.cancel()


async def test_resting_processes_share_a_limit_on_memory() -> None:
    pool = CodeResidencyPool(3, 100)
    first, second, third = ContextId("first"), ContextId("second"), ContextId("third")
    async with pool.hold(first), pool.hold(second), pool.hold(third):
        oldest = pool.idle(first, 40)
        # One between two CodeRuns has its place and counts for nothing here.
        placed = pool.idle(third, None)
        newer = pool.idle(second, 60)
        assert not oldest.is_set()
        # The same process seen again is counted once.
        newer = pool.idle(second, 61)
        assert oldest.is_set()
        assert not newer.is_set() and not placed.is_set()


async def test_one_process_above_the_limit_does_not_rest() -> None:
    pool = CodeResidencyPool(1, 100)
    owner = ContextId("owner")
    async with pool.hold(owner):
        assert pool.idle(owner, 101).is_set()


async def test_a_resting_process_leaves_its_place_and_takes_one_to_run() -> None:
    pool = CodeResidencyPool(1, 100)
    resting, working = ContextId("resting"), ContextId("working")
    async with pool.hold(resting):
        reclaim = pool.idle(resting, 10)
        with anyio.fail_after(_BOUND_SECONDS):
            async with pool.hold(working):
                assert not reclaim.is_set()
                async with anyio.create_task_group() as group:
                    runs = anyio.Event()

                    async def run() -> None:
                        await pool.run(resting)
                        runs.set()

                    group.start_soon(run)
                    await anyio.wait_all_tasks_blocked()
                    assert not runs.is_set()
                    # The other one is between two CodeRuns and makes room.
                    assert pool.idle(working, None).is_set()
                    group.cancel_scope.cancel()
            await pool.run(resting)


async def test_a_context_has_a_process_from_its_place_to_its_end() -> None:
    pool = CodeResidencyPool(1, 100)
    owner = ContextId("owner")
    assert not pool.holds(owner)
    async with pool.hold(owner):
        assert pool.holds(owner)
        pool.idle(owner, 10)
        # At rest, it still keeps its names.
        assert pool.holds(owner)
        assert not pool.holds(ContextId("other"))
    assert not pool.holds(owner)


async def test_a_process_that_left_its_place_is_not_asked_to_make_room() -> None:
    pool = CodeResidencyPool(1, 100)
    left, between, new = ContextId("left"), ContextId("between"), ContextId("new")
    async with pool.hold(left):
        pool.leave(left)
        # Its code was ended before it had a place again.
        without = pool.idle(left, None)
        async with pool.hold(between):
            placed = pool.idle(between, None)
            async with anyio.create_task_group() as group:
                group.start_soon(pool.run, new)
                await anyio.wait_all_tasks_blocked()
                # Closing it would make no room.
                assert placed.is_set() and not without.is_set()
                group.cancel_scope.cancel()


async def test_returning_and_new_code_wait_in_one_queue() -> None:
    pool = CodeResidencyPool(1, 100)
    working = ContextId("working")
    asked = [ContextId(name) for name in ("new", "returning", "newer")]
    placed: list[ContextId] = []

    async def run(owner: ContextId) -> None:
        await pool.run(owner)
        placed.append(owner)
        pool.leave(owner)

    async with pool.hold(asked[1]):
        pool.leave(asked[1])
        async with pool.hold(working), anyio.create_task_group() as group:
            for owner in asked:
                group.start_soon(run, owner)
                await anyio.wait_all_tasks_blocked()
            assert placed == []
            pool.leave(working)
    assert placed == asked
