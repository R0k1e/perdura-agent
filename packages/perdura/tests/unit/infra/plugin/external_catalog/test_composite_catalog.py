from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.external import (
    PluginExternalCandidateId,
    PluginExternalCandidateKind,
    PluginExternalCandidateStatus,
    PluginExternalSource,
    PluginExternalSourceStatusView,
)
from perdura.app.plugin.external import (
    ExternalPluginCandidate,
    ExternalPluginCatalogSnapshot,
)
from perdura.infra.plugin.external_catalog.composite import (
    CompositeExternalPluginCatalog,
)
from perdura.primitive.identities import PluginContentDigest, PluginName, PluginVersion


def _candidate(source: PluginExternalSource, name: str) -> ExternalPluginCandidate:
    return ExternalPluginCandidate(
        candidate_id=PluginExternalCandidateId(f"{source.value}:{name}"),
        source=source,
        kind=PluginExternalCandidateKind.INSTALLED,
        root=Path(f"/tmp/{name}"),
        name=PluginName(name),
        version=PluginVersion("1.0.0"),
        description="sample",
        content_digest=PluginContentDigest("a" * 64),
        revision="r" * 8,
        enabled=True,
        status=PluginExternalCandidateStatus.READY,
    )


class _SearchOnlySource:
    """Every candidate it reports is read at search."""

    async def materialize(
        self, candidate: ExternalPluginCandidate
    ) -> ExternalPluginCandidate:
        raise AssertionError(f"unexpected materialize: {candidate.name}")


class _HealthySource(_SearchOnlySource):
    def __init__(self, source: PluginExternalSource, name: str) -> None:
        self._source = source
        self._name = name

    @property
    def owned_sources(self) -> frozenset[PluginExternalSource]:
        return frozenset({self._source})

    async def search(
        self, *, query: str | None, deadline: LocalDeadline
    ) -> ExternalPluginCatalogSnapshot:
        del query, deadline
        return ExternalPluginCatalogSnapshot(
            sources=(
                PluginExternalSourceStatusView(
                    source=self._source, available=True, installed_count=1
                ),
            ),
            candidates=(_candidate(self._source, self._name),),
        )


class _RaisingSource(_SearchOnlySource):
    @property
    def owned_sources(self) -> frozenset[PluginExternalSource]:
        return frozenset({PluginExternalSource.CODEX})

    async def search(
        self, *, query: str | None, deadline: LocalDeadline
    ) -> ExternalPluginCatalogSnapshot:
        del query, deadline
        raise RuntimeError("codex CLI is unreachable")


class _HangingSource(_SearchOnlySource):
    @property
    def owned_sources(self) -> frozenset[PluginExternalSource]:
        return frozenset({PluginExternalSource.CLAUDE_CODE})

    async def search(
        self, *, query: str | None, deadline: LocalDeadline
    ) -> ExternalPluginCatalogSnapshot:
        del query, deadline
        await anyio.sleep_forever()
        raise AssertionError("unreachable")


@pytest.mark.anyio
async def test_a_failed_source_never_blanks_out_a_healthy_source() -> None:
    catalog = CompositeExternalPluginCatalog(
        (
            _HealthySource(PluginExternalSource.CLAUDE_CODE, "claude-sample"),
            _RaisingSource(),
        )
    )

    result = await catalog.search()

    assert {candidate.name for candidate in result.candidates} == {"claude-sample"}
    health_by_source = {status.source: status for status in result.sources}
    assert health_by_source[PluginExternalSource.CLAUDE_CODE].available is True
    assert health_by_source[PluginExternalSource.CODEX].available is False


@pytest.mark.anyio
async def test_a_hanging_source_is_bounded_by_its_own_deadline() -> None:
    catalog = CompositeExternalPluginCatalog(
        (
            _HealthySource(PluginExternalSource.CODEX, "codex-sample"),
            _HangingSource(),
        ),
        source_timeout_seconds=0.05,
    )

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        result = await catalog.search()

    assert {candidate.name for candidate in result.candidates} == {"codex-sample"}
    health_by_source = {status.source: status for status in result.sources}
    assert health_by_source[PluginExternalSource.CLAUDE_CODE].available is False
    assert "deadline" in (
        health_by_source[PluginExternalSource.CLAUDE_CODE].message or ""
    )


class _UnavailableSource(_SearchOnlySource):
    """A configured source that always reports its owned source unavailable."""

    def __init__(self, source: PluginExternalSource, *, message: str) -> None:
        self._source = source
        self._message = message

    @property
    def owned_sources(self) -> frozenset[PluginExternalSource]:
        return frozenset({self._source})

    async def search(
        self, *, query: str | None, deadline: LocalDeadline
    ) -> ExternalPluginCatalogSnapshot:
        del query, deadline
        return ExternalPluginCatalogSnapshot(
            sources=(
                PluginExternalSourceStatusView(
                    source=self._source,
                    available=False,
                    installed_count=0,
                    message=self._message,
                ),
            ),
            candidates=(),
        )


@pytest.mark.anyio
async def test_two_adapters_owning_the_same_source_merge_into_one_health_view() -> None:
    """Two adapters may legitimately own the same `PluginExternalSource`.

    `InstalledCliCatalogSource` and `GithubMarketplaceCatalogSource` both own
    CODEX/CLAUDE_CODE. The composite must not return two raw status views for
    one source (the Dashboard keys its per-source row by `source`, so a
    second raw entry silently replaces the first instead of being shown
    beside it) and must not drop either adapter's information merging them.
    """

    catalog = CompositeExternalPluginCatalog(
        (
            _HealthySource(PluginExternalSource.CODEX, "installed-codex"),
            _UnavailableSource(
                PluginExternalSource.CODEX, message="marketplace fetch failed"
            ),
        )
    )

    result = await catalog.search()

    codex_views = [
        status
        for status in result.sources
        if status.source is PluginExternalSource.CODEX
    ]
    assert len(codex_views) == 1
    merged = codex_views[0]
    # One adapter succeeded, so the merged source is available even though
    # the other adapter's message is preserved rather than dropped.
    assert merged.available is True
    assert merged.installed_count == 1
    assert {candidate.name for candidate in result.candidates} == {"installed-codex"}


@pytest.mark.anyio
async def test_healthy_sources_are_merged_concurrently() -> None:
    catalog = CompositeExternalPluginCatalog(
        (
            _HealthySource(PluginExternalSource.CODEX, "codex-sample"),
            _HealthySource(PluginExternalSource.CLAUDE_CODE, "claude-sample"),
        )
    )

    result = await catalog.search()

    assert {candidate.name for candidate in result.candidates} == {
        "codex-sample",
        "claude-sample",
    }
    assert len(result.sources) == 2
    assert all(status.available for status in result.sources)


class _GatedSource(_SearchOnlySource):
    """Answers only once its gate is released."""

    def __init__(self, source: PluginExternalSource, name: str) -> None:
        self.release = anyio.Event()
        self._healthy = _HealthySource(source, name)
        self._source = source

    @property
    def owned_sources(self) -> frozenset[PluginExternalSource]:
        return frozenset({self._source})

    async def search(
        self, *, query: str | None, deadline: LocalDeadline
    ) -> ExternalPluginCatalogSnapshot:
        await self.release.wait()
        return await self._healthy.search(query=query, deadline=deadline)


@pytest.mark.anyio
async def test_a_partial_search_marks_an_unfinished_source_pending() -> None:
    gated = _GatedSource(PluginExternalSource.CODEX, "installed-codex")
    catalog = CompositeExternalPluginCatalog(
        (
            gated,
            _HealthySource(PluginExternalSource.CODEX, "marketplace-codex"),
            _HealthySource(PluginExternalSource.CLAUDE_CODE, "claude-sample"),
        ),
        partial_budget_seconds=0.05,
    )

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        partial = await catalog.search(partial=True)

    assert {candidate.name for candidate in partial.candidates} == {
        "marketplace-codex",
        "claude-sample",
    }
    health_by_source = {status.source: status for status in partial.sources}
    assert health_by_source[PluginExternalSource.CODEX].pending is True
    assert health_by_source[PluginExternalSource.CODEX].available is True
    assert health_by_source[PluginExternalSource.CLAUDE_CODE].pending is False

    gated.release.set()
    complete = await catalog.search()

    assert not any(status.pending for status in complete.sources)
    assert {candidate.name for candidate in complete.candidates} == {
        "installed-codex",
        "marketplace-codex",
        "claude-sample",
    }
