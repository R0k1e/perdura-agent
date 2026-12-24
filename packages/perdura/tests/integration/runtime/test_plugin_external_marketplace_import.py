"""Public traversal of the configured GitHub Plugin marketplace source.

Every observation goes through `PluginUseCases`' public Agent and Dashboard
Plugin operations -- external search, acquisition and install,
`dashboard_external_candidates`,
`dashboard_import_external_plugins`, and `catalog` -- composed with the real
production `SignedExternalPluginCatalog`, `CompositeExternalPluginCatalog`,
and `GithubMarketplaceCatalogSource`, matching this repository's own
`tests/integration/runtime/test_plugin_discovery_and_validation.py`
convention of constructing `PluginUseCases` directly rather than through the
full HTTP app. Network access is replaced by an `httpx.MockTransport`; no
test performs a live network call, and no test invokes a vendor CLI or
installer (`GithubMarketplaceCatalogSource` never shells out).
"""

from __future__ import annotations

from pathlib import Path

import anyio
import httpx
import pytest
from helpers.codex_marketplace import codex_marketplace_transport
from helpers.external_marketplace_harness import (
    CatalogRuntime,
    boundary_context,
    manifest_cache,
    mutation_context,
    storage_guard,
    use_cases_for,
)
from helpers.plugin_acquisition_context import context
from helpers.process_scratch import process_scratch_for_tests
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.json import JsonObject
from perdura.abi.plugin.catalog import PluginAdmissionStatus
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
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.contracts.dashboard.plugins import PluginExternalCandidateView
from perdura.infra.plugin.external_catalog.composite import (
    CompositeExternalPluginCatalog,
)
from perdura.infra.plugin.external_catalog.github_marketplace_source import (
    GithubMarketplaceCatalogSource,
)
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.runtime.execution.live_step_context import LiveStepKernelContext
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)
from returns.result import Failure

_CONTEXT_ID = ContextId("context-marketplace")

_INSTALLED_FAKE_ROOT = Path("/tmp/installed-fake")


async def _agent_candidates(
    use_cases: PluginUseCases, runtime: CatalogRuntime, ctx: LiveStepKernelContext
) -> tuple[PluginExternalCandidateView, ...]:
    search = await use_cases.prepare_agent_external_search(
        ctx=ctx, query=None, source=PluginExternalSource.CODEX
    )
    try:
        snapshot = await search.search(ctx)
    finally:
        search.close()
    return use_cases.agent_external_search_view(
        runtime, snapshot=snapshot, query=None, source=PluginExternalSource.CODEX
    ).candidates


async def _agent_install(
    use_cases: PluginUseCases,
    runtime: CatalogRuntime,
    ctx: LiveStepKernelContext,
    candidate_id: PluginExternalCandidateId,
    *,
    context_id: ContextId,
    idempotency_key: str,
) -> JsonObject:
    acquisition = await use_cases.prepare_agent_external_package(
        ctx=ctx, candidate_id=candidate_id
    )
    try:
        package = await acquisition.capture(ctx)
    finally:
        acquisition.close()
    return await use_cases.agent_install_remote_prepared(
        runtime,
        context_id=context_id,
        package=package,
        idempotency_key=IdempotencyKey(idempotency_key),
    )


async def _agent_install_ready_candidate(
    use_cases: PluginUseCases,
    runtime: CatalogRuntime,
    ctx: LiveStepKernelContext,
    *,
    context_id: ContextId,
    idempotency_key: str,
) -> JsonObject:
    """Search for and install the one importable Codex marketplace candidate.

    A marketplace candidate without a declared version stays checked at
    import even after the Catalog holds its package, so a second Context can
    install it.
    """
    (importable,) = (
        candidate
        for candidate in await _agent_candidates(use_cases, runtime, ctx)
        if candidate.status is PluginExternalCandidateStatus.CHECKED_AT_IMPORT
    )
    return await _agent_install(
        use_cases,
        runtime,
        ctx,
        importable.candidate_id,
        context_id=context_id,
        idempotency_key=idempotency_key,
    )


@pytest.mark.anyio
async def test_agent_discovers_and_installs_a_downloadable_codex_marketplace_package(
    tmp_path: Path,
) -> None:
    use_cases = use_cases_for(codex_marketplace_transport(name="sample-tool"))
    runtime = CatalogRuntime(tmp_path / "resources")

    async with context(tmp_path / "author") as (ctx, _):
        (candidate,) = (
            candidate
            for candidate in await _agent_candidates(use_cases, runtime, ctx)
            if candidate.status is PluginExternalCandidateStatus.CHECKED_AT_IMPORT
        )
        assert candidate.name == "sample-tool"
        assert candidate.version is None
        assert candidate.kind is PluginExternalCandidateKind.MARKETPLACE_PACKAGE
        receipt = await _agent_install(
            use_cases,
            runtime,
            ctx,
            candidate.candidate_id,
            context_id=_CONTEXT_ID,
            idempotency_key="install-sample-tool",
        )

    assert receipt["status"] == PluginAdmissionStatus.INSTALLED.value
    assert receipt["name"] == "sample-tool"
    assert receipt["version"] == "1.0.0"
    catalog = await use_cases.catalog(runtime)
    assert "sample-tool" in {family.name for family in catalog.packages}
    assert catalog.bindings.instance == ()
    packages = runtime.state.plugins.packages
    assert [(package.name, package.admitted_for) for package in packages] == [
        ("sample-tool", _CONTEXT_ID)
    ]


@pytest.mark.anyio
async def test_a_second_context_installing_the_same_candidate_is_already_installed(
    tmp_path: Path,
) -> None:
    use_cases = use_cases_for(codex_marketplace_transport(name="shared-tool"))
    runtime = CatalogRuntime(tmp_path / "resources")

    async with context(tmp_path / "author") as (ctx, _):
        first = await _agent_install_ready_candidate(
            use_cases,
            runtime,
            ctx,
            context_id=_CONTEXT_ID,
            idempotency_key="install-shared-tool-context-a",
        )
        second = await _agent_install_ready_candidate(
            use_cases,
            runtime,
            ctx,
            context_id=ContextId("context-marketplace-other"),
            idempotency_key="install-shared-tool-context-b",
        )

    assert first["status"] == PluginAdmissionStatus.INSTALLED.value
    assert second["status"] == PluginAdmissionStatus.ALREADY_INSTALLED.value
    assert first["content_digest"] == second["content_digest"]
    packages = runtime.state.plugins.packages
    assert [(package.name, package.admitted_for) for package in packages] == [
        ("shared-tool", _CONTEXT_ID)
    ]


@pytest.mark.anyio
async def test_operator_dashboard_import_admits_the_same_package_instance_wide(
    tmp_path: Path,
) -> None:
    agent_runtime = CatalogRuntime(tmp_path / "agent-resources")
    async with context(tmp_path / "author") as (ctx, _):
        agent_installed = await _agent_install_ready_candidate(
            use_cases_for(codex_marketplace_transport(name="operator-tool")),
            agent_runtime,
            ctx,
            context_id=_CONTEXT_ID,
            idempotency_key="install-operator-tool-agent",
        )

    use_cases = use_cases_for(codex_marketplace_transport(name="operator-tool"))
    runtime = CatalogRuntime(tmp_path / "resources")

    discovery = await use_cases.dashboard_external_candidates(
        boundary_context(), runtime, query=None, source=PluginExternalSource.CODEX
    )
    view = discovery.unwrap()
    ready = [
        candidate
        for candidate in view.candidates
        if candidate.status is PluginExternalCandidateStatus.CHECKED_AT_IMPORT
    ]
    assert len(ready) == 1

    imported = await use_cases.dashboard_import_external_plugins(
        mutation_context("import-operator-tool"),
        runtime,
        candidate_ids=(ready[0].candidate_id,),
    )
    results = imported.unwrap().results
    assert len(results) == 1
    assert results[0].receipt is not None
    assert results[0].receipt.status == PluginAdmissionStatus.INSTALLED
    assert results[0].receipt.content_digest == agent_installed["content_digest"]

    catalog = await use_cases.catalog(runtime)
    assert "operator-tool" in {family.name for family in catalog.packages}
    packages = runtime.state.plugins.packages
    assert [(package.name, package.admitted_for) for package in packages] == [
        ("operator-tool", None)
    ]


@pytest.mark.anyio
async def test_a_non_local_marketplace_entry_is_visible_but_refused_at_import(
    tmp_path: Path,
) -> None:
    use_cases = use_cases_for(codex_marketplace_transport(name="local-tool"))
    runtime = CatalogRuntime(tmp_path / "resources")

    async with context(tmp_path / "author") as (ctx, _):
        (unsupported,) = (
            candidate
            for candidate in await _agent_candidates(use_cases, runtime, ctx)
            if candidate.name == "remote-hosted-tool"
        )
        assert unsupported.status is PluginExternalCandidateStatus.UNSUPPORTED
        with pytest.raises((LookupError, ValueError)):
            await _agent_install(
                use_cases,
                runtime,
                ctx,
                unsupported.candidate_id,
                context_id=_CONTEXT_ID,
                idempotency_key="install-remote-hosted-tool",
            )
    assert runtime.state.plugins.packages == ()


@pytest.mark.anyio
async def test_dashboard_import_refuses_a_package_that_does_not_match_its_entry(
    tmp_path: Path,
) -> None:
    use_cases = use_cases_for(
        codex_marketplace_transport(name="entry-tool", package_name="other-tool")
    )
    runtime = CatalogRuntime(tmp_path / "resources")
    view = (
        await use_cases.dashboard_external_candidates(
            boundary_context(), runtime, query=None, source=PluginExternalSource.CODEX
        )
    ).unwrap()
    (checked,) = (
        candidate
        for candidate in view.candidates
        if candidate.status is PluginExternalCandidateStatus.CHECKED_AT_IMPORT
    )

    imported = await use_cases.dashboard_import_external_plugins(
        mutation_context("import-mismatched-tool"),
        runtime,
        candidate_ids=(checked.candidate_id,),
    )

    assert isinstance(imported, Failure)
    assert runtime.state.plugins.packages == ()


@pytest.mark.anyio
async def test_a_package_that_does_not_build_is_refused_without_host_paths(
    tmp_path: Path,
) -> None:
    use_cases = use_cases_for(
        codex_marketplace_transport(name="broken-tool", broken_package=True)
    )
    runtime = CatalogRuntime(tmp_path / "resources")
    view = (
        await use_cases.dashboard_external_candidates(
            boundary_context(), runtime, query=None, source=PluginExternalSource.CODEX
        )
    ).unwrap()
    (checked,) = (
        candidate
        for candidate in view.candidates
        if candidate.status is PluginExternalCandidateStatus.CHECKED_AT_IMPORT
    )

    imported = await use_cases.dashboard_import_external_plugins(
        mutation_context("import-broken-tool"),
        runtime,
        candidate_ids=(checked.candidate_id,),
    )

    assert isinstance(imported, Failure)
    refusal = imported.failure().problem.message
    # Extraction lives under the process scratch lease; a caller-facing
    # refusal must name the entry, never where the Host unpacked it.
    host_scratch_root = str(process_scratch_for_tests().root)
    assert host_scratch_root not in refusal
    assert "broken-tool" in refusal
    assert runtime.state.plugins.packages == ()


class _FakeInstalledCodexSource:
    """Stands in for `InstalledCliCatalogSource`'s CODEX candidates.

    A real `InstalledCliCatalogSource` needs a live process broker this test
    does not construct; this fake only needs to prove that
    `CompositeExternalPluginCatalog` -- the real production fan-out under
    test here -- keeps its candidates and merges its CODEX health with
    `GithubMarketplaceCatalogSource`'s CODEX health into exactly one status
    view, rather than a second silently-dropped or overwritten one.
    """

    @property
    def owned_sources(self) -> frozenset[PluginExternalSource]:
        return frozenset({PluginExternalSource.CODEX})

    async def materialize(
        self, candidate: ExternalPluginCandidate
    ) -> ExternalPluginCandidate:
        raise AssertionError(f"unexpected materialize: {candidate.name}")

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
            candidates=(
                ExternalPluginCandidate(
                    candidate_id=PluginExternalCandidateId("codex:installed-fake"),
                    source=PluginExternalSource.CODEX,
                    kind=PluginExternalCandidateKind.INSTALLED,
                    root=_INSTALLED_FAKE_ROOT,
                    name=PluginName("installed-fake"),
                    version=PluginVersion("1.0.0"),
                    description="Installed via the vendor CLI",
                    content_digest=PluginContentDigest("a" * 64),
                    revision="installed-fake-revision",
                    enabled=True,
                    status=PluginExternalCandidateStatus.READY,
                ),
            ),
        )


@pytest.mark.anyio
async def test_a_hanging_marketplace_repository_does_not_blank_other_sources(
    tmp_path: Path,
) -> None:
    """Both configured repositories hang, so the whole marketplace adapter
    times out at the composite's own bounded deadline for that adapter.

    This deliberately does not race the marketplace adapter's own internal
    per-repository deadline against the composite's per-adapter deadline
    (both derived from the same bound, so which one wins first is a
    scheduling coincidence, not a contract): every configured repository
    hangs, so the composite-level timeout is the only bound in play, and its
    outcome is deterministic regardless of which cancellation fires first.
    """

    async def _hang(_request: httpx.Request) -> httpx.Response:
        await anyio.sleep_forever()
        raise AssertionError("unreachable")

    package_archive = CanonicalPluginArchiveAdapter(process_scratch_for_tests())
    marketplace_source = GithubMarketplaceCatalogSource(
        package_archive,
        transport=httpx.MockTransport(_hang),
        storage_guard=storage_guard,
        manifest_cache=manifest_cache(),
        extract_root=process_scratch_for_tests().directory("github-marketplace-"),
    )
    composite = CompositeExternalPluginCatalog(
        (_FakeInstalledCodexSource(), marketplace_source),
        source_timeout_seconds=0.2,
    )

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        snapshot = await composite.search()

    health_by_source = {status.source: status for status in snapshot.sources}
    assert len(snapshot.sources) == 2
    # The marketplace adapter's CODEX contribution timed out entirely, but
    # the fake installed-CLI-like adapter's CODEX candidate is not blanked,
    # and the two adapters' CODEX health merges into exactly one status view.
    assert health_by_source[PluginExternalSource.CODEX].available is True
    assert health_by_source[PluginExternalSource.CLAUDE_CODE].available is False
    candidate_names = {candidate.name for candidate in snapshot.candidates}
    assert candidate_names == {"installed-fake"}


pytestmark = pytest.mark.contract_family("runtime.plugins")
