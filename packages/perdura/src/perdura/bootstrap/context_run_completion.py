"""Release ended retired Runs' leases before telling what they delivered."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunRecord
from perdura.primitive.identities import RunId


@dataclass(frozen=True)
class CompleteRetiredRuns:
    """Settlement releases each Run's drivers; the Context environment stays."""

    configurations: ContextRuntimeQueries
    complete: Callable[[RunRecord], Awaitable[None]]

    async def __call__(self, state: ContextState, ended: frozenset[RunId]) -> None:
        for run_id in sorted(ended):
            run = run_by_id(state, run_id)
            if run.phase not in SETTLED_RUN_PHASES:
                raise ValueError("Only a settled Run can be completed")
            if state.code_runs.admission_for_legacy_run(run_id) is None:
                await self.configurations.release_run(run)
                await self.complete(run)
