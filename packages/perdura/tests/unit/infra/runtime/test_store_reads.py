"""A store is given up by its readers before it is copied or removed."""

from __future__ import annotations

import threading

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.runtime.store_reads import StoreReads
from perdura.primitive.identities import ContextId

_ONE, _OTHER = ContextId("one"), ContextId("other")


def test_the_end_waits_for_every_read_that_runs() -> None:
    reads = StoreReads()
    ended = threading.Event()

    def end() -> None:
        reads.end(_ONE, within_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        ended.set()

    ending = threading.Thread(target=end)
    with reads.admitted(_ONE):
        with reads.admitted(_ONE), reads.admitted(_OTHER):
            ending.start()
        assert not ended.wait(0.1)
    ending.join(RUNTIME_OBSERVATION_BUDGET_SECONDS)
    assert ended.is_set()


def test_a_read_that_begins_after_the_end_is_refused() -> None:
    reads = StoreReads()
    reads.end(_ONE, within_seconds=0)

    with pytest.raises(ContextRuntimeUnavailableError), reads.admitted(_ONE):
        pytest.fail("the store was opened")
    with reads.admitted(_OTHER):
        pass


def test_a_read_that_does_not_end_is_told() -> None:
    reads = StoreReads()
    with (
        reads.admitted(_ONE),
        pytest.raises(TimeoutError, match="has not ended"),
    ):
        reads.end(_ONE, within_seconds=0.01)
