"""Measure Dashboard search over two disposable, dated instances, paired.

Both instances hold the same 30 workspaces; one records 12 Steps per
workspace and the other 240. Each sample searches both, alternating which goes
first, so machine load falls on the pair rather than on one side.

From the repository root, run:
PYTHONPATH=.:packages/perdura/tests mise exec -- uv run --no-sync python \
    tools/perdura_development/scripts/benchmarks/profile_dashboard_search.py
"""

import asyncio
import json
from contextlib import AsyncExitStack
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import cast

from helpers.dated_receipt_history import PERSONAL, WORKSPACES, InstanceReads, seed
from helpers.long_context_reads import call_context
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.dashboard_search import DashboardSearchUseCases
from perdura.app.dashboard_search_sources import DashboardSearchSources
from perdura.app.file_use_cases import FileRuntime, FileUseCases
from perdura.app.receipt_work_history import ReceiptWorkHistory
from perdura.infra.persistence.fs.backend_files import LocalBackendFileAccess
from perdura.kernel.context.filesystem import ContextFilesystemRoots
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextHistoryNotLoaded, ContextState
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.primitive.identities import ContextId, OccurredAt, RunId
from returns.result import Success

SAMPLES = 21
# Work item titles and file names match the first; messages match the second.
QUERIES = ("day", "note")


class CurrentOnly:
    """The generated instance read the way search reads it: current state only."""

    def __init__(self, reads: InstanceReads, files: Path) -> None:
        self.reads = reads
        self.files = files
        for owner in WORKSPACES:
            workspace = files / owner / "workspace"
            workspace.mkdir(parents=True)
            for index in range(20):
                (workspace / f"day-{index}-notes.md").write_text("notes")
        (files / PERSONAL / "workspace").mkdir(parents=True)

    async def directory(self, call: BoundaryCallContext) -> ContextDirectory:
        return await self.reads.directory(call)

    async def current(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        return await self.reads.current(call_context(), context_id)

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        # A current view that holds only some Messages falls back here.
        return await self.reads.snapshot(call_context(), context_id)

    async def read_receipt_work(
        self, call: BoundaryCallContext, state: ContextState
    ) -> ReceiptWorkHistory | None:
        # The generated instance keeps no store for Personal.
        if state.record.context_id not in self.reads.logs:
            return ReceiptWorkHistory()
        return await self.reads.read_receipt_work(call_context(), state)

    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None:
        # Every generated Context opens, so search never asks for a title.
        return (await self.current(call, context_id)).record.title

    async def configuration_for(
        self, state: ContextState, run_id: RunId | None = None
    ) -> ResolvedContext:
        nodes = (self.reads.states[PERSONAL].record, state.record)
        return resolve_context(
            ContextLineage(
                nodes=nodes[1:] if state.record.context_id == PERSONAL else nodes
            )
        )

    def filesystem_roots(
        self, context_id: ContextId, run_id: RunId | None = None
    ) -> ContextFilesystemRoots:
        return ContextFilesystemRoots(
            workspace=self.files / context_id / "workspace",
            shared=self.files / context_id / "agent",
            workspace_namespace=FilesystemNamespace.HOST,
        )

    def search(self) -> DashboardSearchUseCases:
        files = FileUseCases(
            runtime=cast(FileRuntime, self),
            clock=lambda: OccurredAt(0),
            backend_files=LocalBackendFileAccess(instance_dir=self.files / "instance"),
        )
        return DashboardSearchUseCases(DashboardSearchSources(self, files=files))


async def main() -> None:
    with TemporaryDirectory(prefix="perdura-dashboard-search-") as root:
        async with AsyncExitStack() as stack:
            instances = {}
            for steps_per_run in (3, 60):
                base = Path(root) / str(steps_per_run)
                reads = await seed(base / "stores", stack, steps_per_run)
                instances[steps_per_run * 4] = CurrentOnly(reads, base / "files")
            searches = {steps: item.search() for steps, item in instances.items()}
            for query in QUERIES:
                await measure(searches, query)


async def measure(searches: dict[int, DashboardSearchUseCases], query: str) -> None:
    samples: dict[int, list[float]] = {steps: [] for steps in searches}
    counts = {}
    for index in range(SAMPLES):
        order = sorted(searches, reverse=index % 2 == 1)
        for steps in order:
            start = perf_counter()
            try:
                result = await searches[steps].search(call_context(), query)
            except ContextHistoryNotLoaded as error:
                raise SystemExit(f"search read history: {error}") from error
            samples[steps].append((perf_counter() - start) * 1000)
            if not isinstance(result, Success):
                raise SystemExit(f"search failed: {result.failure()}")
            view = result.unwrap()
            counts[steps] = {
                "workspaces": len(view.workspaces),
                "work_items": len(view.work_items),
                "messages": len(view.messages),
                "files": len(view.files),
            }
    ratios = [
        large / small for small, large in zip(samples[12], samples[240], strict=True)
    ]
    for steps, values in samples.items():
        print(
            json.dumps(
                {
                    "query": query,
                    "steps_per_workspace": steps,
                    "workspaces": len(WORKSPACES),
                    "median_ms": round(median(values), 2),
                    "min_ms": round(min(values), 2),
                    "max_ms": round(max(values), 2),
                    "results": counts[steps],
                }
            ),
            flush=True,
        )
    print(
        json.dumps(
            {"query": query, "paired_median_ratio_240_to_12": round(median(ratios), 3)}
        ),
        flush=True,
    )


if __name__ == "__main__":
    asyncio.run(main())
