"""Concurrent bounded fan-out over every configured external Plugin source.

One source timing out or raising must never blank out candidates a healthy
source already returned.
Each source's own coroutine is isolated behind its own bounded `anyio`
cancel scope so its failure becomes an `unavailable` health entry instead of
cancelling its siblings or losing their results.

Two configured adapters may legitimately declare the same `owned_sources`
member (for example `InstalledCliCatalogSource` and
`GithubMarketplaceCatalogSource` both own `PluginExternalSource.CODEX`).
`PluginExternalSourceStatusView.source` is the Dashboard's per-source render
key, so returning two raw status views for the same source is not harmless
duplication: the second one silently replaces the first in the client's keyed
list instead of being shown beside it. `search` therefore merges every
adapter's status views by `source` into exactly one view per
`PluginExternalSource` before returning -- available if any contributing
adapter is available, counts summed, and messages concatenated -- so no
adapter's health is silently dropped or blindly overwritten.

A partial search bounds the whole fan-out by a short budget: an adapter still
running when it expires is cancelled and its sources are reported `pending`,
so the caller can show what finished and ask again for the complete result.
"""

from __future__ import annotations

import math
import time
from contextlib import ExitStack
from dataclasses import dataclass

import anyio
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.external import (
    PluginExternalCandidateId,
    PluginExternalSource,
    PluginExternalSourceStatusView,
)
from perdura.app.plugin.external import (
    ExternalPluginCandidate,
    ExternalPluginCatalogSnapshot,
    ExternalPluginPackagePlan,
    ExternalPluginSearchPlan,
)
from perdura.infra.plugin.external_catalog.candidate_signing import (
    SignedExternalPluginCandidateIdentity,
)
from perdura.infra.plugin.external_catalog.preparation import (
    AcquisitionOwner,
    PreparedSourceSearch,
    validated_query,
)
from perdura.infra.plugin.external_catalog.source import ExternalPluginCatalogSource

_DEFAULT_SOURCE_TIMEOUT_SECONDS = 15.0
_DEFAULT_PARTIAL_BUDGET_SECONDS = 1.0
_DIAGNOSTIC_EXCERPT_LENGTH = 240


@dataclass(frozen=True)
class LiveExternalCandidate:
    """One candidate of a complete live search and the adapter that found it."""

    candidate: ExternalPluginCandidate
    adapter: ExternalPluginCatalogSource


class CompositeExternalPluginCatalog:
    """Fan out to every configured source concurrently and merge partial results."""

    def __init__(
        self,
        sources: tuple[ExternalPluginCatalogSource, ...],
        *,
        source_timeout_seconds: float = _DEFAULT_SOURCE_TIMEOUT_SECONDS,
        partial_budget_seconds: float = _DEFAULT_PARTIAL_BUDGET_SECONDS,
    ) -> None:
        self._sources = sources
        self._source_timeout_seconds = source_timeout_seconds
        self._partial_budget_seconds = partial_budget_seconds

    async def prepare_agent_search(
        self,
        *,
        ctx: StepKernelCtx,
        query: str | None,
        source: PluginExternalSource | None,
    ) -> ExternalPluginSearchPlan:
        selected_query = validated_query(query)
        with ExitStack() as cleanup:
            plans = []
            for adapter in self._sources:
                if source is not None and source not in adapter.owned_sources:
                    continue
                plan = await adapter.prepare_agent_search(
                    ctx=ctx, query=selected_query, source=source
                )
                cleanup.callback(plan.close)
                plans.append(plan)
            frozen_plans = tuple(plans)

            async def search(current: StepKernelCtx) -> ExternalPluginCatalogSnapshot:
                snapshots = [await plan.search(current) for plan in frozen_plans]
                return ExternalPluginCatalogSnapshot(
                    sources=_merge_source_health(
                        [view for snapshot in snapshots for view in snapshot.sources]
                    ),
                    candidates=tuple(
                        candidate
                        for snapshot in snapshots
                        for candidate in snapshot.candidates
                    ),
                )

            return PreparedSourceSearch(
                owner=AcquisitionOwner.from_context(ctx),
                requirements=tuple(
                    dict.fromkeys(
                        requirement
                        for plan in frozen_plans
                        for requirement in plan.requirements
                    )
                ),
                refusal_aliases=tuple(
                    alias for plan in frozen_plans for alias in plan.refusal_aliases
                ),
                execute=search,
                release=cleanup.pop_all().close,
            )

    async def prepare_agent_package(
        self,
        *,
        ctx: StepKernelCtx,
        identity: SignedExternalPluginCandidateIdentity,
        candidate_id: PluginExternalCandidateId,
    ) -> ExternalPluginPackagePlan:
        adapters = tuple(
            adapter
            for adapter in self._sources
            if identity.source in adapter.owned_sources
            and identity.kind in adapter.candidate_kinds
        )
        if len(adapters) != 1:
            raise ValueError(
                "Signed external Plugin candidate has no unique configured source"
            )
        return await adapters[0].prepare_agent_package(
            ctx=ctx, identity=identity, candidate_id=candidate_id
        )

    async def search(
        self,
        *,
        query: str | None = None,
        partial: bool = False,
    ) -> ExternalPluginCatalogSnapshot:
        outcomes = await self._collect(
            query=query,
            budget_seconds=self._partial_budget_seconds if partial else math.inf,
        )
        raw_sources: list[PluginExternalSourceStatusView] = []
        candidates: list[ExternalPluginCandidate] = []
        for source, outcome in outcomes:
            snapshot = _pending_snapshot(source) if outcome is None else outcome
            raw_sources.extend(snapshot.sources)
            candidates.extend(snapshot.candidates)
        return ExternalPluginCatalogSnapshot(
            sources=_merge_source_health(raw_sources),
            candidates=tuple(candidates),
        )

    async def live_candidates(self) -> tuple[LiveExternalCandidate, ...]:
        """Run a complete search and keep each candidate's adapter."""

        outcomes = await self._collect(query=None, budget_seconds=math.inf)
        return tuple(
            LiveExternalCandidate(candidate=candidate, adapter=source)
            for source, outcome in outcomes
            if outcome is not None
            for candidate in outcome.candidates
        )

    async def _collect(
        self,
        *,
        query: str | None,
        budget_seconds: float,
    ) -> tuple[
        tuple[ExternalPluginCatalogSource, ExternalPluginCatalogSnapshot | None], ...
    ]:
        results: dict[int, ExternalPluginCatalogSnapshot] = {}

        async def _run(index: int, source: ExternalPluginCatalogSource) -> None:
            deadline = LocalDeadline(
                monotonic_at=time.monotonic() + self._source_timeout_seconds
            )
            outcome: ExternalPluginCatalogSnapshot | None = None
            with anyio.move_on_after(self._source_timeout_seconds):
                try:
                    outcome = await source.search(query=query, deadline=deadline)
                except Exception as error:
                    # Boundary: one bad source must not blank out candidates
                    # from a healthy one, so the exception is normalized into
                    # unavailable health instead of propagating.
                    outcome = _unavailable_snapshot(
                        source,
                        message=f"External Plugin source failed; reason={_excerpt(str(error))}",
                    )
            if outcome is None:
                # `move_on_after` expired before the adapter returned.
                outcome = _unavailable_snapshot(
                    source,
                    message="External Plugin source search exceeded its bounded deadline.",
                )
            results[index] = outcome

        with anyio.move_on_after(budget_seconds):
            async with anyio.create_task_group() as task_group:
                for index, source in enumerate(self._sources):
                    task_group.start_soon(_run, index, source)
        return tuple(
            (source, results.get(index)) for index, source in enumerate(self._sources)
        )


def _pending_snapshot(
    source: ExternalPluginCatalogSource,
) -> ExternalPluginCatalogSnapshot:
    return ExternalPluginCatalogSnapshot(
        sources=tuple(
            PluginExternalSourceStatusView(
                source=owned_source,
                available=False,
                installed_count=0,
                pending=True,
            )
            for owned_source in sorted(
                source.owned_sources, key=lambda value: value.value
            )
        ),
        candidates=(),
    )


def _unavailable_snapshot(
    source: ExternalPluginCatalogSource,
    *,
    message: str,
) -> ExternalPluginCatalogSnapshot:
    return ExternalPluginCatalogSnapshot(
        sources=tuple(
            PluginExternalSourceStatusView(
                source=owned_source,
                available=False,
                installed_count=0,
                message=message,
            )
            for owned_source in sorted(
                source.owned_sources, key=lambda value: value.value
            )
        ),
        candidates=(),
    )


def _merge_source_health(
    views: list[PluginExternalSourceStatusView],
) -> tuple[PluginExternalSourceStatusView, ...]:
    by_source: dict[PluginExternalSource, list[PluginExternalSourceStatusView]] = {}
    for view in views:
        by_source.setdefault(view.source, []).append(view)
    merged: list[PluginExternalSourceStatusView] = []
    for source in sorted(by_source, key=lambda value: value.value):
        grouped = by_source[source]
        merged.append(
            PluginExternalSourceStatusView(
                source=source,
                available=any(view.available for view in grouped),
                installed_count=sum(view.installed_count for view in grouped),
                message=_join_messages(*(view.message for view in grouped)),
                pending=any(view.pending for view in grouped),
            )
        )
    return tuple(merged)


def _join_messages(*messages: str | None) -> str | None:
    present = tuple(message for message in messages if message is not None)
    if not present:
        return None
    return " ".join(present)


def _excerpt(value: str) -> str:
    return value[:_DIAGNOSTIC_EXCERPT_LENGTH]


__all__ = ["CompositeExternalPluginCatalog", "LiveExternalCandidate"]
