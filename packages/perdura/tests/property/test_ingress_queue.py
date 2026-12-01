"""Property tests for gateway ingress queue execution (runtime hardening W5).

`enqueue_with_policy` is the single authority every bounded external-ingress
queue (Feishu, email, MCP driver, isolated-connection host bridge,
REST/webhook mixin) funnels through, so testing it directly covers the
bound + backpressure-policy contract for every adapter kind without
reimplementing per-adapter mocks (spec §"per-adapter documented backpressure
policy").
"""

from __future__ import annotations

import asyncio

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from hypothesis import given, settings
from hypothesis import strategies as st
from perdura.abi.plugin.gateway import QueueBackpressurePolicy
from perdura.plugins.gateway.common.ingress_queue import (
    IngressQueueFullError,
    enqueue_with_policy,
)

_STALL_OBSERVATION_TURNS = 100


@settings(max_examples=50)
@given(
    maxsize=st.integers(min_value=1, max_value=16),
    extra=st.integers(min_value=0, max_value=8),
)
async def test_shed_with_error_never_exceeds_maxsize_and_never_silently_drops(
    maxsize: int, extra: int
) -> None:
    """SHED_WITH_ERROR: the queue never holds more than `maxsize` items, and
    every rejected item raises — it is never silently discarded."""
    queue: asyncio.Queue[int] = asyncio.Queue(maxsize=maxsize)
    accepted = 0
    rejected = 0
    for item in range(maxsize + extra):
        try:
            await enqueue_with_policy(
                queue,
                item,
                policy=QueueBackpressurePolicy.SHED_WITH_ERROR,
                adapter="test",
            )
            accepted += 1
        except IngressQueueFullError:
            rejected += 1

    assert queue.qsize() <= maxsize
    assert accepted == min(maxsize, maxsize + extra)
    assert accepted + rejected == maxsize + extra
    # every accepted item is actually present, in FIFO order, up to maxsize
    drained = [queue.get_nowait() for _ in range(queue.qsize())]
    assert drained == list(range(len(drained)))


@settings(max_examples=25)
@given(
    maxsize=st.integers(min_value=1, max_value=4),
    n_items=st.integers(min_value=1, max_value=12),
)
async def test_block_policy_never_drops_and_never_raises(
    maxsize: int, n_items: int
) -> None:
    """BLOCK: every item is eventually enqueued — producer waits, nothing is
    ever rejected or lost, even when items outnumber maxsize."""
    queue: asyncio.Queue[int] = asyncio.Queue(maxsize=maxsize)
    delivered: list[int] = []

    async def _consumer() -> None:
        for _ in range(n_items):
            delivered.append(await queue.get())

    consumer_task = asyncio.create_task(_consumer())
    for item in range(n_items):
        await enqueue_with_policy(
            queue, item, policy=QueueBackpressurePolicy.BLOCK, adapter="test"
        )
    await asyncio.wait_for(consumer_task, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)

    assert delivered == list(range(n_items))


async def test_block_policy_blocks_producer_until_consumer_drains() -> None:
    """A concrete regression case: with maxsize=1 and no consumer, a second
    BLOCK put must not complete until the first item is drained — proving
    backpressure is real, not a silent no-op."""
    queue: asyncio.Queue[int] = asyncio.Queue(maxsize=1)
    await enqueue_with_policy(
        queue, 1, policy=QueueBackpressurePolicy.BLOCK, adapter="test"
    )

    second_put = asyncio.create_task(
        enqueue_with_policy(
            queue, 2, policy=QueueBackpressurePolicy.BLOCK, adapter="test"
        )
    )
    # Scheduler turns, not seconds: a put that does not block completes on its
    # first turn, so one that is still pending after many is waiting for room.
    for _ in range(_STALL_OBSERVATION_TURNS):
        await asyncio.sleep(0)
    assert not second_put.done(), "BLOCK put must stall while the queue is full"
    assert queue.qsize() == 1

    assert queue.get_nowait() == 1
    await asyncio.wait_for(second_put, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    assert queue.get_nowait() == 2


async def test_shed_with_error_message_names_adapter_and_maxsize() -> None:
    """Error messages must carry location + cause context (CLAUDE.md §五)."""
    queue: asyncio.Queue[int] = asyncio.Queue(maxsize=1)
    await enqueue_with_policy(
        queue, 1, policy=QueueBackpressurePolicy.SHED_WITH_ERROR, adapter="feishu"
    )
    with pytest.raises(IngressQueueFullError) as exc_info:
        await enqueue_with_policy(
            queue, 2, policy=QueueBackpressurePolicy.SHED_WITH_ERROR, adapter="feishu"
        )
    assert "feishu" in str(exc_info.value)
    assert "maxsize=1" in str(exc_info.value)
