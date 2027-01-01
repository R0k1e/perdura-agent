"""Installed Claude Code/Codex CLI catalog source.

Reads `claude plugin list --json` / `codex plugin list --json` when the
vendor CLI is present. Owns only `PluginExternalSource.CLAUDE_CODE` and
`PluginExternalSource.CODEX`, and reports them unavailable when the CLI
binary is absent — it no longer falls back to fetching a marketplace itself.
Marketplace candidates for the same two source values come from the
separate, always-available
`perdura.infra.plugin.external_catalog.github_marketplace_source.GithubMarketplaceCatalogSource`
adapter; `CompositeExternalPluginCatalog` merges both adapters' health and
candidates per source, so a CLI-absent Host still sees marketplace
candidates.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import anyio
from perdura.abi.execution.context import FilesystemTargetPort, StepKernelCtx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.external import (
    PluginExternalCandidateId,
    PluginExternalCandidateKind,
    PluginExternalCandidateReason,
    PluginExternalCandidateStatus,
    PluginExternalSource,
    PluginExternalSourceStatusView,
)
from perdura.abi.plugin.host_cli import HostCliExecutorPort
from perdura.abi.plugin.permission import (
    FilesystemRefusalAliases,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.app.plugin.external import (
    CapturedExternalPluginPackage,
    ExternalPluginCandidate,
    ExternalPluginCatalogSnapshot,
    ExternalPluginPackagePlan,
    ExternalPluginSearchPlan,
)
from perdura.app.plugin.package import PluginPackageArchive, PortablePluginPackage
from perdura.infra.plugin.external_catalog.candidate_signing import (
    SignedExternalPluginCandidateIdentity,
)
from perdura.infra.plugin.external_catalog.preparation import (
    AcquisitionOwner,
    PreparedSourcePackage,
    PreparedSourceSearch,
    prepare_host_access,
    source_requirement,
    validated_query,
    web_link,
)
from perdura.infra.process.host_cli import HostCliExecutableUnavailable
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import ProcessBrokerError
from pydantic import BaseModel, ConfigDict

_DISCOVERY_TIMEOUT_SECONDS = 10.0
_OUTPUT_EXCERPT_LENGTH = 240
_MAX_DISCOVERY_BYTES = 4 * 1024 * 1024


_OWNED_SOURCES_ORDERED = (
    PluginExternalSource.CLAUDE_CODE,
    PluginExternalSource.CODEX,
)
_OWNED_SOURCES = frozenset(_OWNED_SOURCES_ORDERED)


class _ProbeResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    source: PluginExternalSource
    available: bool
    entries: tuple[Mapping[str, object], ...] = ()
    message: str | None = None


class _CliCommand(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    source: PluginExternalSource
    executable: str | None


@dataclass(frozen=True)
class _ConfiguredCliSources:
    commands: tuple[_CliCommand, ...]
    requirements: tuple[PermissionRequirement, ...]
    aliases: FilesystemRefusalAliases
    targets: tuple[FilesystemTargetPort, ...]


class InstalledCliCatalogSource:
    """Resolve vendor CLI inventory into ephemeral external Plugin candidates."""

    def __init__(
        self,
        package_archive: PluginPackageArchive,
        process_registry: ProcessRegistry,
        *,
        host_cli: HostCliExecutorPort | None = None,
    ) -> None:
        self._package_archive = package_archive
        self._process_registry = process_registry
        self._host_cli = host_cli
        self._host_home = Path.home()

    @property
    def owned_sources(self) -> frozenset[PluginExternalSource]:
        return _OWNED_SOURCES

    @property
    def candidate_kinds(self) -> frozenset[PluginExternalCandidateKind]:
        return frozenset({PluginExternalCandidateKind.INSTALLED})

    async def prepare_agent_search(
        self,
        *,
        ctx: StepKernelCtx,
        query: str | None,
        source: PluginExternalSource | None,
    ) -> ExternalPluginSearchPlan:
        validated_query(query)
        sources = tuple(
            item for item in _OWNED_SOURCES_ORDERED if source is None or item is source
        )
        executor = self._require_host_cli()
        configured = await self._prepare_cli_sources(ctx, sources)

        async def search(current: StepKernelCtx) -> ExternalPluginCatalogSnapshot:
            views = []
            candidates = []
            for command in configured.commands:
                selected, executable = command.source, command.executable
                if executable is None:
                    probe = _ProbeResult(
                        source=selected,
                        available=False,
                        message="Vendor CLI is not available on this Host.",
                    )
                else:
                    for target in configured.targets:
                        target.observe_route()
                    probe = await self._probe_authorized_cli(
                        current, executor, selected, executable, configured
                    )
                invalid = 0
                for entry in probe.entries:
                    try:
                        await current.require_permissions(
                            configured.requirements,
                            refusal_aliases=configured.aliases,
                            ownership=current.filesystem_ownership,
                        )
                        candidate, _ = await self._capture_agent_entry(
                            current, selected, entry
                        )
                    except PermissionError:
                        raise
                    except (OSError, ValueError):
                        invalid += 1
                        continue
                    candidates.append(candidate)
                views.append(
                    PluginExternalSourceStatusView(
                        source=selected,
                        available=probe.available,
                        installed_count=len(probe.entries),
                        message=_merge_messages(
                            probe.message,
                            None
                            if invalid == 0
                            else f"{invalid} installed Plugin entries could not be read as packages.",
                        ),
                    )
                )
            return ExternalPluginCatalogSnapshot(
                sources=tuple(views), candidates=tuple(candidates)
            )

        return PreparedSourceSearch(
            owner=AcquisitionOwner.from_context(ctx),
            requirements=configured.requirements,
            refusal_aliases=configured.aliases,
            execute=search,
            resources=configured.targets,
        )

    async def prepare_agent_package(
        self,
        *,
        ctx: StepKernelCtx,
        identity: SignedExternalPluginCandidateIdentity,
        candidate_id: PluginExternalCandidateId,
    ) -> ExternalPluginPackagePlan:
        if (
            identity.kind is not PluginExternalCandidateKind.INSTALLED
            or identity.source not in self.owned_sources
        ):
            raise ValueError("Installed Plugin acquisition requires its signed source")
        configured = await self._prepare_cli_sources(ctx, (identity.source,))
        executor = self._require_host_cli()
        executable = configured.commands[0].executable
        if executable is None:
            for target in configured.targets:
                target.close()
            raise LookupError("The signed installed Plugin source is unavailable")

        async def capture(current: StepKernelCtx) -> CapturedExternalPluginPackage:
            probe = await self._probe_authorized_cli(
                current, executor, identity.source, executable, configured
            )
            selected = []
            for entry in probe.entries:
                target = await current.prepare_host_resource_target(
                    str(_entry_spelling(entry, self._host_home)),
                    required_access=FileAccess.READ_ONLY,
                    extent=FilesystemObjectExtent.DIRECTORY,
                )
                try:
                    revision = _installed_revision(entry, Path(target.canonical_path))
                    if revision == identity.revision:
                        selected.append(entry)
                finally:
                    target.close()
            if len(selected) != 1:
                raise LookupError(
                    "Signed installed Plugin item is no longer unique at its exact source"
                )
            await current.require_permissions(
                configured.requirements,
                refusal_aliases=configured.aliases,
                ownership=current.filesystem_ownership,
            )
            candidate, package = await self._capture_agent_entry(
                current, identity.source, selected[0]
            )
            if (
                candidate.name,
                candidate.version,
                candidate.revision,
                candidate.content_digest,
            ) != (
                identity.name,
                identity.version,
                identity.revision,
                identity.content_digest,
            ) or candidate.status is not PluginExternalCandidateStatus.READY:
                raise ValueError(
                    "Installed Plugin package changed after its signed observation"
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
            requirements=configured.requirements,
            refusal_aliases=configured.aliases,
            execute=capture,
            resources=configured.targets,
        )

    async def _prepare_cli_sources(
        self, ctx: StepKernelCtx, sources: tuple[PluginExternalSource, ...]
    ) -> _ConfiguredCliSources:
        executor = self._require_host_cli()
        with ExitStack() as cleanup:
            commands = []
            requirements = []
            aliases = []
            targets = []
            for selected in sources:
                name = (
                    "claude"
                    if selected is PluginExternalSource.CLAUDE_CODE
                    else "codex"
                )
                try:
                    executable = executor.resolve(name)
                    environment = executor.execution_environment(
                        instance_id=ctx.instance_id, context_id=ctx.context_id
                    )
                except HostCliExecutableUnavailable:
                    commands.append(_CliCommand(source=selected, executable=None))
                    requirements.append(
                        source_requirement(
                            ctx,
                            identity=f"plugin-installed:{selected.value}",
                            endpoint=f"host-cli:{name}",
                        )
                    )
                    continue
                target, read, related = await prepare_host_access(
                    ctx, executable, access=FileAccess.READ_ONLY
                )
                cleanup.callback(target.close)
                targets.append(target)
                canonical = target.canonical_path
                commands.append(_CliCommand(source=selected, executable=canonical))
                requirements.extend(
                    (
                        source_requirement(
                            ctx,
                            identity=f"plugin-installed:{selected.value}",
                            endpoint=canonical,
                        ),
                        PermissionRequirement(
                            object=environment, level=PermissionLevel.READ_WRITE
                        ),
                        read,
                    )
                )
                aliases.extend(related)
            result = _ConfiguredCliSources(
                commands=tuple(commands),
                requirements=tuple(dict.fromkeys(requirements)),
                aliases=tuple(aliases),
                targets=tuple(targets),
            )
            cleanup.pop_all()
            return result

    def _require_host_cli(self) -> HostCliExecutorPort:
        if self._host_cli is None:
            raise ValueError(
                "Installed Plugin source requires its configured Host CLI executor"
            )
        return self._host_cli

    async def _probe_authorized_cli(
        self,
        ctx: StepKernelCtx,
        executor: HostCliExecutorPort,
        source: PluginExternalSource,
        executable: str,
        configured: _ConfiguredCliSources,
    ) -> _ProbeResult:
        async with ctx.authorized_execution(
            configured.requirements,
            refusal_aliases=configured.aliases,
            ownership=ctx.filesystem_ownership,
        ):
            for target in configured.targets:
                target.observe_route()
            try:
                return await self._probe_frozen_cli(executor, source, executable)
            except PermissionError:
                raise
            except (OSError, ValueError, TimeoutError, ProcessBrokerError):
                return _ProbeResult(
                    source=source,
                    available=False,
                    message="Vendor Plugin discovery could not read its configured CLI source.",
                )

    async def _probe_frozen_cli(
        self,
        executor: HostCliExecutorPort,
        source: PluginExternalSource,
        executable: str,
    ) -> _ProbeResult:
        process = await executor.spawn(
            (executable, "plugin", "list", "--json"),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        size = 0

        def bounded(chunk: bytes) -> None:
            nonlocal size
            size += len(chunk)
            if size > _MAX_DISCOVERY_BYTES:
                raise ValueError("Vendor Plugin discovery exceeds its output limit")

        try:
            completed = await process.communicate(
                timeout=_DISCOVERY_TIMEOUT_SECONDS, on_stdout=bounded, on_stderr=bounded
            )
        finally:
            with anyio.CancelScope(shield=True):
                await process.terminate(grace_s=1.0)
        if completed.returncode != 0:
            return _ProbeResult(
                source=source,
                available=False,
                message="Vendor Plugin discovery exited unsuccessfully.",
            )
        payload: object = json.loads(_decode(completed.stdout))
        return _ProbeResult(
            source=source, available=True, entries=_installed_entries(payload)
        )

    async def _capture_agent_entry(
        self,
        ctx: StepKernelCtx,
        source: PluginExternalSource,
        entry: Mapping[str, object],
    ) -> tuple[ExternalPluginCandidate, PortablePluginPackage]:
        target, requirement, aliases = await prepare_host_access(
            ctx,
            str(_entry_spelling(entry, self._host_home)),
            access=FileAccess.READ_ONLY,
            extent=FilesystemObjectExtent.DIRECTORY,
        )
        try:
            await ctx.require_permissions(
                (requirement,),
                refusal_aliases=aliases,
                ownership=ctx.filesystem_ownership,
            )
            target.observe_route()
            root = Path(target.canonical_path)
            captured = await self._package_archive.capture_agent_host_source(
                ctx=ctx, path=str(root)
            )
            target.observe_route()
            package = captured.package
            revision = _installed_revision(entry, root)
            enabled = _entry_bool(entry, "enabled", default=True)
            candidate = ExternalPluginCandidate(
                candidate_id=PluginExternalCandidateId(
                    f"{source.value}:{revision[:32]}"
                ),
                source=source,
                kind=PluginExternalCandidateKind.INSTALLED,
                root=root,
                name=package.manifest.name,
                version=package.manifest.version,
                description=package.manifest.description,
                content_digest=package.content_digest,
                revision=revision,
                enabled=enabled,
                status=PluginExternalCandidateStatus.READY
                if enabled
                else PluginExternalCandidateStatus.DISABLED,
                reason=None
                if enabled
                else PluginExternalCandidateReason.DISABLED_IN_VENDOR,
                author=package.manifest.author.name
                if package.manifest.author is not None
                else None,
                homepage=web_link(package.manifest.homepage),
                repository=web_link(package.manifest.repository),
                search_terms=_entry_search_terms(entry),
            )
            return candidate, package
        finally:
            target.close()

    async def search(
        self,
        *,
        query: str | None,
        deadline: LocalDeadline,
    ) -> ExternalPluginCatalogSnapshot:
        del query  # This adapter has no server-side filtering; the caller filters.
        probes: list[_ProbeResult] = []

        async def _run(source: PluginExternalSource) -> None:
            budget = deadline.remaining_seconds(time.monotonic())
            with anyio.move_on_after(budget):
                probes.append(await self._probe_source(source))

        async with anyio.create_task_group() as task_group:
            for source in _OWNED_SOURCES_ORDERED:
                task_group.start_soon(_run, source)

        probed = {probe.source for probe in probes}
        for source in _OWNED_SOURCES_ORDERED:
            if source not in probed:
                probes.append(
                    _ProbeResult(
                        source=source,
                        available=False,
                        message="External Plugin source search exceeded its bounded deadline.",
                    )
                )

        source_views: list[PluginExternalSourceStatusView] = []
        candidates: list[ExternalPluginCandidate] = []
        for probe in probes:
            probe_candidates, candidate_message = self._candidates_from_probe(probe)
            message = _merge_messages(probe.message, candidate_message)
            source_views.append(
                PluginExternalSourceStatusView(
                    source=probe.source,
                    available=probe.available,
                    installed_count=len(probe.entries),
                    message=message,
                )
            )
            candidates.extend(probe_candidates)
        return ExternalPluginCatalogSnapshot(
            sources=tuple(source_views),
            candidates=tuple(candidates),
        )

    async def materialize(
        self,
        candidate: ExternalPluginCandidate,
    ) -> ExternalPluginCandidate:
        # Every installed candidate is built from its package at search.
        raise ValueError(
            "Installed CLI candidates are read at search and are never "
            f"materialized; candidate_id={candidate.candidate_id!r}"
        )

    async def _probe_source(self, source: PluginExternalSource) -> _ProbeResult:
        command_name = (
            "claude" if source is PluginExternalSource.CLAUDE_CODE else "codex"
        )
        executable = shutil.which(command_name)
        if executable is None:
            # No marketplace fallback here: `GithubMarketplaceCatalogSource`
            # covers this same source independently of CLI presence.
            return _ProbeResult(
                source=source,
                available=False,
                message=f"{command_name} CLI is not available on this Host.",
            )
        try:
            completed = await self._process_registry.run(
                (executable, "plugin", "list", "--json"),
                timeout=_DISCOVERY_TIMEOUT_SECONDS,
            )
        except (OSError, ProcessBrokerError, TimeoutError) as error:
            return _ProbeResult(
                source=source,
                available=False,
                message=(
                    f"{command_name} Plugin discovery failed; "
                    f"reason={_excerpt(str(error))}"
                ),
            )
        if completed.returncode != 0:
            return _ProbeResult(
                source=source,
                available=False,
                message=(
                    f"{command_name} Plugin discovery exited unsuccessfully; "
                    f"returncode={completed.returncode!r} "
                    f"stderr={_excerpt(_decode(completed.stderr))!r}"
                ),
            )
        try:
            payload: object = json.loads(_decode(completed.stdout))
            entries = _installed_entries(payload)
        except (
            UnicodeDecodeError,
            json.JSONDecodeError,
            TypeError,
            ValueError,
        ) as error:
            return _ProbeResult(
                source=source,
                available=False,
                message=(
                    f"{command_name} Plugin discovery returned invalid JSON; "
                    f"reason={_excerpt(str(error))}"
                ),
            )
        return _ProbeResult(source=source, available=True, entries=entries)

    def _candidates_from_probe(
        self,
        probe: _ProbeResult,
    ) -> tuple[tuple[ExternalPluginCandidate, ...], str | None]:
        candidates: list[ExternalPluginCandidate] = []
        invalid_count = 0
        for entry in probe.entries:
            try:
                candidate = self._candidate_from_entry(probe.source, entry)
            except (OSError, ValueError):
                invalid_count += 1
                continue
            candidates.append(candidate)
        if invalid_count == 0:
            return tuple(candidates), None
        return (
            tuple(candidates),
            f"{invalid_count} installed Plugin entries could not be read as packages.",
        )

    def _candidate_from_entry(
        self,
        source: PluginExternalSource,
        entry: Mapping[str, object],
    ) -> ExternalPluginCandidate:
        root = _entry_path(entry)
        package = self._package_archive.build(root)
        plugin_key = _entry_text(entry, "pluginId", "id", "name") or root.name
        # This hash is a stand-in identity provenance signal, not the raw
        # Host path: it is safe to embed in a signed candidate token.
        revision = sha256(f"{plugin_key}\x00{root}".encode()).hexdigest()
        candidate_id = PluginExternalCandidateId(f"{source.value}:{revision[:32]}")
        enabled = _entry_bool(entry, "enabled", default=True)
        status = (
            PluginExternalCandidateStatus.READY
            if enabled
            else PluginExternalCandidateStatus.DISABLED
        )
        return ExternalPluginCandidate(
            candidate_id=candidate_id,
            source=source,
            kind=PluginExternalCandidateKind.INSTALLED,
            root=root,
            name=package.manifest.name,
            version=package.manifest.version,
            description=package.manifest.description,
            content_digest=package.content_digest,
            revision=revision,
            enabled=enabled,
            status=status,
            reason=None
            if enabled
            else PluginExternalCandidateReason.DISABLED_IN_VENDOR,
            author=package.manifest.author.name
            if package.manifest.author is not None
            else None,
            homepage=web_link(package.manifest.homepage),
            repository=web_link(package.manifest.repository),
            search_terms=_entry_search_terms(entry),
        )


def _entry_search_terms(entry: Mapping[str, object]) -> tuple[str, ...]:
    raw_terms = entry.get("aliases", entry.get("searchTerms", ()))
    if not isinstance(raw_terms, (list, tuple)):
        return ()
    return tuple(
        term.strip() for term in raw_terms if isinstance(term, str) and term.strip()
    )


def _installed_entries(payload: object) -> tuple[Mapping[str, object], ...]:
    if isinstance(payload, list):
        raw_entries = payload
    elif isinstance(payload, Mapping):
        raw_entries_value = payload.get("installed", payload.get("plugins"))
        if not isinstance(raw_entries_value, list):
            raise ValueError("Plugin discovery JSON has no installed Plugin list")
        raw_entries = raw_entries_value
    else:
        raise ValueError(
            "Plugin discovery JSON must be an array or an object with installed entries"
        )
    entries: list[Mapping[str, object]] = []
    for index, raw_entry in enumerate(raw_entries):
        if not isinstance(raw_entry, Mapping):
            raise ValueError(
                "Plugin discovery entry must be an object; "
                f"index={index!r} actual_type={type(raw_entry).__name__}"
            )
        if any(not isinstance(key, str) for key in raw_entry):
            raise ValueError(
                f"Plugin discovery entry keys must be strings; index={index!r}"
            )
        entries.append({str(key): value for key, value in raw_entry.items()})
    return tuple(entries)


def _entry_path(entry: Mapping[str, object]) -> Path:
    source = entry.get("source")
    source_path = source.get("path") if isinstance(source, Mapping) else None
    raw_path = _first_text(source_path, entry.get("path"), entry.get("installPath"))
    if raw_path is None:
        raise ValueError("Plugin discovery entry has no installed package path")
    path = Path(raw_path).expanduser()
    if not path.is_absolute() or not path.is_dir():
        raise ValueError(
            "Plugin discovery entry has an unreadable absolute package path; "
            f"path={path!s}"
        )
    return path.resolve()


def _entry_text(entry: Mapping[str, object], *keys: str) -> str | None:
    return _first_text(*(entry.get(key) for key in keys))


def _entry_bool(entry: Mapping[str, object], key: str, *, default: bool) -> bool:
    value = entry.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(
            "Plugin discovery entry field must be boolean; "
            f"field={key!r} value={value!r}"
        )
    return value


def _first_text(*values: object) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _decode(value: bytes | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return value


def _excerpt(value: str) -> str:
    return value[:_OUTPUT_EXCERPT_LENGTH]


def _merge_messages(first: str | None, second: str | None) -> str | None:
    messages = tuple(message for message in (first, second) if message is not None)
    if not messages:
        return None
    return " ".join(messages)


__all__ = ["InstalledCliCatalogSource"]


def _entry_spelling(entry: Mapping[str, object], home: Path) -> Path:
    source = entry.get("source")
    source_path = source.get("path") if isinstance(source, Mapping) else None
    raw = _first_text(source_path, entry.get("path"), entry.get("installPath"))
    if raw is None:
        raise ValueError("Plugin discovery entry has no installed package path")
    path = home / raw[2:] if raw.startswith("~/") else Path(raw)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Installed Plugin source requires an absolute package path")
    return path


def _installed_revision(entry: Mapping[str, object], root: Path) -> str:
    plugin_key = _entry_text(entry, "pluginId", "id", "name") or root.name
    return sha256(f"{plugin_key}\x00{root}".encode()).hexdigest()
