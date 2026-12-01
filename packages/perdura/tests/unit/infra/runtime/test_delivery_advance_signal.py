"""Behavior contract for body-free delivery observer notifications."""

from __future__ import annotations

import pytest
from perdura.infra.runtime.delivery_observer import (
    DeliveryAdvanceSignal,
    DeliveryObserverRuntime,
)
from perdura.primitive.identities import ContextId, LogPosition
from returns.result import Failure


class _Executor:
    def __init__(self) -> None:
        self.contexts: list[ContextId] = []

    async def catch_up(self, context_id: ContextId) -> None:
        self.contexts.append(context_id)


@pytest.mark.anyio
async def test_startup_catches_up_without_prior_notification() -> None:
    executor = _Executor()
    signal = DeliveryAdvanceSignal()
    runtime = DeliveryObserverRuntime(
        context_id=ContextId("context-1"),
        signal=signal,
        executor=executor,
    )

    await runtime.startup()
    await signal.aclose()

    assert executor.contexts == [ContextId("context-1")]


@pytest.mark.anyio
async def test_duplicate_notifications_coalesce_and_trigger_authoritative_catch_up() -> (
    None
):
    executor = _Executor()
    signal = DeliveryAdvanceSignal()
    runtime = DeliveryObserverRuntime(
        context_id=ContextId("context-1"),
        signal=signal,
        executor=executor,
    )

    signal.publish(LogPosition(1))
    signal.publish(LogPosition(2))
    await runtime.process_next()
    await signal.aclose()

    assert executor.contexts == [ContextId("context-1")]


@pytest.mark.anyio
async def test_duplicate_notifications_coalesce_to_the_first_wake_hint() -> None:
    signal = DeliveryAdvanceSignal()

    assert not isinstance(signal.publish(LogPosition(2)), Failure)
    assert not isinstance(signal.publish(LogPosition(5)), Failure)
    assert await signal.receive() == LogPosition(2)

    await signal.aclose()


@pytest.mark.anyio
async def test_publish_after_close_reports_typed_failure() -> None:
    signal = DeliveryAdvanceSignal()
    await signal.aclose()

    result = signal.publish(LogPosition(1))

    assert isinstance(result, Failure)
    assert result.failure().through_position == LogPosition(1)
