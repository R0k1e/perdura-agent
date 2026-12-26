"""Prepare package sources without invoking an installer or acquiring network bytes."""

from __future__ import annotations

import os
import shutil
import stat
import sys
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, ExitStack, asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Protocol
from urllib.parse import unquote, urlsplit

from anyio import CancelScope, to_thread
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from perdura.abi.execution.context import (
    FilesystemCreationPort,
    FilesystemDirectoryPort,
    FilesystemTargetPort,
    StepKernelCtx,
)
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.task_environment import PreparedTaskEnvironmentPort
from perdura.abi.execution.verified_route import VerifiedRoute
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.host_ports import PermissionTargetEvidence
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.package_runtime import (
    PackageAction,
    PackageMutationRequest,
    PreparedPackageCommand,
    PreparedPackageExecution,
)
from perdura.abi.plugin.permission import (
    FilesystemRefusalAliases,
    NetworkNamespace,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
    PythonEnvironmentPermissionObject,
)
from perdura.abi.plugin.security import reject_secret_placeholders
from perdura.abi.tool.results import ShellResult
from perdura.infra.persistence.context.layout import runtime_environment_uv_cache
from perdura.infra.runtime.execution.task_environment import EnvironmentChange
from perdura.primitive.identities import ContextId, InstanceId
from pydantic import BaseModel, ConfigDict


class PackageEnvironmentSource(Protocol):
    def require_identity(
        self, *, instance_id: InstanceId, context_id: ContextId, environment_root: Path
    ) -> PythonEnvironmentPermissionObject: ...
    def lease(
        self,
        *,
        environment_root: Path,
        expected: PythonEnvironmentPermissionObject,
        changes: bool,
    ) -> AbstractAsyncContextManager[EnvironmentChange]: ...


class _SourceKind(StrEnum):
    NONE = "none"
    INDEX = "index"
    REMOTE = "remote"
    FILE = "file"
    DIRECTORY = "directory"


class _PackageSource(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: _SourceKind
    argument: str | None = None
    native_path: Path | None = None
    endpoints: tuple[str, ...] = ()
    reference_name: str | None = None
    marker: str | None = None


def _endpoint(url: str, ctx: StepKernelCtx) -> PermissionRequirement:
    parsed = urlsplit(url.removeprefix("git+"))
    if parsed.scheme not in {"http", "https", "ssh"} or parsed.hostname is None:
        raise ValueError(
            "Package sources require an explicit HTTP, HTTPS or SSH endpoint"
        )
    port = parsed.port or (
        443 if parsed.scheme == "https" else 22 if parsed.scheme == "ssh" else 80
    )
    return network_endpoint_requirement(
        NetworkDestinationRequirement(host=parsed.hostname, port=port),
        instance_id=ctx.instance_id,
        namespace=NetworkNamespace.TASK,
        level=PermissionLevel.READ_WRITE,
    )


@dataclass
class _PreparedPackage:
    command: PreparedPackageCommand
    launch_directory: FilesystemDirectoryPort
    requirements: tuple[PermissionRequirement, ...]
    ownership: tuple[PermissionRequirement, ...]
    refusal_aliases: FilesystemRefusalAliases
    target_evidence: tuple[PermissionTargetEvidence, ...]
    environments: PackageEnvironmentSource
    environment_root: Path
    source: _PackageSource
    cache_path: Path
    cache_target: FilesystemTargetPort | None
    cache_creation: FilesystemCreationPort | None
    task_environment: PreparedTaskEnvironmentPort
    target: FilesystemTargetPort | None
    resources: ExitStack = field(repr=False)
    _transferred: bool = False
    _released: bool = False

    def transfer(self) -> None:
        if self._transferred or self._released:
            raise RuntimeError("Package source lease has already been consumed")
        self._transferred = True

    def close(self) -> None:
        if not self._transferred:
            self.release()

    def release(self) -> None:
        if not self._released:
            self._released = True
            self.resources.close()

    async def _authorize_current(self, ctx: StepKernelCtx) -> None:
        decision = await ctx.live_permissions.resolve(
            self.requirements,
            ownership=self.ownership,
            refusal_aliases=self.refusal_aliases,
        )
        if decision.denied:
            raise PermissionDeniedError(
                decision.denied,
                writable_roots_only=decision.writable_roots_only,
                refusal=decision.refusal,
            )
        if decision.missing:
            raise PermissionError("Prepared package authority is no longer available")
        self.launch_directory.require_current()
        self.task_environment.require_current()
        if self.cache_target is not None:
            self.cache_target.observe_route()
        if self.cache_creation is not None:
            self.cache_creation.observe_route()
        if self.target is not None:
            self.target.observe_route()

    @asynccontextmanager
    async def _staged(
        self, ctx: StepKernelCtx, entry: FilesystemCreationPort
    ) -> AsyncIterator[VerifiedRoute]:
        """Resume the staging effect: its approval was decided at admission."""
        async with ctx.resume_filesystem_route(
            entry,
            required_access=FileAccess.READ_WRITE,
            ownership=self.ownership,
        ) as route:
            yield route

    async def _directory(
        self, ctx: StepKernelCtx, creation: FilesystemCreationPort
    ) -> FilesystemDirectoryPort:
        if len(creation.missing_components) != 1:
            raise PermissionError(
                "Package staging requires its acquired parent directory"
            )
        async with self._staged(ctx, creation) as route:
            with creation.borrow_parent(route) as (parent, name):
                os.mkdir(name, mode=0o700, dir_fd=parent)
                descriptor = os.open(
                    name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=parent,
                )
                try:
                    target = creation.finish_creation(route, descriptor)
                finally:
                    os.close(descriptor)
        self.resources.callback(target.close)
        directory = target.retain_directory(target.observe_route())
        self.resources.callback(directory.close)
        return directory

    async def _cache(self, ctx: StepKernelCtx) -> FilesystemDirectoryPort:
        if self.cache_target is None:
            creation = self.cache_creation
            if creation is None:
                raise RuntimeError("Package cache has no prepared source")
            directory = await self._directory(ctx, creation)
            self.cache_creation = None
        else:
            directory = self.cache_target.retain_directory(
                self.cache_target.observe_route()
            )
            self.resources.callback(directory.close)
        if directory.host_path != self.cache_path:
            raise PermissionError("Package cache changed its prepared source path")
        return directory

    async def _copy_source(
        self,
        ctx: StepKernelCtx,
        target: FilesystemTargetPort,
        destination: FilesystemDirectoryPort,
        name: str,
        ancestors: tuple[tuple[int, int], ...] = (),
    ) -> None:
        directory = target.observe_route().is_directory
        extent = (
            FilesystemObjectExtent.DIRECTORY
            if directory
            else FilesystemObjectExtent.EXACT
        )
        content = b""
        names: tuple[str, ...] = ()
        async with ctx.resume_filesystem_route(
            target,
            required_access=FileAccess.READ_ONLY,
            extent=extent,
        ) as route:
            with target.borrow_descriptor(route) as descriptor:
                information = os.fstat(descriptor)
            identity = (information.st_dev, information.st_ino)
            if directory:
                if identity in ancestors:
                    raise ValueError("Package source contains a directory cycle")
                # A held Linux descriptor is O_PATH and cannot be enumerated.
                with target.open_descriptor(
                    route, os.O_RDONLY | os.O_DIRECTORY
                ) as listing:
                    with os.scandir(listing) as entries:
                        names = tuple(entry.name for entry in entries)
            else:
                content = target.read_bytes(route, limit=sys.maxsize)
        if not directory:
            creation = destination.prepare_creation(name)
            self.resources.callback(creation.close)
            async with self._staged(ctx, creation) as staged:
                with creation.create_descriptor(
                    staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode=0o600
                ) as descriptor:
                    with os.fdopen(os.dup(descriptor), "wb") as output:
                        output.write(content)
                    os.fchmod(descriptor, stat.S_IMODE(information.st_mode) & 0o777)
                    created = creation.finish_creation(staged, descriptor)
            self.resources.callback(created.close)
            return
        creation = destination.prepare_creation(name)
        self.resources.callback(creation.close)
        directory_target = await self._directory(ctx, creation)
        for child_name in names:
            child = await ctx.prepare_file_service_target(
                str(Path(target.canonical_path) / child_name),
                required_access=FileAccess.READ_ONLY,
            )
            try:
                await self._copy_source(
                    ctx, child, directory_target, child_name, (*ancestors, identity)
                )
            finally:
                child.close()

    async def run(
        self,
        ctx: StepKernelCtx,
        launch: Callable[[PreparedPackageCommand], Awaitable[ShellResult]],
    ) -> ShellResult:
        if not self._transferred or self._released:
            raise RuntimeError("Package execution has no accepted source lease")
        if (
            self.command.environment.instance_id,
            self.command.context_id,
            self.command.run_id,
        ) != (
            ctx.instance_id,
            ctx.context_id,
            ctx.run_id,
        ):
            raise PermissionError("Package source belongs to another execution")
        staging: FilesystemDirectoryPort | None = None
        cache: FilesystemDirectoryPort | None = None
        staging_name = f"package-source-{uuid.uuid4().hex}"
        changes = self.command.action is not PackageAction.LIST
        try:
            async with self.environments.lease(
                environment_root=self.environment_root,
                expected=self.command.environment,
                changes=changes,
            ) as change:
                await self._authorize_current(ctx)
                command = self.command
                cache = await self._cache(ctx)
                if self.target is not None:
                    creation = cache.prepare_creation(staging_name)
                    self.resources.callback(creation.close)
                    staging = await self._directory(ctx, creation)
                    native = self.source.native_path
                    if native is None:
                        raise RuntimeError(
                            "A local package source requires its frozen path"
                        )
                    snapshot = staging.host_path / native.name
                    await self._copy_source(ctx, self.target, staging, native.name)
                    argument = str(snapshot)
                    if self.source.reference_name is not None:
                        argument = f"{self.source.reference_name} @ {snapshot.as_uri()}"
                        if self.source.marker is not None:
                            argument += f" ; {self.source.marker}"
                    command = command.model_copy(
                        update={"argv": (*command.argv[:-1], argument)}
                    )
                await self._authorize_current(ctx)
                cache.require_current()
                if staging is not None:
                    staging.require_current()
                if changes:
                    await change.begin()
                result = await launch(command)
                # An installer that a signal ended was cut off.
                if changes and 0 <= result.exit_code < 128:
                    await change.ended()
                return result
        finally:
            try:
                if staging is not None and cache is not None:
                    staging.require_current()
                    with cache.borrow_descriptor() as descriptor:
                        with CancelScope(shield=True):
                            await to_thread.run_sync(
                                partial(shutil.rmtree, staging_name, dir_fd=descriptor)
                            )
            finally:
                self.release()


@dataclass(frozen=True)
class TaskPackagePreparation:
    """Bind each package effect to a provisioned environment and actual sources."""

    environments: PackageEnvironmentSource
    index_urls: tuple[str, ...] = ("https://pypi.org/simple",)

    async def __call__(
        self,
        command: PreparedPackageCommand,
        ctx: StepKernelCtx,
    ) -> PreparedPackageExecution:
        actual = self.environments.require_identity(
            instance_id=ctx.instance_id,
            context_id=ctx.context_id,
            environment_root=ctx.environment_root,
        )
        if command.environment != actual:
            raise PermissionError(
                "Package preparation selected another environment birth"
            )
        resources = ExitStack()
        try:
            target: FilesystemTargetPort | None = None
            aliases: FilesystemRefusalAliases = ()
            requirement = PermissionRequirement(
                object=actual,
                level=PermissionLevel.READ
                if command.action is PackageAction.LIST
                else PermissionLevel.READ_WRITE,
            )
            requirements = [requirement]
            # The Context's own environment is owned at every level: listing,
            # installing and removing in it ask nothing; a none still refuses.
            ownership = (requirement,)
            directory_target = await ctx.prepare_file_service_target(
                str(command.workdir),
                required_access=FileAccess.READ_ONLY,
                extent=FilesystemObjectExtent.DIRECTORY,
            )
            resources.callback(directory_target.close)
            cwd_admission = await ctx.admit_filesystem(
                directory_target,
                required_access=FileAccess.READ_ONLY,
                extent=FilesystemObjectExtent.EXACT,
            )
            cwd_requirement = cwd_admission.requirement
            requirements.append(cwd_requirement)
            aliases = ((cwd_requirement, cwd_admission.refusal_aliases),)
            launch_directory = directory_target.retain_directory(
                cwd_admission.observation
            )
            resources.callback(launch_directory.close)
            task_environment = await ctx.prepare_task_environment(
                workdir=launch_directory.host_path, shared_dir=ctx.shared_dir
            )
            resources.callback(task_environment.close)
            requirements.extend(task_environment.requirements)
            aliases = (*aliases, *task_environment.refusal_aliases)
            runtime_target = await ctx.prepare_file_service_target(
                str(ctx.runtime_root),
                required_access=FileAccess.READ_ONLY,
                extent=FilesystemObjectExtent.DIRECTORY,
            )
            resources.callback(runtime_target.close)
            runtime_identity = runtime_target.identity
            if (
                runtime_identity.namespace,
                runtime_identity.owner_context_id,
                runtime_identity.path,
            ) != (
                FilesystemNamespace.TASK,
                ctx.context_id,
                "/runtime",
            ):
                raise PermissionError(
                    "Package cache requires its constructor-owned Task runtime source"
                )
            runtime_admission = await ctx.admit_filesystem(
                runtime_target, required_access=FileAccess.READ_ONLY
            )
            runtime_requirement = runtime_admission.requirement
            requirements.append(runtime_requirement)
            aliases = (
                *aliases,
                (runtime_requirement, runtime_admission.refusal_aliases),
            )
            runtime_directory = runtime_target.retain_directory(
                runtime_admission.observation
            )
            resources.callback(runtime_directory.close)
            cache_path = runtime_directory.host_path / "package-cache"
            expected_cache = runtime_identity.model_copy(
                update={
                    "path": str(PurePosixPath(runtime_identity.path) / "package-cache")
                }
            )
            cache_target: FilesystemTargetPort | None = None
            cache_creation: FilesystemCreationPort | None = None
            try:
                cache_target = await ctx.prepare_file_service_target(
                    str(cache_path),
                    required_access=FileAccess.READ_WRITE,
                    extent=FilesystemObjectExtent.DIRECTORY,
                    follow_final_symlink=False,
                )
                resources.callback(cache_target.close)
                cache_entry = cache_target
            except FileNotFoundError:
                cache_creation = await ctx.prepare_file_service_creation(
                    str(cache_path), required_access=FileAccess.READ_WRITE
                )
                resources.callback(cache_creation.close)
                if cache_creation.missing_components != ("package-cache",):
                    raise PermissionError(
                        "Package cache requires its constructed runtime root"
                    ) from None
                parent = cache_creation.retain_parent(cache_creation.observe_route())
                resources.callback(parent.close)
                parent_admission = await ctx.admit_filesystem(
                    parent, required_access=FileAccess.READ_WRITE
                )
                parent_requirement = parent_admission.requirement
                requirements.append(parent_requirement)
                ownership = (*ownership, parent_requirement)
                aliases = (
                    *aliases,
                    (parent_requirement, parent_admission.refusal_aliases),
                )
                cache_entry = cache_creation
            if cache_entry.identity != expected_cache:
                raise PermissionError(
                    "Package cache changed its constructor-owned source"
                )
            cache_admission = await ctx.admit_filesystem(
                cache_entry,
                required_access=FileAccess.READ_WRITE,
                extent=FilesystemObjectExtent.DIRECTORY,
            )
            cache_requirement = cache_admission.requirement
            requirements.append(cache_requirement)
            # This exact cache was verified against the constructed runtime
            # identity above. Ownership covers its creation and later use,
            # without granting writes to any other runtime cache.
            ownership = (*ownership, cache_requirement)
            aliases = (
                *aliases,
                (cache_requirement, cache_admission.refusal_aliases),
            )
            source = _PackageSource(kind=_SourceKind.NONE)
            argv = ("uv", "--no-config", "--no-python-downloads", "pip")
            if command.action is PackageAction.LIST:
                argv += (
                    "list",
                    "--python",
                    str(command.interpreter),
                    "--format",
                    "json",
                    "--offline",
                )
            else:
                request = command.request
                if not isinstance(request, PackageMutationRequest):
                    raise ValueError(
                        "Package mutation requires a validated distribution request"
                    )
                reject_secret_placeholders(request.spec, sink="me.packages.spec")
                spec = request.spec.strip()
                if command.action is PackageAction.REMOVE:
                    parsed = Requirement(spec)
                    if (
                        parsed.url is not None
                        or parsed.extras
                        or parsed.specifier
                        or parsed.marker
                    ):
                        raise ValueError(
                            "Package removal requires an installed distribution name"
                        )
                    argv += (
                        "uninstall",
                        "--python",
                        str(command.interpreter),
                        canonicalize_name(parsed.name),
                        "--offline",
                    )
                else:
                    for index in self.index_urls:
                        reject_secret_placeholders(index, sink="me.packages.index")
                    if not self.index_urls:
                        raise ValueError(
                            "Package installation requires its frozen index source"
                        )
                    endpoints = (*self.index_urls, "https://files.pythonhosted.org/")
                    try:
                        parsed = Requirement(spec)
                    except InvalidRequirement:
                        parsed = None
                    remote = spec if "://" in spec else None
                    if parsed is not None and parsed.url is not None:
                        remote = parsed.url
                    local_syntax = spec.startswith(
                        ("/", "./", "../", "~")
                    ) or spec.endswith(
                        (".whl", ".tar.gz", ".tar.bz2", ".tar.xz", ".tgz", ".zip")
                    )
                    remote_parts = None if remote is None else urlsplit(remote)
                    if (
                        remote_parts is not None
                        and remote_parts.scheme == "file"
                        and remote_parts.netloc not in {"", "localhost"}
                    ):
                        raise ValueError("A file package URL must name this Host")
                    if (
                        remote is not None
                        and remote_parts is not None
                        and remote_parts.scheme
                        not in {
                            "",
                            "file",
                        }
                    ):
                        source = _PackageSource(
                            kind=_SourceKind.REMOTE,
                            argument=spec,
                            endpoints=(*endpoints, remote),
                        )
                    elif parsed is None or remote is not None or local_syntax:
                        raw_path = (
                            unquote(urlsplit(remote).path)
                            if remote is not None
                            else spec
                        )
                        spelled = Path(raw_path).expanduser()
                        if not spelled.is_absolute():
                            spelled = command.workdir / spelled
                        target = await ctx.prepare_file_service_target(
                            str(spelled), required_access=FileAccess.READ_ONLY
                        )
                        resources.callback(target.close)
                        directory = target.observe_route().is_directory
                        extent = (
                            FilesystemObjectExtent.DIRECTORY
                            if directory
                            else FilesystemObjectExtent.EXACT
                        )
                        file_admission = await ctx.admit_filesystem(
                            target, required_access=FileAccess.READ_ONLY, extent=extent
                        )
                        file_requirement = file_admission.requirement
                        requirements.append(file_requirement)
                        aliases = (
                            *aliases,
                            (file_requirement, file_admission.refusal_aliases),
                        )
                        source = _PackageSource(
                            kind=_SourceKind.DIRECTORY
                            if directory
                            else _SourceKind.FILE,
                            argument=str(spelled),
                            native_path=Path(target.canonical_path),
                            endpoints=endpoints,
                            reference_name=(
                                parsed.name
                                + (
                                    f"[{','.join(sorted(parsed.extras))}]"
                                    if parsed.extras
                                    else ""
                                )
                            )
                            if parsed is not None and parsed.url is not None
                            else None,
                            marker=str(parsed.marker)
                            if parsed is not None and parsed.marker is not None
                            else None,
                        )
                    else:
                        source = _PackageSource(
                            kind=_SourceKind.INDEX,
                            argument=str(parsed),
                            endpoints=endpoints,
                        )
                    requirements.extend(
                        _endpoint(endpoint, ctx) for endpoint in source.endpoints
                    )
                    argv += (
                        "install",
                        "--python",
                        str(command.interpreter),
                        "--index-url",
                        self.index_urls[0],
                    )
                    for index in self.index_urls[1:]:
                        argv += ("--extra-index-url", index)
                    if source.argument is None:
                        raise RuntimeError(
                            "Package installation omitted its validated source"
                        )
                    argv += (source.argument,)
            frozen = command.model_copy(
                update={
                    "argv": argv,
                    "workdir": launch_directory.host_path,
                    "process_environment": (
                        # The uv cache shares the venv's mount, so the install
                        # hard-links from it; cache_path holds only the
                        # staged copy of a local source.
                        (
                            "UV_CACHE_DIR",
                            str(runtime_environment_uv_cache(ctx.environment_root)),
                        ),
                        ("UV_NO_CONFIG", "true"),
                        ("UV_INDEX", ""),
                        ("UV_EXTRA_INDEX_URL", ""),
                        ("UV_INDEX_URL", self.index_urls[0] if self.index_urls else ""),
                        (
                            "UV_DEFAULT_INDEX",
                            self.index_urls[0] if self.index_urls else "",
                        ),
                        ("UV_PYTHON_DOWNLOADS", "never"),
                    ),
                }
            )
            return _PreparedPackage(
                command=frozen,
                launch_directory=launch_directory,
                requirements=tuple(dict.fromkeys(requirements)),
                ownership=tuple(
                    dict.fromkeys(
                        (
                            *ownership,
                            *ctx.filesystem_ownership,
                            *task_environment.ownership,
                        )
                    )
                ),
                refusal_aliases=aliases,
                target_evidence=(
                    PermissionTargetEvidence(
                        object=actual,
                        reason="Package mutations may execute dependency and build code in this exact Python environment.",
                    ),
                ),
                environments=self.environments,
                environment_root=ctx.environment_root,
                source=source,
                cache_path=cache_path,
                cache_target=cache_target,
                cache_creation=cache_creation,
                task_environment=task_environment,
                target=target,
                resources=resources,
            )
        except BaseException:
            resources.close()
            raise
