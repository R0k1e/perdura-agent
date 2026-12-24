"""Plugin external application authority."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from anyio import to_thread
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.json import JsonObject
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.permission import (
    FilesystemRefusalAliases,
    PermissionRequirement,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    MutationCallContext,
    boundary_result,
    boundary_result_passthrough,
)
from perdura.app.plugin.catalog import PluginCatalogRuntime, _in_catalog
from perdura.app.plugin.command_keys import _derived_key, _json_object
from perdura.app.plugin.library import (
    _admission_refusal_message,
    _admit_canonical_package,
    admission_refusal,
)
from perdura.app.plugin.package import PluginPackageArchive, PortablePluginPackage
from perdura.app.plugin_host.validation.model import RuleId, Violation
from perdura.contracts.dashboard.plugins import (
    PluginAdmissionReceipt,
    PluginExternalCandidateId,
    PluginExternalCandidateKind,
    PluginExternalCandidateStatus,
    PluginExternalCandidatesView,
    PluginExternalCandidateView,
    PluginExternalComponentKind,
    PluginExternalContentsView,
    PluginExternalDroppedComponent,
    PluginExternalDroppedKind,
    PluginExternalImportItem,
    PluginExternalImportResponse,
    PluginExternalKeptComponent,
    PluginExternalSource,
    PluginExternalSourceStatusView,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)
from pydantic import BaseModel, ConfigDict, model_validator
from returns.result import Failure, Result, Success

if TYPE_CHECKING:
    from perdura.app.plugin.use_cases import PluginUseCases


class ExternalPluginCandidate(PluginExternalCandidateView):
    """The single canonical external Plugin candidate shape.

    Extends the public `PluginExternalCandidateView` (candidate_id, source,
    name, version, description, enabled, status) with the Host-local facts
    only the catalog and admission machinery need. `root` and `revision` are
    never serialized to a Dashboard or Agent response; only the inherited
    public fields are.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    root: Path | None
    content_digest: PluginContentDigest | None
    revision: str
    search_terms: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _package_facts_match_status(self) -> ExternalPluginCandidate:
        has_package = (
            self.root is not None
            and self.content_digest is not None
            and self.version is not None
        )
        if self.status in _PACKAGE_STATUSES and not has_package:
            raise ValueError(
                "An external Plugin candidate with a read package needs its root, "
                f"version and content digest; status={self.status.value!r}"
            )
        if self.status not in _PACKAGE_STATUSES and (
            self.root is not None or self.content_digest is not None
        ):
            raise ValueError(
                "An external Plugin candidate whose package is unread carries no "
                f"root or content digest; status={self.status.value!r}"
            )
        return self

    def ready_package(self) -> tuple[Path, PluginVersion, PluginContentDigest]:
        """Return the read package facts of a READY candidate, refusing any other."""

        if (
            self.status is not PluginExternalCandidateStatus.READY
            or self.root is None
            or self.version is None
            or self.content_digest is None
        ):
            raise ValueError(
                "External Plugin candidate is not importable; "
                f"candidate_id={self.candidate_id!r} status={self.status.value!r}"
            )
        return self.root, self.version, self.content_digest


_PACKAGE_STATUSES = frozenset(
    {
        PluginExternalCandidateStatus.READY,
        PluginExternalCandidateStatus.DISABLED,
        PluginExternalCandidateStatus.ALREADY_IMPORTED,
    }
)


class ExternalPluginCatalogSnapshot(BaseModel):
    """One search result across every configured external Plugin source."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sources: tuple[PluginExternalSourceStatusView, ...]
    candidates: tuple[ExternalPluginCandidate, ...]


class ExternalPluginSearchPlan(Protocol):
    """One frozen configured-source acquisition, invoked only after authorization."""

    @property
    def requirements(self) -> tuple[PermissionRequirement, ...]: ...

    @property
    def refusal_aliases(self) -> FilesystemRefusalAliases: ...

    async def search(self, ctx: StepKernelCtx) -> ExternalPluginCatalogSnapshot: ...

    def close(self) -> None: ...


class ExternalPluginPackagePlan(Protocol):
    """A verified signed source and its exact bounded package acquisition."""

    @property
    def requirements(self) -> tuple[PermissionRequirement, ...]: ...

    @property
    def refusal_aliases(self) -> FilesystemRefusalAliases: ...

    async def capture(self, ctx: StepKernelCtx) -> CapturedExternalPluginPackage: ...

    def close(self) -> None: ...


class ExternalPluginCatalogPort(Protocol):
    """Host-owned ephemeral external Plugin discovery and signed resolution.

    `search` never mutates Catalog state; with `partial` it returns within a
    short budget and marks unfinished sources pending. `resolve` must verify
    each signed `candidate_id`, re-resolve the live source and read the
    package before returning a READY candidate; it never trusts a cached
    search result.
    """

    async def prepare_agent_search(
        self,
        *,
        ctx: StepKernelCtx,
        query: str | None,
        source: PluginExternalSource | None,
    ) -> ExternalPluginSearchPlan: ...

    async def prepare_agent_package(
        self,
        *,
        ctx: StepKernelCtx,
        candidate_id: PluginExternalCandidateId,
    ) -> ExternalPluginPackagePlan: ...

    async def search(
        self, *, partial: bool = False
    ) -> ExternalPluginCatalogSnapshot: ...

    async def resolve(
        self,
        candidate_ids: tuple[PluginExternalCandidateId, ...],
    ) -> tuple[ExternalPluginCandidate, ...]: ...


class UnavailableExternalPluginCatalog:
    """Explicit unavailable capability for application-only compositions."""

    async def prepare_agent_search(
        self,
        *,
        ctx: StepKernelCtx,
        query: str | None,
        source: PluginExternalSource | None,
    ) -> ExternalPluginSearchPlan:
        if query is not None and len(query) > 80:
            raise ValueError("External Plugin search query exceeds its declared limit")
        snapshot = await self.search()
        return _UnavailableSearchPlan(
            owner=(ctx.instance_id, ctx.context_id, ctx.run_id, ctx.operation_id),
            snapshot=snapshot.model_copy(
                update={
                    "sources": tuple(
                        view
                        for view in snapshot.sources
                        if source is None or view.source is source
                    )
                }
            ),
        )

    async def prepare_agent_package(
        self, *, ctx: StepKernelCtx, candidate_id: PluginExternalCandidateId
    ) -> ExternalPluginPackagePlan:
        del ctx
        raise LookupError(
            f"External Plugin discovery is unavailable; candidate_id={candidate_id!r}"
        )

    async def search(self, *, partial: bool = False) -> ExternalPluginCatalogSnapshot:
        del partial
        return ExternalPluginCatalogSnapshot(
            sources=tuple(
                PluginExternalSourceStatusView(
                    source=source,
                    available=False,
                    installed_count=0,
                    message="External Plugin discovery is not attached to this Host.",
                )
                for source in PluginExternalSource
            ),
            candidates=(),
        )

    async def resolve(
        self,
        candidate_ids: tuple[PluginExternalCandidateId, ...],
    ) -> tuple[ExternalPluginCandidate, ...]:
        raise LookupError(
            f"External Plugin discovery is unavailable; candidate_ids={candidate_ids!r}"
        )


@dataclass(frozen=True)
class _UnavailableSearchPlan:
    owner: tuple[object, ...]
    snapshot: ExternalPluginCatalogSnapshot
    requirements: tuple[PermissionRequirement, ...] = ()
    refusal_aliases: FilesystemRefusalAliases = ()

    async def search(self, ctx: StepKernelCtx) -> ExternalPluginCatalogSnapshot:
        if self.owner != (
            ctx.instance_id,
            ctx.context_id,
            ctx.run_id,
            ctx.operation_id,
        ):
            raise PermissionError(
                "External source acquisition belongs to another invocation"
            )
        return self.snapshot

    def close(self) -> None:
        pass


def _external_candidate_view(
    candidate: ExternalPluginCandidate,
    *,
    already_imported: bool,
) -> PluginExternalCandidateView:
    status = (
        PluginExternalCandidateStatus.ALREADY_IMPORTED
        if already_imported
        else candidate.status
    )
    return PluginExternalCandidateView(
        candidate_id=candidate.candidate_id,
        source=candidate.source,
        kind=candidate.kind,
        name=candidate.name,
        version=candidate.version,
        description=candidate.description,
        enabled=candidate.enabled,
        status=status,
        reason=None if already_imported else candidate.reason,
        display_name=candidate.display_name,
        author=candidate.author,
        homepage=candidate.homepage,
        repository=candidate.repository,
        source_path=candidate.source_path,
        category=candidate.category,
    )


def _external_candidates_view(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    snapshot: ExternalPluginCatalogSnapshot,
    *,
    query: str | None,
    source: PluginExternalSource | None,
    kind: PluginExternalCandidateKind | None,
) -> PluginExternalCandidatesView:
    catalog = self.catalog_packages(runtime)
    normalized_query = query.casefold().strip() if query is not None else None
    candidates = tuple(
        candidate
        for candidate in snapshot.candidates
        if (source is None or candidate.source is source)
        and (kind is None or candidate.kind is kind)
        and (
            normalized_query is None
            or normalized_query in candidate.name.casefold()
            or normalized_query in candidate.description.casefold()
            or any(
                normalized_query in term.casefold() for term in candidate.search_terms
            )
        )
    )
    return PluginExternalCandidatesView(
        sources=snapshot.sources,
        candidates=tuple(
            _external_candidate_view(
                candidate,
                # Without a known version nothing says which Catalog package
                # this candidate would be.
                already_imported=candidate.version is not None
                and _in_catalog(catalog, candidate.name, candidate.version) is not None,
            )
            for candidate in candidates
        ),
    )


async def dashboard_external_candidates(
    self: PluginUseCases,
    context: BoundaryCallContext,
    runtime: PluginCatalogRuntime,
    *,
    query: str | None = None,
    source: PluginExternalSource | None = None,
    kind: PluginExternalCandidateKind | None = None,
    partial: bool = False,
) -> Result[PluginExternalCandidatesView, BoundaryError]:
    del context

    async def operation() -> PluginExternalCandidatesView:
        snapshot = await self._external_catalog.search(partial=partial)
        return _external_candidates_view(
            self, runtime, snapshot, query=query, source=source, kind=kind
        )

    return await boundary_result(operation)


_CONTENTS_COMPONENT_LIMIT = 200

_DROPPED_KIND_BY_KEY: dict[str, PluginExternalDroppedKind] = {
    "agents": PluginExternalDroppedKind.AGENTS,
    "hooks": PluginExternalDroppedKind.HOOKS,
    "lsp": PluginExternalDroppedKind.LSP,
    ".lsp.json": PluginExternalDroppedKind.LSP,
    "monitors": PluginExternalDroppedKind.MONITORS,
    "bin": PluginExternalDroppedKind.BIN,
    "workflows": PluginExternalDroppedKind.WORKFLOWS,
    "output-styles": PluginExternalDroppedKind.OUTPUT_STYLES,
    "outputStyles": PluginExternalDroppedKind.OUTPUT_STYLES,
    "themes": PluginExternalDroppedKind.THEMES,
    "settings": PluginExternalDroppedKind.SETTINGS,
    "settings.json": PluginExternalDroppedKind.SETTINGS,
    "channels": PluginExternalDroppedKind.CHANNELS,
    "apps": PluginExternalDroppedKind.APPS,
    "mcpServers": PluginExternalDroppedKind.MCP_SERVER,
}


def _dropped_components(
    warnings: tuple[Violation, ...],
) -> tuple[PluginExternalDroppedComponent, ...]:
    """Classify the archive authority's dropped-component warnings.

    A manifest field that names a dropped kind (`plugin.json:agents`) is shown
    only when no dropped file of that kind already says so.
    """

    members: list[PluginExternalDroppedComponent] = []
    fields: list[PluginExternalDroppedComponent] = []
    for warning in warnings:
        if warning.rule_id is not RuleId.MANIFEST_FOREIGN_COMPONENT_DROPPED:
            continue
        location = warning.remediation.location
        is_field = ":" in location
        key = location.rsplit(":", 1)[1] if is_field else location.split("/", 1)[0]
        component = PluginExternalDroppedComponent(
            kind=_DROPPED_KIND_BY_KEY.get(key, PluginExternalDroppedKind.OTHER),
            location=location,
        )
        (fields if is_field else members).append(component)
    covered = {component.kind for component in members}
    return tuple((*members, *(field for field in fields if field.kind not in covered)))[
        :_CONTENTS_COMPONENT_LIMIT
    ]


_IMPORT_OPERATION = "dashboard.plugins.import_external"


def _external_contents(
    archive: PluginPackageArchive, root: Path, package: PortablePluginPackage
) -> PluginExternalContentsView:
    source_paths = {member.path for member in archive.list_members(root=root)}
    kept: list[PluginExternalKeptComponent] = []
    for declaration in archive.discover_skills(package):
        # A Claude Code command is normalized into a Skill with no Skill
        # source of its own.
        kind = (
            PluginExternalComponentKind.SKILL
            if declaration.entrypoint in source_paths
            else PluginExternalComponentKind.COMMAND
        )
        kept.append(PluginExternalKeptComponent(kind=kind, name=declaration.name))
    kept.extend(
        PluginExternalKeptComponent(
            kind=PluginExternalComponentKind.MCP_SERVER, name=server.key
        )
        for server in archive.discover_mcp_servers(package)
    )
    return PluginExternalContentsView(
        version=package.manifest.version,
        kept=tuple(kept[:_CONTENTS_COMPONENT_LIMIT]),
        dropped=_dropped_components(package.admission_warnings),
    )


async def dashboard_inspect_external_plugin(
    self: PluginUseCases,
    context: BoundaryCallContext,
    runtime: PluginCatalogRuntime,
    *,
    candidate_id: PluginExternalCandidateId,
) -> Result[PluginExternalContentsView, BoundaryError]:
    """Say what an import of this candidate would keep, or why it is refused.

    The package is materialized and judged as an import would, without running
    its code; nothing is admitted and the Catalog is untouched.
    """

    del context

    async def operation() -> Result[PluginExternalContentsView, BoundaryError]:
        candidate = (await self._external_catalog.resolve((candidate_id,)))[0]
        if candidate.root is None:
            raise ValueError(
                "External Plugin candidate has no package to read; "
                f"candidate_id={candidate_id!r} status={candidate.status.value!r}"
            )
        package = await to_thread.run_sync(
            _candidate_package, self._package_archive, candidate
        )
        refusal = await admission_refusal(
            self,
            runtime,
            package,
            operation=_IMPORT_OPERATION,
            run_package_code=False,
        )
        if refusal is not None:
            return Failure(refusal)
        return Success(
            await to_thread.run_sync(
                _external_contents, self._package_archive, candidate.root, package
            )
        )

    return await boundary_result_passthrough(operation)


async def dashboard_import_external_plugins(
    self: PluginUseCases,
    context: MutationCallContext,
    runtime: PluginCatalogRuntime,
    *,
    candidate_ids: tuple[PluginExternalCandidateId, ...],
) -> Result[PluginExternalImportResponse, BoundaryError]:
    async def operation() -> PluginExternalImportResponse:
        candidates = await self._external_catalog.resolve(candidate_ids)
        results: list[PluginExternalImportItem] = []
        for candidate in candidates:
            imported = await boundary_result(
                lambda candidate=candidate: _import_external_candidate(
                    self,
                    runtime,
                    context=context,
                    candidate=candidate,
                )
            )
            if isinstance(imported, Failure):
                results.append(
                    PluginExternalImportItem(
                        candidate_id=candidate.candidate_id,
                        error=_admission_refusal_message(imported.failure()),
                    )
                )
                continue
            results.append(
                PluginExternalImportItem(
                    candidate_id=candidate.candidate_id,
                    receipt=imported.unwrap(),
                )
            )
        return PluginExternalImportResponse(results=tuple(results))

    return await boundary_result(operation)


def _candidate_package(
    archive: PluginPackageArchive, candidate: ExternalPluginCandidate
) -> PortablePluginPackage:
    """Build the package of a ready candidate and hold it to what was listed."""

    root, version, content_digest = candidate.ready_package()
    package = archive.build(root)
    if (package.manifest.name, package.manifest.version) != (
        candidate.name,
        version,
    ):
        raise ValueError(
            "External Plugin candidate changed identity after discovery; "
            f"candidate_id={candidate.candidate_id!r} "
            f"expected={candidate.name!r}@{version!r} "
            f"actual={package.manifest.name!r}@{package.manifest.version!r}"
        )
    if package.content_digest != content_digest:
        raise ValueError(
            "External Plugin candidate changed after discovery; "
            f"candidate_id={candidate.candidate_id!r} "
            f"expected_digest={content_digest!r} "
            f"actual_digest={package.content_digest!r}"
        )
    return package


async def _import_external_candidate(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    context: MutationCallContext,
    candidate: ExternalPluginCandidate,
) -> PluginAdmissionReceipt:
    package = _candidate_package(self._package_archive, candidate)
    admitted = await _admit_canonical_package(
        self,
        runtime,
        package=package,
        operation=_IMPORT_OPERATION,
        idempotency_key=_derived_key(
            context.idempotency_key,
            f"candidate:{candidate.candidate_id}",
        ),
        # Vendor CLI import is a Dashboard-driven operator action outside
        # any Job; retain no Job provenance for this admission.
        admitted_for=None,
    )
    if isinstance(admitted, Failure):
        raise ValueError(_admission_refusal_message(admitted.failure()))
    return admitted.unwrap()


async def agent_search_external(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    query: str | None,
    source: PluginExternalSource | None,
) -> JsonObject:
    snapshot = await self._external_catalog.search()
    view = _external_candidates_view(
        self, runtime, snapshot, query=query, source=source, kind=None
    )
    return _json_object(view.model_dump(mode="json"))


async def agent_prepare_remote_install(
    self: PluginUseCases,
    *,
    candidate_id: PluginExternalCandidateId,
) -> JsonObject:
    candidate = (await self._external_catalog.resolve((candidate_id,)))[0]
    if candidate.status is not PluginExternalCandidateStatus.READY:
        raise ValueError(
            "plugin.prepare_remote_install requires a ready candidate; "
            f"candidate_id={candidate_id!r} status={candidate.status.value!r}"
        )
    _, version, content_digest = candidate.ready_package()
    return {
        "candidate_id": candidate.candidate_id,
        "name": candidate.name,
        "version": version,
        "content_digest": content_digest,
        "source": candidate.source.value,
    }


@dataclass(frozen=True)
class CapturedExternalPluginPackage:
    candidate_id: PluginExternalCandidateId
    source: PluginExternalSource
    manifest: PluginManifest
    content: bytes
    content_digest: PluginContentDigest
    admission_warnings: tuple[Violation, ...]


async def capture_external_plugin_package(
    self: PluginUseCases,
    *,
    candidate_id: PluginExternalCandidateId,
) -> CapturedExternalPluginPackage:
    candidate = (await self._external_catalog.resolve((candidate_id,)))[0]
    if candidate.status is not PluginExternalCandidateStatus.READY:
        raise ValueError("Remote Plugin preparation requires a ready candidate")
    root, version, content_digest = candidate.ready_package()
    package = self._package_archive.build(root)
    if (package.manifest.name, package.manifest.version, package.content_digest) != (
        candidate.name,
        version,
        content_digest,
    ):
        raise ValueError("External Plugin candidate changed during package capture")
    return CapturedExternalPluginPackage(
        candidate_id=candidate.candidate_id,
        source=candidate.source,
        manifest=package.manifest.model_copy(deep=True),
        content=bytes(package.content),
        content_digest=package.content_digest,
        admission_warnings=package.admission_warnings,
    )


async def agent_install_remote(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    context_id: ContextId,
    candidate_id: PluginExternalCandidateId,
    expected_name: PluginName,
    expected_version: PluginVersion,
    expected_content_digest: PluginContentDigest,
    idempotency_key: IdempotencyKey,
) -> JsonObject:
    package = await capture_external_plugin_package(self, candidate_id=candidate_id)
    if (package.manifest.name, package.manifest.version, package.content_digest) != (
        expected_name,
        expected_version,
        expected_content_digest,
    ):
        raise ValueError("Remote Plugin candidate identity changed after preparation")
    return await agent_install_remote_prepared(
        self,
        runtime,
        context_id=context_id,
        package=package,
        idempotency_key=idempotency_key,
    )


async def agent_install_remote_prepared(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    context_id: ContextId,
    package: CapturedExternalPluginPackage,
    idempotency_key: IdempotencyKey,
) -> JsonObject:
    admission = await _admit_canonical_package(
        self,
        runtime,
        package=package,
        operation="workspace.plugins.install_remote",
        workspace_authored=True,
        idempotency_key=idempotency_key,
        admitted_for=context_id,
    )
    if isinstance(admission, Failure):
        raise ValueError(_admission_refusal_message(admission.failure()))
    receipt = admission.unwrap()
    return {
        "name": receipt.name,
        "version": receipt.version,
        "content_digest": receipt.content_digest,
        "artifact_location": receipt.artifact_location.value,
        "status": receipt.status.value,
    }
