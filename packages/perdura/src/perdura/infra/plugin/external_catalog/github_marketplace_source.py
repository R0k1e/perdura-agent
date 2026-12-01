"""Configured official GitHub Plugin marketplace catalog source.

Runs independently of vendor CLI presence: `InstalledCliCatalogSource` only
ever reports what a locally installed `claude`/`codex` CLI lists, while this
adapter always probes the pinned official marketplace repositories configured
in `_OFFICIAL_MARKETPLACES` -- currently exactly `openai/plugins` (CODEX) and
`anthropics/claude-code` (CLAUDE_CODE). Both adapters legitimately own
CLAUDE_CODE/CODEX at once; `CompositeExternalPluginCatalog` merges their
health and candidates per source.

`_OFFICIAL_MARKETPLACES` is a tuple of repository descriptors rather than a
dict keyed one-to-one by `PluginExternalSource`, so a third pinned repository
-- including a second repository for a source this adapter already owns -- is
a data change: append a descriptor, no new probing branch.

A `marketplace.json` entry is read from one of three origins: a path under its
marketplace repository's pinned root, or a credential-free GitHub HTTPS
repository the entry names (`git-subdir`, `url`, `github`), at the entry's ref
or pinned commit. Any other entry -- another host, a non-HTTPS or credentialed
URL, an npm or unknown kind, a path that would escape its repository, an
incomplete source -- still becomes a visible `ExternalPluginCandidate`
carrying `PluginExternalCandidateStatus.UNSUPPORTED` and a typed
`PluginExternalCandidateReason`, so it is never silently dropped. Only an entry
with no usable name is genuinely malformed and is dropped. Every import path
refuses a non-READY candidate before any fetch or Catalog mutation, so an
UNSUPPORTED candidate can be seen but never imported.

Search reads only each manifest, conditionally on the validators stored in
the Instance-cached `MarketplaceManifestCache`. A repository-local entry is a
`CHECKED_AT_IMPORT` candidate carrying its entry's name, description,
declared version and the author, homepage, category and display name it
declares. Only `materialize`, at import, fetches the origin's repository
archive (streamed and bounded), extracts only the entry's package directory,
builds the package in a worker thread, and returns the READY candidate whose
name and declared version match the entry.
"""

from __future__ import annotations

import json
import re
import tarfile
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from http import HTTPStatus
from io import BytesIO
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urlsplit

import anyio
import httpx
from anyio import to_thread
from loguru import logger
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.external import (
    PluginExternalCandidateId,
    PluginExternalCandidateKind,
    PluginExternalCandidateReason,
    PluginExternalCandidateStatus,
    PluginExternalSource,
    PluginExternalSourceStatusView,
)
from perdura.abi.plugin.permission import PermissionRequirement
from perdura.app.plugin.external import (
    CapturedExternalPluginPackage,
    ExternalPluginCandidate,
    ExternalPluginCatalogSnapshot,
    ExternalPluginPackagePlan,
    ExternalPluginSearchPlan,
)
from perdura.app.plugin.package import PluginPackageArchive
from perdura.infra.plugin.external_catalog.candidate_signing import (
    SignedExternalPluginCandidateIdentity,
)
from perdura.infra.plugin.external_catalog.manifest_cache import (
    MarketplaceManifestCache,
    hold_manifest_cache,
)
from perdura.infra.plugin.external_catalog.preparation import (
    AcquisitionOwner,
    PreparedSourcePackage,
    PreparedSourceSearch,
    endpoint_requirement,
    source_requirement,
    validated_query,
    web_link,
)
from perdura.infra.runtime.instance_cache import CacheArea
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import PluginName, PluginVersion

_MARKETPLACE_TIMEOUT_SECONDS = 12.0
# Import-time bound on one archive fetch, extraction and package build.
_MATERIALIZE_TIMEOUT_SECONDS = 120.0
MARKETPLACE_MANIFEST_LIMIT = 2 * 1024 * 1024
_MARKETPLACE_ARCHIVE_LIMIT = 80 * 1024 * 1024
_MARKETPLACE_EXTRACTED_LIMIT = 120 * 1024 * 1024
_MARKETPLACE_MEMBER_LIMIT = 8 * 1024 * 1024
_OUTPUT_EXCERPT_LENGTH = 240
# Bounds on one archive read: entries scanned and bytes they declare, so a
# hostile repository cannot spend unbounded decompression on an import.
_MARKETPLACE_SCAN_ENTRY_LIMIT = 200_000
_MARKETPLACE_SCAN_BYTES_LIMIT = 1024 * 1024 * 1024
_MARKETPLACE_PACKAGE_ENTRY_LIMIT = 16384
_GITHUB_NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}")
_GIT_REF = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_./-]{0,199}")
_GIT_COMMIT = re.compile(r"[0-9a-fA-F]{40}")
_LINK_LIMIT = 500


@dataclass(frozen=True)
class _MarketplaceRepository:
    """One pinned GitHub repository this adapter is configured to read.

    Two descriptors may legitimately name the same `source`: nothing here
    keys repositories by `PluginExternalSource`, so a third repository -- for
    an existing source or a new one -- is appended as data.
    """

    source: PluginExternalSource
    manifest_url: str
    archive_url: str
    archive_root: str
    repository_url: str


_OFFICIAL_MARKETPLACES: tuple[_MarketplaceRepository, ...] = (
    _MarketplaceRepository(
        source=PluginExternalSource.CODEX,
        manifest_url="https://raw.githubusercontent.com/openai/plugins/main/.agents/plugins/marketplace.json",
        archive_url="https://codeload.github.com/openai/plugins/tar.gz/refs/heads/main",
        archive_root="plugins-main",
        repository_url="https://github.com/openai/plugins",
    ),
    _MarketplaceRepository(
        source=PluginExternalSource.CLAUDE_CODE,
        manifest_url="https://raw.githubusercontent.com/anthropics/claude-code/main/.claude-plugin/marketplace.json",
        archive_url="https://codeload.github.com/anthropics/claude-code/tar.gz/refs/heads/main",
        archive_root="claude-code-main",
        repository_url="https://github.com/anthropics/claude-code",
    ),
)

_OWNED_SOURCES = frozenset(repository.source for repository in _OFFICIAL_MARKETPLACES)
MARKETPLACE_MANIFEST_URLS = frozenset(
    repository.manifest_url for repository in _OFFICIAL_MARKETPLACES
)


@dataclass(frozen=True)
class _EntryOrigin:
    """Where one supported entry's package directory is read from.

    Every origin is a GitHub repository archive: the manifest's pinned
    repository for a repository-local entry, or the credential-free GitHub
    repository an entry names. `package_path` is the package directory inside
    the archive's repository root; only that subtree is ever extracted.
    """

    archive_url: str
    # The archive's top directory when it is known beforehand (a pinned
    # branch archive); None for the single top directory GitHub names.
    archive_root: str | None
    package_path: Path
    repository_url: str
    # Lower-case URL path every archive redirect must keep, so a repository
    # cannot be swapped for another one in flight; None for a pinned archive.
    path_prefix: str | None
    # The commit the entry pins; the archive must prove it carries it.
    pinned_commit: str | None


@dataclass(frozen=True)
class _MarketplaceEntry:
    """One classified `marketplace.json` plugin entry.

    `origin` is set only when the entry names a source this adapter reads;
    every other named entry carries `origin=None` and a `reason`, and still
    becomes a visible UNSUPPORTED candidate. `fingerprint` is the entry's
    canonical JSON, so any change to the entry changes the candidate's
    revision.
    """

    fingerprint: str
    name: str
    description: str | None
    category: str | None
    version: str | None
    origin: _EntryOrigin | None
    reason: PluginExternalCandidateReason | None
    display_name: str | None
    author: str | None
    homepage: str | None


@dataclass(frozen=True)
class _ProbeOutcome:
    available: bool
    message: str | None
    candidates: tuple[ExternalPluginCandidate, ...]


@dataclass(frozen=True)
class _FetchedBody:
    """A `200` response body this adapter is allowed to use."""

    content: bytes
    etag: str | None
    last_modified: str | None


@dataclass(frozen=True)
class _NotModified:
    """The server answered `304 Not Modified`; no body was sent."""


_FetchOutcome = _FetchedBody | _NotModified


@dataclass(frozen=True)
class _CachedArchiveFetch:
    """The last successfully fetched archive's extraction result for one URL.

    `extracted_root` is reused as-is on a `304`, so extraction never repeats
    for unchanged repository content.
    """

    etag: str | None
    last_modified: str | None
    body_digest: str
    extracted_root: Path


class GithubMarketplaceCatalogSource:
    """Resolve configured official GitHub Plugin marketplaces into candidates."""

    def __init__(
        self,
        package_archive: PluginPackageArchive,
        *,
        extract_root: Path,
        manifest_cache: MarketplaceManifestCache,
        storage_guard: Callable[[], None],
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._package_archive = package_archive
        self._transport = transport
        self._extract_root = extract_root
        self._manifest_cache = manifest_cache
        self._storage_guard = storage_guard
        # One materialization per repository at a time: the archive fetch,
        # its extraction and the cache entry for it have one in-flight owner.
        self._archive_locks = {
            repository.archive_url: anyio.Lock()
            for repository in _OFFICIAL_MARKETPLACES
        }
        self._archive_cache: dict[str, _CachedArchiveFetch] = {}

    @property
    def owned_sources(self) -> frozenset[PluginExternalSource]:
        return _OWNED_SOURCES

    @property
    def candidate_kinds(self) -> frozenset[PluginExternalCandidateKind]:
        return frozenset({PluginExternalCandidateKind.MARKETPLACE_PACKAGE})

    async def prepare_agent_search(
        self,
        *,
        ctx: StepKernelCtx,
        query: str | None,
        source: PluginExternalSource | None,
    ) -> ExternalPluginSearchPlan:
        validated_query(query)
        repositories = tuple(
            repository
            for repository in _OFFICIAL_MARKETPLACES
            if source is None or repository.source is source
        )
        for repository in repositories:
            self._require_configured_source(repository)
        frozen_requirements = tuple(
            dict.fromkeys(
                requirement
                for repository in repositories
                for requirement in self._agent_requirements(
                    ctx, repository, archive=False
                )
            )
        )

        async def search(current: StepKernelCtx) -> ExternalPluginCatalogSnapshot:
            outcomes = []
            for repository in repositories:
                try:
                    body = await self._agent_manifest(
                        current, repository, frozen_requirements
                    )
                    entries = _marketplace_entries(repository, json.loads(body))
                    candidates = tuple(
                        candidate
                        for entry in entries
                        if (candidate := _entry_candidate(repository, entry))
                        is not None
                    )
                    outcomes.append(
                        (
                            repository,
                            _ProbeOutcome(
                                available=True, message=None, candidates=candidates
                            ),
                        )
                    )
                except PermissionError:
                    raise
                except (httpx.HTTPError, OSError, ValueError, TimeoutError):
                    outcomes.append(
                        (
                            repository,
                            _ProbeOutcome(
                                available=False,
                                message="Official marketplace discovery could not read its configured source.",
                                candidates=(),
                            ),
                        )
                    )
            sources = tuple(
                PluginExternalSourceStatusView(
                    source=selected,
                    available=any(
                        outcome.available
                        for repository, outcome in outcomes
                        if repository.source is selected
                    ),
                    installed_count=sum(
                        len(outcome.candidates)
                        for repository, outcome in outcomes
                        if repository.source is selected
                    ),
                    message=_join_messages(
                        *(
                            outcome.message
                            for repository, outcome in outcomes
                            if repository.source is selected
                        )
                    ),
                )
                for selected in sorted(
                    {repository.source for repository in repositories},
                    key=lambda value: value.value,
                )
            )
            return ExternalPluginCatalogSnapshot(
                sources=sources,
                candidates=tuple(
                    candidate
                    for _, outcome in outcomes
                    for candidate in outcome.candidates
                ),
            )

        return PreparedSourceSearch(
            owner=AcquisitionOwner.from_context(ctx),
            requirements=frozen_requirements,
            # The Host cache is not an Agent file, so nothing here aliases a file refusal.
            refusal_aliases=(),
            execute=search,
        )

    async def prepare_agent_package(
        self,
        *,
        ctx: StepKernelCtx,
        identity: SignedExternalPluginCandidateIdentity,
        candidate_id: PluginExternalCandidateId,
    ) -> ExternalPluginPackagePlan:
        if identity.kind is not PluginExternalCandidateKind.MARKETPLACE_PACKAGE:
            raise ValueError(
                "Marketplace acquisition requires a signed marketplace item"
            )
        repositories = tuple(
            repository
            for repository in _OFFICIAL_MARKETPLACES
            if repository.source is identity.source
            and identity.revision.startswith(_repository_key(repository) + ":")
        )
        if len(repositories) != 1:
            raise LookupError("The signed marketplace source is no longer configured")
        repository = repositories[0]
        self._require_configured_source(repository)
        requirements = self._agent_requirements(ctx, repository, archive=True)

        async def capture(current: StepKernelCtx) -> CapturedExternalPluginPackage:
            with anyio.fail_after(_MATERIALIZE_TIMEOUT_SECONDS):
                body = await self._agent_manifest(current, repository, requirements)
                entries = tuple(
                    entry
                    for entry in _marketplace_entries(repository, json.loads(body))
                    if _entry_revision(repository, entry) == identity.revision
                    and entry.name == identity.name
                    and _declared_version(entry.version) == identity.version
                )
                if len(entries) != 1 or entries[0].origin is None:
                    raise LookupError(
                        "The exact signed marketplace package is no longer listed"
                    )
                entry = entries[0]
                origin = entry.origin
                if origin is None:
                    raise ValueError("Marketplace item has no readable package source")
                _require_marketplace_url(httpx.URL(origin.archive_url))
                archive = await self._agent_fetch(
                    current,
                    origin.archive_url,
                    limit=_MARKETPLACE_ARCHIVE_LIMIT,
                    etag=None,
                    last_modified=None,
                    requirements=requirements,
                    path_prefix=origin.path_prefix,
                )
                if not isinstance(archive, _FetchedBody):
                    raise ValueError("Marketplace archive returned no package bytes")
                members = _package_archive_members(archive.content, origin=origin)
                package = self._package_archive.capture_agent_members(
                    root=self._extract_root / _repository_key(repository),
                    members=members,
                )
                if (
                    package.manifest.name != identity.name
                    or (
                        identity.version is not None
                        and package.manifest.version != identity.version
                    )
                    or (
                        identity.content_digest is not None
                        and package.content_digest != identity.content_digest
                    )
                ):
                    raise ValueError(
                        "Marketplace package changed after its signed observation"
                    )
                await current.require_permissions(
                    requirements, ownership=current.filesystem_ownership
                )
                return CapturedExternalPluginPackage(
                    candidate_id=candidate_id,
                    source=identity.source,
                    manifest=package.manifest,
                    content=package.content,
                    content_digest=package.content_digest,
                    admission_warnings=package.admission_warnings,
                )

        return PreparedSourcePackage(
            owner=AcquisitionOwner.from_context(ctx),
            requirements=requirements,
            # The Host cache is not an Agent file, so nothing here aliases a file refusal.
            refusal_aliases=(),
            execute=capture,
        )

    def _agent_requirements(
        self, ctx: StepKernelCtx, repository: _MarketplaceRepository, *, archive: bool
    ) -> tuple[PermissionRequirement, ...]:
        urls = (
            (repository.manifest_url, repository.archive_url)
            if archive
            else (repository.manifest_url,)
        )
        for url in urls:
            _require_marketplace_url(httpx.URL(url))
        return (
            source_requirement(
                ctx,
                identity="plugin-marketplace:" + _repository_key(repository),
                endpoint=repository.manifest_url,
            ),
            *(endpoint_requirement(ctx, url) for url in urls),
        )

    def _require_configured_source(self, repository: _MarketplaceRepository) -> None:
        """The frozen repository must still be a configured credential-free source."""

        if repository not in _OFFICIAL_MARKETPLACES:
            raise LookupError("The marketplace source is no longer configured")
        _require_marketplace_url(httpx.URL(repository.manifest_url))
        _require_marketplace_url(httpx.URL(repository.archive_url))

    async def _agent_manifest(
        self,
        ctx: StepKernelCtx,
        repository: _MarketplaceRepository,
        requirements: tuple[PermissionRequirement, ...],
    ) -> bytes:
        """Read or replace the Host cache only after the frozen source is current.

        The record lives in the Instance cache the Host already holds. It is
        not an Agent file, and a service whose current level is none refuses
        before that record is read, returned, or replaced.
        """

        self._require_configured_source(repository)
        async with ctx.authorized_execution(
            requirements, ownership=ctx.filesystem_ownership
        ):
            self._storage_guard()
            cached = await to_thread.run_sync(
                self._manifest_cache.load, repository.manifest_url
            )
        fetched = await self._agent_fetch(
            ctx,
            repository.manifest_url,
            limit=MARKETPLACE_MANIFEST_LIMIT,
            etag=cached.etag if cached is not None else None,
            last_modified=cached.last_modified if cached is not None else None,
            requirements=requirements,
        )
        if isinstance(fetched, _NotModified):
            if cached is None:
                raise ValueError(
                    "Marketplace returned 304 without a captured cache record"
                )
            async with ctx.authorized_execution(
                requirements, ownership=ctx.filesystem_ownership
            ):
                self._require_configured_source(repository)
                self._storage_guard()
                current = await to_thread.run_sync(
                    self._manifest_cache.load, repository.manifest_url
                )
                if current is None or current.body_digest != cached.body_digest:
                    raise ValueError(
                        "Marketplace returned 304 without a captured cache record"
                    )
                return current.content()
        async with ctx.authorized_execution(
            requirements, ownership=ctx.filesystem_ownership
        ):
            self._require_configured_source(repository)
            self._storage_guard()
            stored = await to_thread.run_sync(
                partial(
                    self._manifest_cache.store,
                    repository.manifest_url,
                    etag=fetched.etag,
                    last_modified=fetched.last_modified,
                    content=fetched.content,
                )
            )
            return stored.content()

    async def _agent_fetch(
        self,
        ctx: StepKernelCtx,
        url: str,
        *,
        limit: int,
        etag: str | None,
        last_modified: str | None,
        requirements: tuple[PermissionRequirement, ...],
        path_prefix: str | None = None,
    ) -> _FetchOutcome:
        headers = {}
        if etag is not None:
            headers["If-None-Match"] = etag
        if last_modified is not None:
            headers["If-Modified-Since"] = last_modified
        async with httpx.AsyncClient(
            timeout=_MARKETPLACE_TIMEOUT_SECONDS,
            follow_redirects=False,
            transport=self._transport,
        ) as client:
            destination = httpx.URL(url)
            for _ in range(6):
                _require_marketplace_url(destination)
                _require_archive_path(destination, path_prefix)
                obligations = tuple(
                    dict.fromkeys(
                        (*requirements, endpoint_requirement(ctx, str(destination)))
                    )
                )
                async with ctx.authorized_execution(
                    obligations, ownership=ctx.filesystem_ownership
                ):
                    self._storage_guard()
                    async with client.stream(
                        "GET", destination, headers=headers
                    ) as response:
                        if response.is_redirect:
                            location = response.headers.get("location")
                            if location is None:
                                raise ValueError(
                                    "Marketplace redirect has no destination"
                                )
                            destination = destination.join(location)
                            # Conditional validators are scoped to the exact original URL.
                            headers = {}
                            continue
                        if response.status_code == HTTPStatus.NOT_MODIFIED:
                            return _NotModified()
                        response.raise_for_status()
                        content = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(content) + len(chunk) > limit:
                                raise ValueError(
                                    "Marketplace response exceeds its size limit"
                                )
                            content.extend(chunk)
                        return _FetchedBody(
                            content=bytes(content),
                            etag=response.headers.get("etag"),
                            last_modified=response.headers.get("last-modified"),
                        )
            raise ValueError("Marketplace source exceeded its redirect bound")

    async def search(
        self,
        *,
        query: str | None,
        deadline: LocalDeadline,
    ) -> ExternalPluginCatalogSnapshot:
        self._storage_guard()
        del query  # This adapter has no server-side filtering; the caller filters.
        outcomes: dict[str, _ProbeOutcome] = {}

        async def _run(repository: _MarketplaceRepository) -> None:
            budget = deadline.remaining_seconds(time.monotonic())
            with anyio.move_on_after(budget):
                outcomes[repository.manifest_url] = await self._probe_repository(
                    repository
                )

        async with anyio.create_task_group() as task_group:
            for repository in _OFFICIAL_MARKETPLACES:
                task_group.start_soon(_run, repository)

        for repository in _OFFICIAL_MARKETPLACES:
            if repository.manifest_url not in outcomes:
                outcomes[repository.manifest_url] = _ProbeOutcome(
                    available=False,
                    message="External Plugin source search exceeded its bounded deadline.",
                    candidates=(),
                )

        sources: list[PluginExternalSourceStatusView] = []
        candidates: list[ExternalPluginCandidate] = []
        for source in sorted(_OWNED_SOURCES, key=lambda value: value.value):
            repositories = tuple(
                repository
                for repository in _OFFICIAL_MARKETPLACES
                if repository.source is source
            )
            per_source_outcomes = tuple(
                outcomes[repository.manifest_url] for repository in repositories
            )
            sources.append(
                PluginExternalSourceStatusView(
                    source=source,
                    available=any(outcome.available for outcome in per_source_outcomes),
                    installed_count=sum(
                        len(outcome.candidates) for outcome in per_source_outcomes
                    ),
                    message=_join_messages(
                        *(outcome.message for outcome in per_source_outcomes)
                    ),
                )
            )
            for outcome in per_source_outcomes:
                candidates.extend(outcome.candidates)
        return ExternalPluginCatalogSnapshot(
            sources=tuple(sources),
            candidates=tuple(candidates),
        )

    async def materialize(
        self,
        candidate: ExternalPluginCandidate,
    ) -> ExternalPluginCandidate:
        if candidate.status is not PluginExternalCandidateStatus.CHECKED_AT_IMPORT:
            raise ValueError(
                "Only a checked-at-import marketplace candidate is materialized; "
                f"candidate_id={candidate.candidate_id!r} "
                f"status={candidate.status.value!r}"
            )
        _, entry = await self._entry_for(candidate)
        origin = entry.origin
        if origin is None:
            raise ValueError(
                "Marketplace entry has no readable package source; "
                f"candidate_id={candidate.candidate_id!r}"
            )
        lock = self._archive_locks.setdefault(origin.archive_url, anyio.Lock())
        async with lock:
            root = await self._extracted_package_root(candidate, origin)
            try:
                package = await to_thread.run_sync(self._package_archive.build, root)
            except (OSError, ValueError) as error:
                # The archive authority names Host paths; they stay in this
                # log and the caller learns only which entry did not build.
                logger.warning(
                    "[external-catalog] marketplace package does not build; "
                    "entry={entry} root={root} reason={reason}",
                    entry=candidate.name,
                    root=root,
                    reason=_excerpt(str(error)),
                )
                raise ValueError(
                    "Marketplace package does not build as a Plugin package; "
                    f"entry={candidate.name!r} candidate_id={candidate.candidate_id!r}"
                ) from error
        declared_version = _declared_version(entry.version)
        if package.manifest.name != candidate.name or (
            declared_version is not None
            and package.manifest.version != declared_version
        ):
            raise ValueError(
                "Marketplace package does not match its entry; "
                f"candidate_id={candidate.candidate_id!r} "
                f"entry={candidate.name!r}@{declared_version!r} "
                f"package={package.manifest.name!r}@{package.manifest.version!r}"
            )
        return candidate.model_copy(
            update={
                "root": root,
                "version": package.manifest.version,
                "description": package.manifest.description,
                "content_digest": package.content_digest,
                "status": PluginExternalCandidateStatus.READY,
                "enabled": True,
            }
        )

    async def _extracted_package_root(
        self,
        candidate: ExternalPluginCandidate,
        origin: _EntryOrigin,
    ) -> Path:
        try:
            with anyio.fail_after(_MATERIALIZE_TIMEOUT_SECONDS):
                async with self._client() as client:
                    root = await self._fetch_and_extract_archive(client, origin)
        except TimeoutError as error:
            raise LookupError(
                "Marketplace package could not be read within its bound; "
                f"entry={candidate.name!r} candidate_id={candidate.candidate_id!r}"
            ) from error
        except (httpx.HTTPError, OSError, tarfile.TarError) as error:
            logger.warning(
                "[external-catalog] marketplace archive could not be read; "
                "archive={archive} reason={reason}",
                archive=origin.archive_url,
                reason=_excerpt(str(error)),
            )
            raise LookupError(
                "Marketplace package archive could not be read; "
                f"entry={candidate.name!r} candidate_id={candidate.candidate_id!r}"
            ) from error
        return root

    async def _entry_for(
        self,
        candidate: ExternalPluginCandidate,
    ) -> tuple[_MarketplaceRepository, _MarketplaceEntry]:
        for repository in _OFFICIAL_MARKETPLACES:
            if repository.source is not candidate.source:
                continue
            cached = await to_thread.run_sync(
                self._manifest_cache.load, repository.manifest_url
            )
            if cached is None:
                continue
            for entry in _marketplace_entries(repository, json.loads(cached.body)):
                if (
                    entry.name == candidate.name
                    and _entry_revision(repository, entry) == candidate.revision
                ):
                    return repository, entry
        raise LookupError(
            "External Plugin candidate is no longer listed by its marketplace; "
            f"candidate_id={candidate.candidate_id!r}"
        )

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=_MARKETPLACE_TIMEOUT_SECONDS,
            follow_redirects=True,
            transport=self._transport,
        )

    async def _probe_repository(
        self,
        repository: _MarketplaceRepository,
    ) -> _ProbeOutcome:
        try:
            async with self._client() as client:
                manifest_bytes = await self._fetch_manifest(client, repository)
            manifest = json.loads(manifest_bytes.decode("utf-8"))
            entries = _marketplace_entries(repository, manifest)
        except (
            httpx.HTTPError,
            OSError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            ValueError,
        ) as error:
            return _ProbeOutcome(
                available=False,
                message=(
                    "Official marketplace discovery failed; "
                    f"reason={_excerpt(str(error))}"
                ),
                candidates=(),
            )
        if not entries:
            return _ProbeOutcome(
                available=True,
                message="Official marketplace has no listed Plugin entries.",
                candidates=(),
            )
        candidates: list[ExternalPluginCandidate] = []
        invalid_count = 0
        for entry in entries:
            candidate = _entry_candidate(repository, entry)
            if candidate is None:
                invalid_count += 1
                continue
            candidates.append(candidate)
        message = (
            f"{invalid_count} marketplace entries could not be read as candidates."
            if invalid_count
            else None
        )
        return _ProbeOutcome(
            available=True, message=message, candidates=tuple(candidates)
        )

    async def _fetch_manifest(
        self,
        client: httpx.AsyncClient,
        repository: _MarketplaceRepository,
    ) -> bytes:
        cached = await to_thread.run_sync(
            self._manifest_cache.load, repository.manifest_url
        )
        outcome = await _fetch_bounded(
            client,
            repository.manifest_url,
            limit=MARKETPLACE_MANIFEST_LIMIT,
            etag=cached.etag if cached is not None else None,
            last_modified=cached.last_modified if cached is not None else None,
        )
        self._storage_guard()
        if isinstance(outcome, _NotModified):
            if cached is None:
                raise ValueError(
                    "marketplace manifest reported 304 Not Modified with no "
                    "prior cached fetch"
                )
            return cached.content()
        stored = await to_thread.run_sync(
            partial(
                self._manifest_cache.store,
                repository.manifest_url,
                etag=outcome.etag,
                last_modified=outcome.last_modified,
                content=outcome.content,
            )
        )
        return stored.content()

    async def _fetch_and_extract_archive(
        self,
        client: httpx.AsyncClient,
        origin: _EntryOrigin,
    ) -> Path:
        cache_key = f"{origin.archive_url}\x00{origin.package_path.as_posix()}"
        cached = self._archive_cache.get(cache_key)
        outcome = await _fetch_bounded(
            client,
            origin.archive_url,
            limit=_MARKETPLACE_ARCHIVE_LIMIT,
            etag=cached.etag if cached is not None else None,
            last_modified=cached.last_modified if cached is not None else None,
            path_prefix=origin.path_prefix,
        )
        self._storage_guard()
        if isinstance(outcome, _NotModified):
            if cached is None:
                raise ValueError(
                    "marketplace archive reported 304 Not Modified with no "
                    "prior cached extraction"
                )
            return cached.extracted_root
        body_digest = sha256(outcome.content).hexdigest()
        extracted_root = await to_thread.run_sync(
            partial(
                self._extract_marketplace_archive,
                outcome.content,
                origin=origin,
                body_digest=body_digest,
            )
        )
        self._archive_cache[cache_key] = _CachedArchiveFetch(
            etag=outcome.etag,
            last_modified=outcome.last_modified,
            body_digest=body_digest,
            extracted_root=extracted_root,
        )
        return extracted_root

    def _extract_marketplace_archive(
        self,
        archive_bytes: bytes,
        *,
        origin: _EntryOrigin,
        body_digest: str,
    ) -> Path:
        """Extract exactly the entry's package directory and return its root.

        The directory is keyed by a digest of the archive URL and package path,
        and by the body digest, so a root earlier candidates were built from is
        never rewritten in place.
        """

        self._storage_guard()
        key = sha256(
            f"{origin.archive_url}\x00{origin.package_path.as_posix()}".encode()
        ).hexdigest()[:16]
        root = self._extract_root / f"marketplace-{key}-{body_digest[:16]}"
        if root.is_dir():
            return root.resolve()
        staging = self._extract_root / f"staging-{key}-{uuid.uuid4().hex}"
        make_directories(staging)
        found = False
        with tarfile.open(fileobj=BytesIO(archive_bytes), mode="r:gz") as archive:
            for member, relative in _package_members(archive, origin):
                found = True
                self._storage_guard()
                destination = staging.joinpath(*relative)
                if member.isdir():
                    make_directories(destination)
                    continue
                make_directories(destination.parent)
                destination.write_bytes(_member_bytes(archive, member))
        if not found:
            raise ValueError(
                "Marketplace package path is not in its repository archive"
            )
        self._storage_guard()
        staging.rename(root)
        return root.resolve()


def open_github_marketplace_source(
    package_archive: PluginPackageArchive,
    *,
    extract_root: Path,
    manifest_cache_area: CacheArea,
    storage_guard: Callable[[], None],
    transport: httpx.AsyncBaseTransport | None = None,
) -> GithubMarketplaceCatalogSource:
    """Compose the source with its manifest records held in `manifest_cache_area`."""

    return GithubMarketplaceCatalogSource(
        package_archive,
        transport=transport,
        extract_root=extract_root,
        manifest_cache=hold_manifest_cache(
            manifest_cache_area,
            configured_urls=MARKETPLACE_MANIFEST_URLS,
            body_limit=MARKETPLACE_MANIFEST_LIMIT,
            storage_guard=storage_guard,
        ),
        storage_guard=storage_guard,
    )


def _repository_key(repository: _MarketplaceRepository) -> str:
    return sha256(repository.manifest_url.encode("utf-8")).hexdigest()[:32]


def _require_marketplace_url(url: httpx.URL) -> None:
    if (
        url.scheme != "https"
        or url.host
        not in {"raw.githubusercontent.com", "codeload.github.com", "github.com"}
        or url.username
        or url.password
        or url.fragment
        or url.port not in {None, 443}
    ):
        raise ValueError(
            "Official marketplace destination must remain credential-free GitHub HTTPS"
        )


def _require_archive_path(url: httpx.URL, path_prefix: str | None) -> None:
    """An archive of an entry's own repository must stay in that repository."""

    if path_prefix is not None and not url.path.lower().startswith(path_prefix):
        raise ValueError("Marketplace archive moved outside its repository")


def _member_bytes(archive: tarfile.TarFile, member: tarfile.TarInfo) -> bytes:
    stream = archive.extractfile(member)
    if stream is None:
        raise ValueError("Marketplace member has no bytes")
    with stream:
        content = stream.read(_MARKETPLACE_MEMBER_LIMIT + 1)
    if len(content) > _MARKETPLACE_MEMBER_LIMIT:
        raise ValueError("Marketplace member exceeds its size limit")
    return content


def _package_members(
    archive: tarfile.TarFile, origin: _EntryOrigin
) -> Iterator[tuple[tarfile.TarInfo, tuple[str, ...]]]:
    """Yield the bounded ordinary members of exactly the origin's package directory.

    Each is paired with its path relative to that directory. Every member's
    path is checked, whichever subtree it belongs to; only directories and
    regular files inside the package directory are accepted; and an entry that
    pins a commit is refused unless the archive's own header carries it.
    """

    root = origin.archive_root
    scope = origin.package_path.parts
    scanned = 0
    scanned_bytes = 0
    selected = 0
    selected_bytes = 0
    verified = False
    for member in archive:
        scanned += 1
        scanned_bytes += max(member.size, 0)
        if (
            scanned > _MARKETPLACE_SCAN_ENTRY_LIMIT
            or scanned_bytes > _MARKETPLACE_SCAN_BYTES_LIMIT
        ):
            raise ValueError("Marketplace archive exceeds its expansion bound")
        if not verified:
            verified = True
            pinned = origin.pinned_commit
            comment = archive.pax_headers.get("comment")
            if pinned is not None and (
                comment is None or comment.lower() != pinned.lower()
            ):
                raise ValueError(
                    "Marketplace archive does not carry the commit its entry pins"
                )
        parts = PurePosixPath(member.name).parts
        if (
            not parts
            or member.name.startswith("/")
            or "\\" in member.name
            or ".." in parts
        ):
            raise ValueError("Marketplace archive contains an unsafe path")
        if root is None:
            root = parts[0]
        elif parts[0] != root:
            if origin.archive_root is None:
                raise ValueError(
                    "Marketplace archive has more than one top-level directory"
                )
            continue
        if parts[: 1 + len(scope)] != (root, *scope):
            continue
        relative = parts[1 + len(scope) :]
        if not relative:
            continue
        selected += 1
        if selected > _MARKETPLACE_PACKAGE_ENTRY_LIMIT:
            raise ValueError("Marketplace package has too many members")
        if member.isdir():
            yield member, relative
            continue
        if not member.isfile():
            raise ValueError("Marketplace package contains a non-file entry")
        if member.size > _MARKETPLACE_MEMBER_LIMIT:
            raise ValueError("Marketplace member exceeds its size limit")
        selected_bytes += member.size
        if selected_bytes > _MARKETPLACE_EXTRACTED_LIMIT:
            raise ValueError("Marketplace package exceeds its content limit")
        yield member, relative


def _package_archive_members(
    archive_bytes: bytes, *, origin: _EntryOrigin
) -> Mapping[str, bytes]:
    """Capture bounded ordinary members from exactly the entry's package directory."""

    members: dict[str, bytes] = {}
    with tarfile.open(fileobj=BytesIO(archive_bytes), mode="r:gz") as archive:
        for member, relative in _package_members(archive, origin):
            if member.isdir():
                continue
            name = "/".join(relative)
            if name in members or len(members) >= 4096:
                raise ValueError(
                    "Marketplace package has duplicate or too many members"
                )
            members[name] = _member_bytes(archive, member)
    if not members:
        raise ValueError("Marketplace package path is not in its repository archive")
    return members


def _entry_revision(
    repository: _MarketplaceRepository, entry: _MarketplaceEntry
) -> str:
    seed = f"{repository.manifest_url}\x00{entry.fingerprint}"
    return _repository_key(repository) + ":" + sha256(seed.encode("utf-8")).hexdigest()


def _entry_candidate(
    repository: _MarketplaceRepository,
    entry: _MarketplaceEntry,
) -> ExternalPluginCandidate | None:
    try:
        name = PluginName(entry.name)
    except ValueError:
        return None
    supported = entry.origin is not None
    revision = _entry_revision(repository, entry)
    origin = entry.origin
    return ExternalPluginCandidate(
        candidate_id=PluginExternalCandidateId(
            f"{repository.source.value}:{sha256(revision.encode()).hexdigest()[:32]}"
        ),
        source=repository.source,
        kind=PluginExternalCandidateKind.MARKETPLACE_PACKAGE,
        root=None,
        name=name,
        version=_declared_version(entry.version),
        description=entry.description or "",
        content_digest=None,
        revision=revision,
        enabled=supported,
        status=(
            PluginExternalCandidateStatus.CHECKED_AT_IMPORT
            if supported
            else PluginExternalCandidateStatus.UNSUPPORTED
        ),
        reason=entry.reason,
        display_name=entry.display_name,
        author=entry.author,
        homepage=entry.homepage,
        repository=origin.repository_url if origin is not None else None,
        source_path=(
            origin.package_path.as_posix()
            if origin is not None and origin.package_path.parts
            else None
        ),
        category=entry.category,
        search_terms=(entry.category,) if entry.category else (),
    )


def _declared_version(value: str | None) -> PluginVersion | None:
    if value is None:
        return None
    try:
        return PluginVersion(value)
    except ValueError:
        return None


@dataclass(frozen=True)
class _SourceOutcome:
    origin: _EntryOrigin | None
    reason: PluginExternalCandidateReason | None


def _package_path(
    raw_path: object,
) -> tuple[Path | None, PluginExternalCandidateReason | None]:
    if not isinstance(raw_path, str):
        return None, PluginExternalCandidateReason.INVALID_SOURCE
    relative = Path(raw_path)
    if "\\" in raw_path or relative.is_absolute() or ".." in relative.parts:
        return None, PluginExternalCandidateReason.UNSAFE_SOURCE_PATH
    if not relative.parts:
        return None, PluginExternalCandidateReason.INVALID_SOURCE
    return relative, None


def _local_source(
    repository: _MarketplaceRepository, raw_path: object
) -> _SourceOutcome:
    relative, reason = _package_path(raw_path)
    if relative is None:
        return _SourceOutcome(None, reason)
    return _SourceOutcome(
        _EntryOrigin(
            archive_url=repository.archive_url,
            archive_root=repository.archive_root,
            package_path=relative,
            repository_url=repository.repository_url,
            path_prefix=None,
            pinned_commit=None,
        ),
        None,
    )


def _github_slug(
    raw_source: Mapping[str, object], kind: object
) -> tuple[str, str] | PluginExternalCandidateReason:
    """The owner and repository a GitHub-hosted source names, or why it names none."""

    if kind == "github":
        repo = raw_source.get("repo")
        if not isinstance(repo, str):
            return PluginExternalCandidateReason.INVALID_SOURCE
        parts = repo.split("/")
    else:
        url = raw_source.get("url")
        if not isinstance(url, str):
            return PluginExternalCandidateReason.INVALID_SOURCE
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            return PluginExternalCandidateReason.INVALID_SOURCE
        if (
            parsed.scheme != "https"
            or (parsed.hostname or "").lower() != "github.com"
            or parsed.username is not None
            or parsed.password is not None
            or port not in {None, 443}
        ):
            return PluginExternalCandidateReason.UNSUPPORTED_SOURCE_HOST
        if parsed.query or parsed.fragment:
            return PluginExternalCandidateReason.INVALID_SOURCE
        parts = parsed.path.strip("/").removesuffix(".git").split("/")
    if len(parts) != 2 or not all(
        _GITHUB_NAME.fullmatch(part) and part not in {".", ".."} for part in parts
    ):
        return PluginExternalCandidateReason.INVALID_SOURCE
    return parts[0], parts[1]


def _github_source(raw_source: Mapping[str, object], kind: object) -> _SourceOutcome:
    slug = _github_slug(raw_source, kind)
    if isinstance(slug, PluginExternalCandidateReason):
        return _SourceOutcome(None, slug)
    owner, repo = slug
    package_path = Path()
    if kind == "git-subdir":
        resolved, reason = _package_path(raw_source.get("path"))
        if resolved is None:
            return _SourceOutcome(None, reason)
        package_path = resolved
    sha = raw_source.get("sha")
    ref = raw_source.get("ref")
    if sha is not None and not (
        isinstance(sha, str) and _GIT_COMMIT.fullmatch(sha) is not None
    ):
        return _SourceOutcome(None, PluginExternalCandidateReason.INVALID_SOURCE)
    if ref is not None and not (
        isinstance(ref, str)
        and _GIT_REF.fullmatch(ref) is not None
        and ".." not in ref
        and not ref.endswith(("/", ".lock"))
    ):
        return _SourceOutcome(None, PluginExternalCandidateReason.INVALID_SOURCE)
    # A pinned commit wins over a ref; with neither, the default branch.
    archive_ref = (
        sha if isinstance(sha, str) else ref if isinstance(ref, str) else "HEAD"
    )
    return _SourceOutcome(
        _EntryOrigin(
            archive_url=(
                f"https://codeload.github.com/{owner}/{repo}/tar.gz/"
                f"{quote(archive_ref, safe='/')}"
            ),
            archive_root=None,
            package_path=package_path,
            repository_url=f"https://github.com/{owner}/{repo}",
            path_prefix=f"/{owner}/{repo}/tar.gz/".lower(),
            pinned_commit=sha if isinstance(sha, str) else None,
        ),
        None,
    )


def _entry_source(
    repository: _MarketplaceRepository, raw_source: object
) -> _SourceOutcome:
    if isinstance(raw_source, str):
        return _local_source(repository, raw_source)
    if not isinstance(raw_source, Mapping):
        return _SourceOutcome(None, PluginExternalCandidateReason.INVALID_SOURCE)
    kind = raw_source.get("source")
    if kind == "local":
        return _local_source(repository, raw_source.get("path"))
    if kind in {"git-subdir", "url", "github"}:
        return _github_source(
            {str(key): value for key, value in raw_source.items()}, kind
        )
    return _SourceOutcome(None, PluginExternalCandidateReason.UNSUPPORTED_SOURCE_KIND)


def _text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()[:_LINK_LIMIT]
    return None


def _author_name(value: object) -> str | None:
    if isinstance(value, Mapping):
        return _text(value.get("name"))
    return _text(value)


def _display_name(raw_plugin: Mapping[str, object]) -> str | None:
    interface = raw_plugin.get("interface")
    if isinstance(interface, Mapping):
        return _text(interface.get("displayName"))
    return _text(raw_plugin.get("displayName"))


def _classify_marketplace_entry(
    repository: _MarketplaceRepository, raw_plugin: object
) -> _MarketplaceEntry | None:
    if not isinstance(raw_plugin, Mapping):
        return None
    name = raw_plugin.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    description = raw_plugin.get("description")
    category = raw_plugin.get("category")
    version = raw_plugin.get("version")
    source = _entry_source(repository, raw_plugin.get("source"))
    return _MarketplaceEntry(
        fingerprint=json.dumps(raw_plugin, sort_keys=True, separators=(",", ":")),
        name=name.strip(),
        description=(
            description.strip()
            if isinstance(description, str) and description.strip()
            else None
        ),
        category=(
            category.strip() if isinstance(category, str) and category.strip() else None
        ),
        version=version.strip()
        if isinstance(version, str) and version.strip()
        else None,
        origin=source.origin,
        reason=source.reason,
        display_name=_display_name(
            {str(key): value for key, value in raw_plugin.items()}
        ),
        author=_author_name(raw_plugin.get("author")),
        homepage=web_link(raw_plugin.get("homepage")),
    )


def _marketplace_entries(
    repository: _MarketplaceRepository, payload: object
) -> tuple[_MarketplaceEntry, ...]:
    if not isinstance(payload, Mapping):
        raise ValueError("marketplace manifest must be an object")
    raw_plugins = payload.get("plugins")
    if not isinstance(raw_plugins, list):
        raise ValueError("marketplace manifest has no plugins list")
    entries: list[_MarketplaceEntry] = []
    for raw_plugin in raw_plugins:
        entry = _classify_marketplace_entry(repository, raw_plugin)
        if entry is not None:
            entries.append(entry)
    return tuple(entries)


async def _fetch_bounded(
    client: httpx.AsyncClient,
    url: str,
    *,
    limit: int,
    etag: str | None,
    last_modified: str | None,
    path_prefix: str | None = None,
) -> _FetchOutcome:
    """Fetch `url`, conditional on a prior cached `etag`/`last_modified`.

    Returns `_NotModified()` on a `304` (the caller's cached body is still
    current) or `_FetchedBody` carrying the new body and its own validators
    on a `200`. The body is read as a stream and refused as soon as it passes
    `limit`, so an oversized response is never held whole. A redirect may not
    leave GitHub, nor, with `path_prefix`, the entry's own repository.
    """
    headers: dict[str, str] = {}
    if etag is not None:
        headers["If-None-Match"] = etag
    if last_modified is not None:
        headers["If-Modified-Since"] = last_modified
    async with client.stream("GET", url, headers=headers) as response:
        _require_marketplace_host(response)
        _require_archive_path(response.url, path_prefix)
        if response.status_code == HTTPStatus.NOT_MODIFIED:
            return _NotModified()
        response.raise_for_status()
        declared = response.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            raise ValueError(f"marketplace fetch exceeds the size limit; url={url!r}")
        content = bytearray()
        async for chunk in response.aiter_bytes():
            if len(content) + len(chunk) > limit:
                raise ValueError(
                    f"marketplace fetch exceeds the size limit; url={url!r}"
                )
            content.extend(chunk)
        return _FetchedBody(
            content=bytes(content),
            etag=response.headers.get("etag"),
            last_modified=response.headers.get("last-modified"),
        )


def _require_marketplace_host(response: httpx.Response) -> None:
    if response.url.host not in {
        "raw.githubusercontent.com",
        "codeload.github.com",
        "github.com",
    }:
        raise ValueError("official marketplace redirected outside GitHub")


def _excerpt(value: str) -> str:
    return value[:_OUTPUT_EXCERPT_LENGTH]


def _join_messages(*messages: str | None) -> str | None:
    present = tuple(message for message in messages if message is not None)
    if not present:
        return None
    return " ".join(present)


__all__ = [
    "MARKETPLACE_MANIFEST_LIMIT",
    "MARKETPLACE_MANIFEST_URLS",
    "GithubMarketplaceCatalogSource",
    "open_github_marketplace_source",
]
