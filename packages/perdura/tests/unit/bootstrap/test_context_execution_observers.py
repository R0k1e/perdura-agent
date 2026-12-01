"""A Context's observer and execution scopes share transactional acquisition."""

from dataclasses import dataclass

import pytest
from perdura.bootstrap.context_execution_observers import ContextExecutionObservers
from perdura.primitive.identities import ContextId


@dataclass
class Scope:
    live: bool = False
    fail_start: bool = False
    fail_stop: bool = False

    async def start(self, context_id: ContextId) -> None:
        self.live = True
        if self.fail_start:
            raise ValueError("Execution failed during acquisition")

    async def stop(self, context_id: ContextId) -> None:
        self.live = False
        if self.fail_stop:
            raise OSError("Execution cleanup failed")


async def test_partial_execution_start_releases_both_actual_scopes() -> None:
    observers, execution = Scope(), Scope(fail_start=True)
    services = ContextExecutionObservers(
        observers, execution, cleanup_timeout_seconds=1
    )
    with pytest.raises(ValueError, match="during acquisition"):
        await services.start(ContextId("owner"))
    assert (observers.live, execution.live) == (False, False)


async def test_execution_cleanup_failure_still_stops_source_observers() -> None:
    observers, execution = Scope(), Scope(fail_stop=True)
    services = ContextExecutionObservers(
        observers, execution, cleanup_timeout_seconds=1
    )
    await services.start(ContextId("owner"))
    with pytest.raises(OSError, match="cleanup failed"):
        await services.stop(ContextId("owner"))
    assert (observers.live, execution.live) == (False, False)
