"""Release an ended Run's native leases before delivering its committed outcome."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunRecord


@dataclass(frozen=True)
class CompleteContextRun:
    """Settlement releases the Run's drivers; the Context environment stays."""

    configurations: ContextRuntimeQueries
    complete: Callable[[RunRecord], Awaitable[None]]

    async def __call__(self, run: RunRecord) -> None:
        if run.phase not in SETTLED_RUN_PHASES:
            raise ValueError("Only a settled Run can release its runtime leases")
        await self.configurations.release_run(run)
        await self.complete(run)
