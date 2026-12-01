from __future__ import annotations

from threading import Event, Thread

import anyio
import pytest
from anyio.streams.memory import MemoryObjectSendStream
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.primitive.identities import LogPosition
from returns.result import Failure, Success


@pytest.mark.anyio
async def test_each_subscriber_receives_a_body_free_advance_hint() -> None:
    hub = LogAdvanceHub(location="test.job")
    first = hub.subscribe()
    second = hub.subscribe()

    result = hub.publish(LogPosition(4))

    assert result == Success(None)
    assert await first.receive() == LogPosition(4)
    assert await second.receive() == LogPosition(4)
    await first.aclose()
    await second.aclose()
    await hub.aclose()


@pytest.mark.anyio
async def test_full_subscription_coalesces_hints_without_blocking_writer() -> None:
    hub = LogAdvanceHub(location="test.job")
    subscription = hub.subscribe()

    assert hub.publish(LogPosition(1)) == Success(None)
    assert hub.publish(LogPosition(2)) == Success(None)

    assert await subscription.receive() == LogPosition(1)
    await subscription.aclose()
    await hub.aclose()


@pytest.mark.anyio
async def test_closing_subscription_removes_it_without_affecting_other_readers() -> (
    None
):
    hub = LogAdvanceHub(location="test.job")
    closed = hub.subscribe()
    active = hub.subscribe()
    await closed.aclose()

    assert hub.publish(LogPosition(7)) == Success(None)
    assert await active.receive() == LogPosition(7)
    await active.aclose()
    await hub.aclose()


@pytest.mark.anyio
async def test_hub_close_ends_subscriptions_and_rejects_late_publish() -> None:
    hub = LogAdvanceHub(location="test.job")
    subscription = hub.subscribe()

    await hub.aclose()

    with pytest.raises(anyio.EndOfStream):
        await subscription.receive()
    result = hub.publish(LogPosition(9))
    assert isinstance(result, Failure)


@pytest.mark.anyio
async def test_publish_does_not_hold_membership_lock_while_sending(monkeypatch) -> None:
    hub = LogAdvanceHub(location="test.locking")
    subscription = hub.subscribe()
    completed = Event()
    joined = []
    original = MemoryObjectSendStream.send_nowait

    def observed_send(sender, position):
        def subscribe():
            joined.append(hub.subscribe())
            completed.set()

        thread = Thread(target=subscribe)
        thread.start()
        try:
            assert completed.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        finally:
            thread.join(timeout=5)
        return original(sender, position)

    monkeypatch.setattr(MemoryObjectSendStream, "send_nowait", observed_send)
    try:
        assert hub.publish(LogPosition(11)) == Success(None)
        assert await subscription.receive() == LogPosition(11)
        assert len(joined) == 1
    finally:
        for reader in joined:
            await reader.aclose()
        await subscription.aclose()
        await hub.aclose()
