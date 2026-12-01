"""A Playwright call that never answers still returns when its timeout elapses."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from types import SimpleNamespace

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.plugins.builtin.browser import locator_replay
from perdura.plugins.builtin.browser.locator_replay import await_driver_result


@pytest.mark.asyncio
async def test_a_driver_that_never_answers_stops_one_second_after_its_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()
    granted_seconds: list[float] = []
    timer: asyncio.Timeout | None = None

    async def controlled_wait_for(call: Awaitable[object], *, timeout: float) -> object:
        nonlocal timer
        granted_seconds.append(timeout)
        async with asyncio.timeout(timeout) as scope:
            timer = scope
            return await call

    monkeypatch.setattr(
        locator_replay,
        "asyncio",
        SimpleNamespace(**{**vars(asyncio), "wait_for": controlled_wait_for}),
    )

    async def never_answers() -> object:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        return None

    operation = asyncio.create_task(await_driver_result(never_answers(), 50))
    try:
        await asyncio.wait_for(
            started.wait(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert granted_seconds == [pytest.approx(1.05)]
        assert timer is not None
        timer.reschedule(asyncio.get_running_loop().time())
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            with pytest.raises(TimeoutError):
                await operation
        assert cancelled.is_set()
    finally:
        operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)
