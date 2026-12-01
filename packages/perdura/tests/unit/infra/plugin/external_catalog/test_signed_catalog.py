from __future__ import annotations

from pathlib import Path

import anyio
import pytest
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
from perdura.infra.plugin.external_catalog.candidate_signing import (
    SignedExternalPluginCandidateAuthority,
)
from perdura.infra.plugin.external_catalog.catalog import SignedExternalPluginCatalog
from perdura.infra.plugin.external_catalog.composite import (
    CompositeExternalPluginCatalog,
)
from perdura.primitive.identities import PluginContentDigest, PluginName, PluginVersion


def _checked_candidate(
    name: str, *, revision: str = "rev-1"
) -> ExternalPluginCandidate:
    return ExternalPluginCandidate(
        candidate_id=PluginExternalCandidateId(f"codex:{name}"),
        source=PluginExternalSource.CODEX,
        kind=PluginExternalCandidateKind.MARKETPLACE_PACKAGE,
        root=None,
        name=PluginName(name),
        version=None,
        description="sample marketplace entry",
        content_digest=None,
        revision=revision,
        enabled=True,
        status=PluginExternalCandidateStatus.CHECKED_AT_IMPORT,
    )


def _candidate(
    name: str,
    *,
    revision: str = "rev-1",
    digest: str = "d" * 64,
) -> ExternalPluginCandidate:
    return ExternalPluginCandidate(
        candidate_id=PluginExternalCandidateId(f"codex:{name}"),
        source=PluginExternalSource.CODEX,
        kind=PluginExternalCandidateKind.MARKETPLACE_PACKAGE,
        root=Path(f"/tmp/{name}"),
        name=PluginName(name),
        version=PluginVersion("1.0.0"),
        description="sample marketplace package",
        content_digest=PluginContentDigest(digest),
        revision=revision,
        enabled=True,
        status=PluginExternalCandidateStatus.READY,
    )


class _MutableSource:
    """A fake source whose observed candidate can drift between live searches."""

    def __init__(self, candidate: ExternalPluginCandidate) -> None:
        self.candidate = candidate
        self.materialized: list[ExternalPluginCandidate] = []
        self.materialized_digest = "d" * 64

    async def materialize(
        self, candidate: ExternalPluginCandidate
    ) -> ExternalPluginCandidate:
        self.materialized.append(candidate)
        return candidate.model_copy(
            update={
                "root": Path(f"/tmp/{candidate.name}"),
                "version": PluginVersion("1.0.0"),
                "content_digest": PluginContentDigest(self.materialized_digest),
                "status": PluginExternalCandidateStatus.READY,
            }
        )

    @property
    def owned_sources(self) -> frozenset[PluginExternalSource]:
        return frozenset({PluginExternalSource.CODEX})

    async def search(
        self, *, query: str | None, deadline: LocalDeadline
    ) -> ExternalPluginCatalogSnapshot:
        del query, deadline
        return ExternalPluginCatalogSnapshot(
            sources=(
                PluginExternalSourceStatusView(
                    source=PluginExternalSource.CODEX,
                    available=True,
                    installed_count=1,
                ),
            ),
            candidates=(self.candidate,),
        )


def _build_catalog(
    source: _MutableSource, *, ttl_seconds: float = 300.0
) -> SignedExternalPluginCatalog:
    return SignedExternalPluginCatalog(
        CompositeExternalPluginCatalog((source,)),
        SignedExternalPluginCandidateAuthority.create(ttl_seconds=ttl_seconds),
    )


@pytest.mark.anyio
async def test_search_returns_signed_ids_that_resolve_back_to_the_same_candidate() -> (
    None
):
    source = _MutableSource(_candidate("sample-tool"))
    catalog = _build_catalog(source)

    snapshot = await catalog.search()
    assert len(snapshot.candidates) == 1
    signed_id = snapshot.candidates[0].candidate_id

    resolved = await catalog.resolve((signed_id,))

    assert resolved[0].name == PluginName("sample-tool")
    assert resolved[0].candidate_id == signed_id


@pytest.mark.anyio
async def test_resolve_refuses_an_expired_candidate_before_any_mutation() -> None:
    source = _MutableSource(_candidate("sample-tool"))
    catalog = _build_catalog(source, ttl_seconds=0.01)

    snapshot = await catalog.search()
    signed_id = snapshot.candidates[0].candidate_id
    await anyio.sleep(0.05)

    with pytest.raises(LookupError):
        await catalog.resolve((signed_id,))


@pytest.mark.anyio
async def test_resolve_refuses_a_candidate_whose_digest_changed_after_search() -> None:
    source = _MutableSource(_candidate("sample-tool", digest="d" * 64))
    catalog = _build_catalog(source)

    snapshot = await catalog.search()
    signed_id = snapshot.candidates[0].candidate_id
    source.candidate = _candidate("sample-tool", digest="e" * 64)

    with pytest.raises(ValueError, match="dimension='content_digest'"):
        await catalog.resolve((signed_id,))


@pytest.mark.anyio
async def test_resolve_refuses_a_candidate_whose_revision_changed_after_search() -> (
    None
):
    source = _MutableSource(_candidate("sample-tool", revision="rev-1"))
    catalog = _build_catalog(source)

    snapshot = await catalog.search()
    signed_id = snapshot.candidates[0].candidate_id
    source.candidate = _candidate("sample-tool", revision="rev-2")

    with pytest.raises(ValueError, match="dimension='revision'"):
        await catalog.resolve((signed_id,))


@pytest.mark.anyio
async def test_resolve_refuses_duplicate_candidate_ids() -> None:
    source = _MutableSource(_candidate("sample-tool"))
    catalog = _build_catalog(source)
    snapshot = await catalog.search()
    signed_id = snapshot.candidates[0].candidate_id

    with pytest.raises(ValueError, match="duplicate"):
        await catalog.resolve((signed_id, signed_id))


@pytest.mark.anyio
async def test_concurrent_resolves_from_two_callers_do_not_invalidate_each_other() -> (
    None
):
    first_source = _MutableSource(_candidate("sample-tool"))
    second_source = _MutableSource(_candidate("linear"))
    catalog = SignedExternalPluginCatalog(
        CompositeExternalPluginCatalog((first_source, second_source)),
        SignedExternalPluginCandidateAuthority.create(),
    )

    # Two independent callers each search once, then both resolve concurrently.
    # A shared-snapshot design (the superseded `self._snapshot` slot) would let
    # the second search overwrite the first caller's resolvable state.
    first_snapshot = await catalog.search()
    second_snapshot = await catalog.search()
    first_id = next(
        c.candidate_id for c in first_snapshot.candidates if c.name == "sample-tool"
    )
    second_id = next(
        c.candidate_id for c in second_snapshot.candidates if c.name == "linear"
    )

    results: dict[str, ExternalPluginCandidate] = {}

    async def _resolve(label: str, candidate_id: object) -> None:
        resolved = await catalog.resolve((candidate_id,))
        results[label] = resolved[0]

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(_resolve, "first", first_id)
        task_group.start_soon(_resolve, "second", second_id)

    assert results["first"].name == PluginName("sample-tool")
    assert results["second"].name == PluginName("linear")


@pytest.mark.anyio
async def test_resolve_reads_a_checked_candidate_into_a_ready_one() -> None:
    source = _MutableSource(_checked_candidate("sample-tool"))
    catalog = _build_catalog(source)
    snapshot = await catalog.search()
    signed_id = snapshot.candidates[0].candidate_id

    (resolved,) = await catalog.resolve((signed_id,))

    assert resolved.status is PluginExternalCandidateStatus.READY
    assert resolved.candidate_id == signed_id
    assert resolved.version == PluginVersion("1.0.0")
    assert [candidate.name for candidate in source.materialized] == ["sample-tool"]


@pytest.mark.anyio
async def test_resolve_refuses_a_changed_checked_entry_before_reading_its_package() -> (
    None
):
    source = _MutableSource(_checked_candidate("sample-tool", revision="rev-1"))
    catalog = _build_catalog(source)
    snapshot = await catalog.search()
    signed_id = snapshot.candidates[0].candidate_id
    source.candidate = _checked_candidate("sample-tool", revision="rev-2")

    with pytest.raises(ValueError, match="dimension='revision'"):
        await catalog.resolve((signed_id,))
    assert source.materialized == []
