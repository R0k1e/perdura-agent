"""Provision the sealed runtime and each Context's empty Python environment."""

from __future__ import annotations

import csv
import hashlib
import os
import shutil
import sys
import sysconfig
import threading
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from email.parser import BytesParser
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import IO, Protocol
from urllib.parse import urlsplit
from urllib.request import url2pathname

from anyio import CancelScope, Lock, to_thread
from loguru import logger
from packaging.requirements import Requirement
from packaging.utils import NormalizedName, canonicalize_name
from perdura.abi.execution.process_environment import CORE_ENVIRONMENT_NAMES
from perdura.abi.plugin.permission import PythonEnvironmentPermissionObject
from perdura.infra.config.host_environment import (
    PERDURA_TASK_ENVIRONMENT_BUILD_PROFILE_ENV,
    TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
    bounded_child_environment,
)
from perdura.infra.persistence.context.layout import runtime_environment_root
from perdura.infra.process.managed_process import ProcessOutput, ProcessRegistry
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.runtime.concurrent_preparation import ConcurrentPreparation
from perdura.infra.runtime.execution.python_runtime_source import (
    PythonRuntimeSource,
    capture_python_runtime_source,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    WORKSPACE_WHEELS_NAME,
    EnvironmentFingerprint,
    SharedTaskEnvironmentCache,
    remove_tree,
    seal_read_only,
    shared_build,
)
from perdura.infra.runtime.sandbox.process_launch import (
    find_environment_python,
    find_venv_python,
)
from perdura.kernel.execution.sandbox_errors import TaskEnvironmentUnreadable
from perdura.primitive.durable_io import make_directories, read_present
from perdura.primitive.identities import ContextId, InstanceId
from perdura.primitive.text import Keep, fold_text, whole_at
from pydantic import BaseModel, ConfigDict, Field

_VENV_SETUP_TIMEOUT_SECONDS = 60.0
# Reinstalling an evicted environment downloads what its Agent installed.
_ENVIRONMENT_REBUILD_TIMEOUT_SECONDS = 900.0
PERDURA_BUILD_FINGERPRINT_ENV = "PERDURA_TASK_ENVIRONMENT_PERDURA_BUILD_FINGERPRINT"
PERDURA_ABI_BUILD_FINGERPRINT_ENV = (
    "PERDURA_TASK_ENVIRONMENT_PERDURA_ABI_BUILD_FINGERPRINT"
)
TASK_RUNTIME_BUILD_PROFILE = "task-runtime"
SANDBOX_RUNTIME_GROUP = "sandbox-runtime"
# Written into the perdura wheel from that group by packages/perdura/hatch_build.py.
SANDBOX_RUNTIME_REQUIREMENTS_RESOURCE = Path(
    "perdura/assets/sandbox-runtime-requirements.txt"
)
_SEALED_WORKSPACE_PACKAGES = ("perdura", "perdura-abi")
_TASK_RUNTIME_IDENTITY_SALT = b"perdura-sealed-sandbox-runtime-v3"
_PERDURA_PACKAGE_RELATIVE_ROOT = Path("packages/perdura/src/perdura")
_PERDURA_ABI_PACKAGE_RELATIVE_ROOT = Path("packages/perdura-abi/src/perdura")
_SHARED_BUILD_HOOK = Path("packages/perdura/hatch_build.py")
_IGNORED_BUILD_INPUT_DIRECTORIES = frozenset({"__pycache__"})
_IGNORED_BUILD_INPUT_SUFFIXES = frozenset({".pyc", ".pyo"})


_STDERR_EXCERPT_CHARS = 4000


def stderr_text(raw_stderr: bytes, *, recovery: tuple[Path, str] | None = None) -> str:
    """The child's stderr as a failure sentence reads it.

    An agent-visible excerpt keeps the end and names the step stdout file
    that holds the whole text. An operator sentence keeps the end as a
    plain tail.
    """

    text = raw_stderr.decode("utf-8", errors="replace")
    if len(text) <= _STDERR_EXCERPT_CHARS:
        return text
    if recovery is None:
        return text[-_STDERR_EXCERPT_CHARS:]
    path, place = recovery
    make_directories(path.parent)
    path.write_text(text, encoding="utf-8")
    return fold_text(
        text,
        limit=_STDERR_EXCERPT_CHARS,
        keep=Keep.END,
        where=whole_at(place),
    ).text


_SEED_MANIFEST_NAME = "_perdura_seed.json"
_HOST_IMPORT_PATH_FILENAME = "_perdura_kernel.pth"


class TaskEnvironmentSeedIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    perdura: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    perdura_abi: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")


class _SeedManifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    installed: tuple[str, ...]
    identity: TaskEnvironmentSeedIdentity
    # Every `*.dist-info` directory the build left in site-packages. `installed`
    # omits what was installed from a local file, which is the perdura wheels.
    distributions: tuple[str, ...] = ()


class _DirectUrlDirectoryInfo(BaseModel):
    model_config = ConfigDict(frozen=True, extra="allow")

    editable: bool = False


class _DirectUrlMetadata(BaseModel):
    model_config = ConfigDict(frozen=True, extra="allow")

    dir_info: _DirectUrlDirectoryInfo | None = None


class TaskEnvironmentSeed(Protocol):
    """Materialize the Host runtime distribution set into one new Task venv."""

    async def identity(self) -> TaskEnvironmentSeedIdentity: ...

    async def __call__(self, environment_root: Path, *, uv_cache: Path) -> None: ...


def _uv_environment(uv_cache: Path, **assigned: str) -> dict[str, str]:
    """The environment of every Host uv command that makes Task environment code.

    The cache is the build's own, never the one the Host environment names: on
    macOS a Task may write the Host user's cache directories, and uv installs
    what it finds in its cache without re-hashing it.
    """

    return bounded_child_environment(
        TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST,
        UV_CACHE_DIR=str(uv_cache),
        **assigned,
    )


class TaskEnvironmentCommandRunner(Protocol):
    async def run(
        self,
        command: tuple[str, ...],
        *,
        env: dict[str, str] | None = None,
        timeout: float | None,
    ) -> ProcessOutput: ...


async def _run_within(
    runner: TaskEnvironmentCommandRunner,
    command: tuple[str, ...],
    *,
    env: dict[str, str] | None,
    location: str,
) -> ProcessOutput:
    """Run one short local build command, naming it and its bound if it expires.

    A timeout carries no text of its own, so without this a build failure
    reads as `TimeoutError` with an empty reason.
    """

    named = command[:3] if command[0] == "uv" else command[:2]
    try:
        return await runner.run(command, env=env, timeout=_VENV_SETUP_TIMEOUT_SECONDS)
    except TimeoutError as error:
        raise RuntimeError(
            f"{location}: {' '.join(named)} did not finish within "
            f"{_VENV_SETUP_TIMEOUT_SECONDS:g}s"
        ) from error


# A seed's identity is a function of the package bytes it is built from,
# computed once per process rather than once per Host.
_PROCESS_SEED_IDENTITIES: dict[tuple[str, ...], TaskEnvironmentSeedIdentity] = {}
_PROCESS_SEED_IDENTITY_LOCK = threading.Lock()


async def _process_seed_identity(
    source: tuple[str, ...], compute: Callable[[], TaskEnvironmentSeedIdentity]
) -> TaskEnvironmentSeedIdentity:
    known = _PROCESS_SEED_IDENTITIES.get(source)
    if known is not None:
        return known
    return await to_thread.run_sync(_compute_seed_identity_once, source, compute)


def _compute_seed_identity_once(
    source: tuple[str, ...], compute: Callable[[], TaskEnvironmentSeedIdentity]
) -> TaskEnvironmentSeedIdentity:
    with _PROCESS_SEED_IDENTITY_LOCK:
        known = _PROCESS_SEED_IDENTITIES.get(source)
        if known is None:
            known = compute()
            _PROCESS_SEED_IDENTITIES[source] = known
        return known


class UvWorkspaceTaskEnvironmentSeed:
    """Seed from one locked source checkout without editable installations."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        runner: TaskEnvironmentCommandRunner,
    ) -> None:
        resolved = workspace_root.resolve()
        if not (resolved / "uv.lock").is_file():
            raise ValueError(
                "UvWorkspaceTaskEnvironmentSeed: workspace has no uv.lock; "
                f"workspace_root={str(resolved)!r}"
            )
        self._workspace_root = resolved
        self._runner = runner

    async def _build_fingerprints(self) -> TaskEnvironmentSeedIdentity:
        return await _process_seed_identity(
            ("workspace", str(self._workspace_root)),
            partial(_workspace_package_build_fingerprints, self._workspace_root),
        )

    async def identity(self) -> TaskEnvironmentSeedIdentity:
        return await self._build_fingerprints()

    async def __call__(self, environment_root: Path, *, uv_cache: Path) -> None:
        """Install the sandbox-runtime group, then the two workspace packages.

        The group's third-party wheels come from the build's uv cache. The two
        workspace packages are installed without their dependencies from wheels
        kept by their own source fingerprint, so an unchanged package is never
        built twice and a changed one always is.
        """

        fingerprints = await self._build_fingerprints()
        environment = _uv_environment(
            uv_cache,
            VIRTUAL_ENV=str(environment_root),
            **{
                PERDURA_TASK_ENVIRONMENT_BUILD_PROFILE_ENV: TASK_RUNTIME_BUILD_PROFILE,
                PERDURA_BUILD_FINGERPRINT_ENV: fingerprints.perdura,
                PERDURA_ABI_BUILD_FINGERPRINT_ENV: fingerprints.perdura_abi,
            },
        )
        await self._run(
            (
                "uv",
                "sync",
                "--active",
                "--frozen",
                "--no-editable",
                "--only-group",
                SANDBOX_RUNTIME_GROUP,
                "--compile-bytecode",
                "--package",
                "perdura",
                "--project",
                str(self._workspace_root),
            ),
            environment=environment,
            environment_root=environment_root,
        )
        wheel_store = uv_cache.parent / WORKSPACE_WHEELS_NAME
        wheels = [
            await self._workspace_wheel(
                wheel_store,
                self._workspace_root / "packages" / package,
                fingerprint,
                environment=environment,
                environment_root=environment_root,
            )
            for package, fingerprint in (
                ("perdura-abi", fingerprints.perdura_abi),
                ("perdura", fingerprints.perdura),
            )
        ]
        await self._run(
            (
                "uv",
                "pip",
                "install",
                "--no-deps",
                "--compile-bytecode",
                "--python",
                str(environment_root / "bin" / "python"),
                *(str(wheel) for wheel in wheels),
            ),
            environment=environment,
            environment_root=environment_root,
        )

    async def _workspace_wheel(
        self,
        wheel_store: Path,
        package_root: Path,
        fingerprint: str,
        *,
        environment: dict[str, str],
        environment_root: Path,
    ) -> Path:
        """The package's wheel for this fingerprint, built only when absent."""

        kept = wheel_store / f"{package_root.name}-{fingerprint[:32]}"
        built = sorted(kept.glob("*.whl"))
        if built:
            return built[0]
        staging = wheel_store / f"staging-{package_root.name}-{uuid.uuid4().hex}"
        await self._run(
            ("uv", "build", "--wheel", "--out-dir", str(staging), str(package_root)),
            environment=environment,
            environment_root=environment_root,
        )
        try:
            staging.rename(kept)
        except OSError:
            # Another builder published the same fingerprint first.
            await _remove_tree(staging)
        (wheel,) = sorted(kept.glob("*.whl"))
        return wheel

    async def _run(
        self,
        command: tuple[str, ...],
        *,
        environment: dict[str, str],
        environment_root: Path,
    ) -> None:
        # No clock bounds a seed: the builder that holds the entry's lock
        # samples this build's progress and cancels it, which kills this
        # process, when it stops moving (shared_build).
        completed = await self._runner.run(command, env=environment, timeout=None)
        if completed.returncode == 0:
            return
        stderr = stderr_text(completed.stderr)
        raise RuntimeError(
            "UvWorkspaceTaskEnvironmentSeed: uv failed to seed Task environment; "
            f"workspace_root={str(self._workspace_root)!r} "
            f"environment_root={str(environment_root)!r} "
            f"returncode={completed.returncode!r} stderr={stderr!r}"
        )


def _workspace_package_build_fingerprints(
    workspace_root: Path,
) -> TaskEnvironmentSeedIdentity:
    perdura_fingerprint = _package_build_fingerprint(
        workspace_root / _PERDURA_PACKAGE_RELATIVE_ROOT,
        package_name="perdura",
    )
    profile_digest = hashlib.sha256()
    profile_digest.update(_TASK_RUNTIME_IDENTITY_SALT)
    profile_digest.update(b"\0")
    profile_digest.update(perdura_fingerprint.encode("ascii"))
    # The runtime installs the locked dependency group and its build profile,
    # not just the package's Python sources. Keep those actual inputs in the
    # existing seed identity so a changed lock cannot reuse an old runtime.
    for relative in (
        "uv.lock",
        "pyproject.toml",
        "packages/perdura/pyproject.toml",
        "packages/perdura/hatch_build.py",
        "packages/perdura-abi/pyproject.toml",
    ):
        path = workspace_root / relative
        profile_digest.update(relative.encode() + b"\0")
        profile_digest.update(path.read_bytes() if path.is_file() else b"<absent>")
        profile_digest.update(b"\0")
    profile_digest.update(
        f"{TASK_RUNTIME_BUILD_PROFILE}:{sys.version_info[:3]}:{sysconfig.get_platform()}".encode()
    )
    return TaskEnvironmentSeedIdentity(
        perdura=profile_digest.hexdigest(),
        perdura_abi=_package_build_fingerprint(
            workspace_root / _PERDURA_ABI_PACKAGE_RELATIVE_ROOT,
            package_name="perdura-abi",
        ),
    )


def _package_build_fingerprint(package_root: Path, *, package_name: str) -> str:
    if not package_root.is_dir():
        raise RuntimeError(
            "task_environment._package_build_fingerprint: package source root "
            "is missing; "
            f"package_name={package_name!r} package_root={str(package_root)!r} "
            "expected=an existing source package root"
        )
    digest = hashlib.sha256()
    files = tuple(
        sorted(
            path
            for path in package_root.rglob("*")
            if path.is_file()
            and not any(part in _IGNORED_BUILD_INPUT_DIRECTORIES for part in path.parts)
            and path.suffix not in _IGNORED_BUILD_INPUT_SUFFIXES
        )
    )
    if not files:
        raise RuntimeError(
            "task_environment._package_build_fingerprint: package source root "
            f"has no build inputs; package_name={package_name!r} "
            f"package_root={str(package_root)!r} expected=at least one regular file"
        )
    for path in files:
        relative = path.relative_to(package_root).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    project_root = package_root.parents[1]
    # The project's hatch_build.py loads the shared hook from its one source.
    for relative, metadata in (
        ("pyproject.toml", project_root / "pyproject.toml"),
        ("hatch_build.py", project_root / "hatch_build.py"),
        (_SHARED_BUILD_HOOK.as_posix(), project_root.parents[1] / _SHARED_BUILD_HOOK),
    ):
        digest.update(relative.encode("utf-8") + b"\0")
        digest.update(metadata.read_bytes() if metadata.is_file() else b"<absent>")
        digest.update(b"\0")
    return digest.hexdigest()


def _installed_distribution_identity(
    source_roots: tuple[Path, ...],
) -> TaskEnvironmentSeedIdentity:
    return TaskEnvironmentSeedIdentity(
        perdura=_installed_distribution_fingerprint(source_roots, "perdura"),
        perdura_abi=_installed_distribution_fingerprint(source_roots, "perdura-abi"),
    )


def _installed_distribution_fingerprint(
    source_roots: tuple[Path, ...],
    distribution_name: str,
) -> str:
    expected_name = canonicalize_name(distribution_name)
    digest = hashlib.sha256()
    matched = False
    for root_index, source_root in enumerate(source_roots):
        for metadata_root in sorted(source_root.glob("*.dist-info")):
            metadata_path = metadata_root / "METADATA"
            if not metadata_path.is_file():
                continue
            name = _metadata_name(metadata_path)
            if canonicalize_name(name) != expected_name:
                continue
            record_path = metadata_root / "RECORD"
            if not record_path.is_file():
                raise RuntimeError(
                    "task_environment._installed_distribution_fingerprint: "
                    "distribution has no RECORD; "
                    f"distribution_name={distribution_name!r} "
                    f"metadata_root={str(metadata_root)!r} "
                    "expected=a wheel RECORD listing every installed file"
                )
            matched = True
            records = tuple(
                sorted(
                    row[0]
                    for row in csv.reader(
                        record_path.read_text(encoding="utf-8").splitlines()
                    )
                    if row and row[0]
                )
            )
            for relative_name in records:
                relative_path = Path(relative_name)
                if relative_path.is_absolute() or ".." in relative_path.parts:
                    raise ValueError(
                        "task_environment._installed_distribution_fingerprint: "
                        "RECORD contains a path outside site-packages; "
                        f"distribution_name={distribution_name!r} "
                        f"record_path={relative_name!r} "
                        f"source_root={str(source_root)!r}"
                    )
                installed_path = source_root / relative_path
                if not installed_path.is_file():
                    raise RuntimeError(
                        "task_environment._installed_distribution_fingerprint: "
                        "RECORD references a missing file; "
                        f"distribution_name={distribution_name!r} "
                        f"record_path={relative_name!r} "
                        f"source_root={str(source_root)!r}"
                    )
                digest.update(f"{root_index}:{relative_name}".encode())
                digest.update(b"\0")
                digest.update(hashlib.sha256(installed_path.read_bytes()).digest())
    if matched:
        return digest.hexdigest()
    raise RuntimeError(
        "task_environment._installed_distribution_fingerprint: distribution is "
        "missing from every configured site-package root; "
        f"distribution_name={distribution_name!r} source_roots={source_roots!r} "
        "expected=installed perdura and perdura-abi distributions"
    )


def _metadata_name(metadata_path: Path) -> str:
    for line in metadata_path.read_text(encoding="utf-8").splitlines():
        if line.lower().startswith("name:"):
            name = line.partition(":")[2].strip()
            if name:
                return name
    raise ValueError(
        "task_environment._metadata_name: distribution metadata has no Name; "
        f"metadata_path={str(metadata_path)!r} expected=non-empty Name field"
    )


class _InstalledDistribution(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    site_root: Path
    metadata_root: Path
    requires: tuple[str, ...]


def _installed_distributions(
    source_roots: tuple[Path, ...],
) -> dict[NormalizedName, _InstalledDistribution]:
    """Every distribution the roots hold, by canonical name; the first root wins."""

    found: dict[NormalizedName, _InstalledDistribution] = {}
    for source_root in source_roots:
        for metadata_root in sorted(source_root.glob("*.dist-info")):
            metadata_path = metadata_root / "METADATA"
            if not metadata_path.is_file():
                continue
            metadata = BytesParser().parsebytes(metadata_path.read_bytes())
            name = canonicalize_name(_metadata_name(metadata_path))
            found.setdefault(
                name,
                _InstalledDistribution(
                    site_root=source_root,
                    metadata_root=metadata_root,
                    requires=tuple(metadata.get_all("Requires-Dist") or ()),
                ),
            )
    return found


def _sandbox_runtime_requirements(source_roots: tuple[Path, ...]) -> tuple[str, ...]:
    for source_root in source_roots:
        path = source_root / SANDBOX_RUNTIME_REQUIREMENTS_RESOURCE
        if path.is_file():
            return tuple(
                line.strip()
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            )
    raise RuntimeError(
        "task_environment._sandbox_runtime_requirements: the installed perdura "
        "carries no sandbox-runtime requirements; "
        f"resource={SANDBOX_RUNTIME_REQUIREMENTS_RESOURCE.as_posix()!r} "
        f"source_roots={source_roots!r} expected=a perdura wheel built by its "
        "build hook"
    )


def _requirement_applies(requirement: Requirement, extras: frozenset[str]) -> bool:
    marker = requirement.marker
    return marker is None or any(
        marker.evaluate({"extra": extra}) for extra in ("", *sorted(extras))
    )


def _sealed_distribution_set(
    source_roots: tuple[Path, ...],
) -> tuple[_InstalledDistribution, ...]:
    """perdura, perdura-abi and the installed closure of the sandbox-runtime group.

    The two workspace packages are taken without their dependencies, as the
    source-checkout seed installs them.
    """

    installed = _installed_distributions(source_roots)
    selected: dict[NormalizedName, frozenset[str]] = {}
    pending = [
        requirement
        for line in _sandbox_runtime_requirements(source_roots)
        if _requirement_applies(requirement := Requirement(line), frozenset())
    ]
    while pending:
        requirement = pending.pop()
        name = canonicalize_name(requirement.name)
        known = selected.get(name)
        extras = frozenset(requirement.extras)
        if known is not None and extras <= known:
            continue
        distribution = installed.get(name)
        if distribution is None:
            raise RuntimeError(
                "task_environment._sealed_distribution_set: a sandbox-runtime "
                f"requirement is not installed; requirement={str(requirement)!r} "
                f"source_roots={source_roots!r}"
            )
        selected[name] = (known or frozenset()) | extras
        pending.extend(
            dependency
            for raw in distribution.requires
            if _requirement_applies(dependency := Requirement(raw), selected[name])
        )
    for package in _SEALED_WORKSPACE_PACKAGES:
        selected.setdefault(canonicalize_name(package), frozenset())
    missing = sorted(name for name in selected if name not in installed)
    if missing:
        raise RuntimeError(
            "task_environment._sealed_distribution_set: a workspace package is "
            f"not installed; missing={missing!r} source_roots={source_roots!r}"
        )
    return tuple(installed[name] for name in sorted(selected))


class InstalledDistributionTaskEnvironmentSeed:
    """Copy the sandbox's share of one validated installed set into a new Task venv."""

    def __init__(self, site_package_roots: tuple[Path, ...]) -> None:
        resolved = tuple(
            dict.fromkeys(
                path.resolve() for path in site_package_roots if path.is_dir()
            )
        )
        if not resolved:
            raise ValueError(
                "InstalledDistributionTaskEnvironmentSeed: no installed "
                f"site-package roots; roots={site_package_roots!r}"
            )
        self._site_package_roots = resolved

    async def identity(self) -> TaskEnvironmentSeedIdentity:
        return await _process_seed_identity(
            ("installed", *(str(root) for root in self._site_package_roots)),
            partial(_installed_distribution_identity, self._site_package_roots),
        )

    async def __call__(self, environment_root: Path, *, uv_cache: Path) -> None:
        del uv_cache  # copies installed files and runs no uv
        target = _site_packages_path(environment_root)
        await to_thread.run_sync(
            _copy_installed_distribution_set,
            self._site_package_roots,
            target,
        )


async def publish_shared_task_environment(cache_root: Path) -> Path:
    """Build this checkout's sealed runtime before any worker needs it.

    The integration shard's workers otherwise all build against an empty cache
    and queue on one build lock inside their tests. A seed that cannot finish
    still fails here, on the seed deadline, before a worker is started.
    """

    cache_root.mkdir(parents=True, exist_ok=True)
    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        try:
            return await SealedRuntime(
                seed=production_task_environment_seed(registry),
                runner=registry,
                shared_cache=SharedTaskEnvironmentCache(cache_root),
            ).entry()
        finally:
            await registry.shutdown_all()


async def require_shared_task_environment(cache_root: Path) -> Path:
    """Prove an explicitly prepared runtime without building a missing entry."""
    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        try:
            return await SealedRuntime(
                seed=production_task_environment_seed(registry),
                runner=registry,
                shared_cache=SharedTaskEnvironmentCache(cache_root),
            ).require_prepared_entry()
        finally:
            await registry.shutdown_all()


def production_task_environment_seed(
    runner: TaskEnvironmentCommandRunner,
) -> TaskEnvironmentSeed:
    """Select the one seed adapter from installation provenance."""

    module_path = Path(__file__).resolve()
    for candidate in module_path.parents:
        if (candidate / "uv.lock").is_file() and (
            candidate / "packages" / "perdura" / "pyproject.toml"
        ).is_file():
            return UvWorkspaceTaskEnvironmentSeed(candidate, runner=runner)
    paths = sysconfig.get_paths()
    roots = tuple(
        Path(value)
        for key in ("purelib", "platlib")
        if (value := paths.get(key)) is not None
    )
    return InstalledDistributionTaskEnvironmentSeed(roots)


def _site_packages_path(environment_root: Path) -> Path:
    python_version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    site_packages = environment_root / "lib" / python_version / "site-packages"
    if not site_packages.is_dir():
        raise RuntimeError(
            "task_environment._site_packages_path: venv site-packages is missing; "
            f"environment_root={str(environment_root)!r} "
            f"expected={str(site_packages)!r}"
        )
    return site_packages


def _copy_installed_distribution_set(
    source_roots: tuple[Path, ...],
    target: Path,
) -> None:
    copied = tuple(
        (distribution, _recorded_site_files(distribution))
        for distribution in _sealed_distribution_set(source_roots)
    )
    for distribution, files in copied:
        _validate_copied_distribution(distribution, files)
    for distribution, files in copied:
        for relative_path in files:
            destination = target / relative_path
            make_directories(destination.parent)
            shutil.copy2(distribution.site_root / relative_path, destination)


def _recorded_site_files(distribution: _InstalledDistribution) -> tuple[Path, ...]:
    """What the distribution's RECORD installed inside site-packages.

    Console scripts and headers live outside it; no sandbox import reaches them.
    """

    record_path = distribution.metadata_root / "RECORD"
    if not record_path.is_file():
        raise RuntimeError(
            "task_environment._recorded_site_files: distribution has no RECORD; "
            f"metadata_root={str(distribution.metadata_root)!r} "
            "expected=a wheel RECORD listing every installed file"
        )
    return _record_site_paths(record_path)


def _record_site_paths(record_path: Path) -> tuple[Path, ...]:
    return tuple(
        relative_path
        for row in csv.reader(record_path.read_text(encoding="utf-8").splitlines())
        if row
        and row[0]
        and not (relative_path := Path(row[0])).is_absolute()
        and ".." not in relative_path.parts
    )


def _distribution_directories(environment_root: Path) -> tuple[str, ...]:
    return tuple(
        sorted(
            root.name
            for root in _site_packages_path(environment_root).glob("*.dist-info")
        )
    )


class SealedRuntimeDamaged(RuntimeError):
    """A published sealed runtime no longer holds what it was built with."""


def _verify_recorded_files(environment_root: Path) -> None:
    """Refuse a sealed runtime that lost a distribution or a file it recorded.

    File permissions do not bind a superuser, so a package manager an Agent runs
    as root can still uninstall from the shared runtime. The seed manifest names
    every distribution directory the build left and each distribution's RECORD names
    its files; this only looks that each one is still there, with no hashing and
    no read of file content, and the proof of a runtime's on-disk fingerprint
    runs it at most once.
    """

    site_packages = _site_packages_path(environment_root)
    expected = _read_seed_manifest(environment_root).distributions
    present = set(_distribution_directories(environment_root))
    missing = sorted(f"{name} (distribution)" for name in set(expected) - present)
    for name in sorted(present):
        try:
            recorded = _record_site_paths(site_packages / name / "RECORD")
        except (OSError, UnicodeDecodeError):
            missing.append(f"{name} (RECORD)")
            continue
        lost = [
            path
            for path in recorded
            if path.suffix not in {".pyc", ".pyo"}
            and not (site_packages / path).is_file()
        ]
        if lost:
            missing.append(f"{name} ({len(lost)} files, first {lost[0]})")
    if missing:
        raise SealedRuntimeDamaged(
            "task_environment.SealedRuntime: the published runtime lost what it "
            f"was built with; entry={str(environment_root)!r} "
            f"damaged={', '.join(missing)[:400]!r}"
        )


def _validate_copied_distribution(
    distribution: _InstalledDistribution, files: tuple[Path, ...]
) -> None:
    """Refuse a copied `.pth` that executes or leaves the set, or an editable install."""

    site_root = distribution.site_root
    for relative_path in files:
        if relative_path.suffix != ".pth" or len(relative_path.parts) != 1:
            continue
        pth_path = site_root / relative_path
        for raw_line in pth_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("import "):
                raise ValueError(
                    "InstalledDistributionTaskEnvironmentSeed: executable .pth "
                    f"is forbidden; path={str(pth_path)!r} line={line!r}"
                )
            resolved = (site_root / line).resolve()
            if not resolved.is_relative_to(site_root):
                raise ValueError(
                    "InstalledDistributionTaskEnvironmentSeed: external .pth "
                    f"is forbidden; path={str(pth_path)!r} target={str(resolved)!r}"
                )
    metadata_path = distribution.metadata_root / "direct_url.json"
    if not metadata_path.is_file():
        return
    metadata = _DirectUrlMetadata.model_validate_json(
        metadata_path.read_text(encoding="utf-8")
    )
    if metadata.dir_info is not None and metadata.dir_info.editable:
        raise ValueError(
            "InstalledDistributionTaskEnvironmentSeed: editable distribution "
            f"metadata is forbidden; path={str(metadata_path)!r}"
        )


def _seed_manifest_path(environment_root: Path) -> Path:
    return environment_root / _SEED_MANIFEST_NAME


def _write_seed_manifest(
    environment_root: Path,
    installed: tuple[str, ...],
    identity: TaskEnvironmentSeedIdentity,
) -> None:
    _seed_manifest_path(environment_root).write_text(
        _SeedManifest(
            installed=installed,
            identity=identity,
            distributions=_distribution_directories(environment_root),
        ).model_dump_json(),
        encoding="utf-8",
    )


def _read_seed_manifest(environment_root: Path) -> _SeedManifest:
    path = _seed_manifest_path(environment_root)
    manifest = _SeedManifest.model_validate_json(path.read_text(encoding="utf-8"))
    if not all(manifest.installed):
        raise ValueError(
            "task_environment._read_seed_manifest: installed must be non-empty "
            f"strings; path={str(path)!r} installed={manifest.installed!r}"
        )
    return manifest


def _read_seed_manifest_if_valid(environment_root: Path) -> _SeedManifest | None:
    try:
        return _read_seed_manifest(environment_root)
    except (OSError, ValueError):
        return None


def _host_import_path_file(environment_root: Path) -> Path:
    """Where a Host import-path injection would have to be to take effect.

    The interpreter honours a `.pth` file only at the top level of a site
    directory, so this is the one location worth looking at; a file of that
    name anywhere deeper is never read.
    """

    python_version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    return (
        environment_root
        / "lib"
        / python_version
        / "site-packages"
        / _HOST_IMPORT_PATH_FILENAME
    )


def _environment_fingerprint(environment_root: Path) -> EnvironmentFingerprint | None:
    """The on-disk identity of what a proof of `environment_root` covered.

    `None` while the environment has no seed manifest yet, which is the only
    state a still-building environment is proved in; such a proof is never
    remembered.
    """

    try:
        manifest = _seed_manifest_path(environment_root).stat()
        site_packages = _site_packages_path(environment_root).stat()
        launcher = environment_root / "bin" / "python"
        interpreter_sources = (
            launcher.lstat(),
            launcher.stat(),
            (environment_root / "pyvenv.cfg").stat(),
            Path(sys.executable).stat(),
        )
    except (OSError, RuntimeError):
        return None
    return (
        manifest.st_ino,
        manifest.st_size,
        manifest.st_mtime_ns,
        manifest.st_ctime_ns,
        site_packages.st_ino,
        site_packages.st_mtime_ns,
        site_packages.st_ctime_ns,
        *(
            part
            for source in interpreter_sources
            for part in (
                source.st_dev,
                source.st_ino,
                source.st_mode,
                source.st_size,
                source.st_mtime_ns,
                source.st_ctime_ns,
            )
        ),
    )


def _validate_environment_metadata(environment_root: Path) -> None:
    site_packages = _site_packages_path(environment_root)
    if _host_import_path_file(environment_root).exists():
        raise ValueError(
            "task_environment._validate_environment_metadata: Host import-path "
            f"injection is forbidden; environment_root={str(environment_root)!r}"
        )
    for pth_path in site_packages.glob("*.pth"):
        if pth_path.name == "_virtualenv.pth":
            continue
        for raw_line in pth_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("import "):
                raise ValueError(
                    "task_environment._validate_environment_metadata: executable "
                    f".pth is forbidden; path={str(pth_path)!r} line={line!r}"
                )
            resolved = (site_packages / line).resolve()
            if not resolved.is_relative_to(environment_root):
                raise ValueError(
                    "task_environment._validate_environment_metadata: external "
                    f".pth is forbidden; path={str(pth_path)!r} "
                    f"target={str(resolved)!r}"
                )
    for metadata_path in site_packages.glob("*.dist-info/direct_url.json"):
        metadata = _DirectUrlMetadata.model_validate_json(
            metadata_path.read_text(encoding="utf-8")
        )
        if metadata.dir_info is not None and metadata.dir_info.editable:
            raise ValueError(
                "task_environment._validate_environment_metadata: editable "
                f"distribution is forbidden; path={str(metadata_path)!r}"
            )


async def _remove_tree(path: Path) -> None:
    """Remove one tree, whether or not the caller was cancelled.

    An unshielded ``anyio.to_thread`` call checkpoints before it starts, so
    under an enclosing cancel scope it re-raises without ever removing the
    tree. ``rmtree`` is finite, so the shielded step is bounded by its own
    work.
    """

    with CancelScope(shield=True):
        await to_thread.run_sync(remove_tree, path)


def _names_a_lost_file(requirement: str) -> bool:
    """Whether a frozen requirement points at a local file that is gone."""

    _, _, source = requirement.partition(" @ ")
    address = urlsplit(source.strip())
    if address.scheme != "file":
        return False
    try:
        os.stat(url2pathname(address.path))
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def _as_record(lines: Iterable[str]) -> str:
    return "".join(f"{line}\n" for line in lines)


def _distribution_name(requirement: str) -> NormalizedName:
    return canonicalize_name(requirement.partition(" @ ")[0].partition("==")[0])


def _read_kept(path: Path) -> bytes | None:
    """The bytes of a file of the environment, or None when it is absent."""

    try:
        return read_present(path)
    except OSError as error:
        raise _environment_unreadable(error) from error


def _environment_unreadable(error: OSError) -> TaskEnvironmentUnreadable:
    return TaskEnvironmentUnreadable(
        "Its Python environment is there and could not be read "
        f"({error.strerror}). It is kept"
    )


def _publish_text(path: Path, text: str) -> None:
    """Write one small Host-private file durably and replace it atomically."""

    staged = path.with_name(f".{path.name}.{uuid.uuid4().hex}.staging")
    try:
        with staged.open("x", encoding="utf-8") as target:
            os.chmod(staged, 0o600)
            target.write(text)
            target.flush()
            os.fsync(target.fileno())
        staged.replace(path)
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        staged.unlink(missing_ok=True)


def _venv_python_minor(venv: Path) -> str | None:
    """The `major.minor` the venv's `pyvenv.cfg` records, or None if it has none."""

    if venv.is_symlink() or not venv.is_dir():
        return None
    recorded = _read_kept(venv / "pyvenv.cfg")
    if recorded is None:
        return None
    for line in recorded.decode("utf-8", errors="replace").splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() == "version_info":
            return ".".join(value.strip().split(".")[:2])
    return None


def _runtime_python_minor() -> str:
    return f"{sys.version_info.major}.{sys.version_info.minor}"


class TreeDiscardPort(Protocol):
    def discard(self, tree: Path) -> None: ...


# The build owner publishes its completed staging proof before the atomic
# rename. Existing entries join one proof of their exact on-disk fingerprint.
_PROVEN_SEALED_RUNTIMES = ConcurrentPreparation[
    tuple[TaskEnvironmentSeedIdentity, EnvironmentFingerprint], None
]()


class TaskEnvironmentBirth(BaseModel):
    """Host provisioning receipt; kernel identity attests the born directory only."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    birth_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    directory_device: int = Field(ge=0)
    directory_inode: int = Field(gt=0)
    # The `uv pip freeze` lines the last install did not bring back.
    missing: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)

    def permission_object(
        self, instance_id: InstanceId
    ) -> PythonEnvironmentPermissionObject:
        return PythonEnvironmentPermissionObject(
            instance_id=instance_id,
            context_id=self.context_id,
            environment_identity=self.birth_id,
        )


def _environment_directory_identity(path: Path) -> tuple[int, int]:
    descriptor = os.open(
        path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    )
    try:
        observed = os.fstat(descriptor)
        return observed.st_dev, observed.st_ino
    finally:
        os.close(descriptor)


class TaskEnvironmentProvision(StrEnum):
    """What `ensure` found: the environment kept, made, or made anew over one.

    REBUILT is an environment that holds again all its install record lists: the
    Agent finds what it installed, so it is not told of a replacement. REPLACED
    is one that lacks packages, or stands for one that was in use and lost the
    files code put there itself; the first code on it is told.
    """

    REUSED = "reused"
    CREATED = "created"
    REBUILT = "rebuilt"
    REPLACED = "replaced"


class SealedRuntime:
    """The one read-only runtime every sandbox child of one seed identity runs on.

    It is the shared, identity-keyed build of the sandbox-runtime dependency
    group, built at most once across the Host
    and proven at most once per identity per process. No sandbox writes it and
    no environment is cloned from it.
    """

    def __init__(
        self,
        *,
        seed: TaskEnvironmentSeed,
        runner: TaskEnvironmentCommandRunner,
        shared_cache: SharedTaskEnvironmentCache,
    ) -> None:
        self._seed = seed
        self._runner = runner
        self._shared_cache = shared_cache
        self._entries: dict[TaskEnvironmentSeedIdentity, Path] = {}
        self._reader_leases: list[IO[bytes]] = []
        self._host_launcher = Path(sys.executable).absolute()
        self._host_support_roots = tuple(
            dict.fromkeys(
                (
                    Path(sys.base_prefix).absolute(),
                    Path(sys.base_exec_prefix).absolute(),
                )
            )
        )

    @property
    def uv_cache(self) -> Path:
        return self._shared_cache.uv_cache

    def hold_build_inputs(self) -> AbstractAsyncContextManager[None]:
        return self._shared_cache.hold_build_inputs()

    async def require_prepared_entry(self) -> Path:
        """Validate this seed's existing entry; never provision a replacement."""
        identity = await self._seed.identity()
        current = await self._entry_if_current(self._shared_cache, identity)
        if current is None:
            raise RuntimeError(
                "task_environment.SealedRuntime: prepared runtime is missing or stale; "
                "run mise exec -- just prepare"
            )
        self._entries[identity] = current
        return current

    def _python_source(
        self, entry: Path, identity: TaskEnvironmentSeedIdentity
    ) -> PythonRuntimeSource:
        return capture_python_runtime_source(
            entry=entry,
            site_packages=_site_packages_path(entry),
            seed_identity=(identity.perdura, identity.perdura_abi),
            host_launcher=self._host_launcher,
            host_support_roots=self._host_support_roots,
        )

    async def require_python_runtime_source(self) -> PythonRuntimeSource:
        """Select this owner's prepared runtime without building or reading a Task selector."""
        identity = await self._seed.identity()
        entry = await self._entry_if_current(self._shared_cache, identity)
        if entry is None:
            raise RuntimeError(
                "Sealed Python source is missing or stale; prepare the runtime before use"
            )
        self._entries[identity] = entry
        source = await to_thread.run_sync(self._python_source, entry, identity)
        source.require_current()
        return source

    async def entry(self) -> Path:
        """Return the proven runtime of the current seed identity, built at most once.

        The first read is unlocked so a warm cache never pays for the lock;
        the second happens under it, because another process may have
        finished publishing while this one waited.
        """

        cache = self._shared_cache
        identity = await self._seed.identity()
        try:
            current = await self._entry_if_current(cache, identity)
        except SealedRuntimeDamaged:
            # Repaired below, under the build lock.
            current = None
        if current is not None:
            if identity not in self._entries:
                await self.enforce_bound(identity)
            self._entries[identity] = current
            return current

        async def build_or_reuse() -> Path:
            try:
                current = await self._entry_if_current(cache, identity)
            except SealedRuntimeDamaged as damaged:
                # Under the build lock a process that found the same damage has
                # already rebuilt it, which the check above then accepts.
                logger.warning(
                    "[task-environment] rebuilding a damaged runtime: {}", damaged
                )
                await to_thread.run_sync(cache.discard_entry, identity)
                current = None
            if current is not None:
                return current
            entry_path = cache.entry(identity)

            def path_occupied(path: Path) -> bool:
                return path.exists() or path.is_symlink()

            if await to_thread.run_sync(path_occupied, entry_path):
                raise RuntimeError(
                    "task_environment.shared_cache: the stable path is occupied "
                    "by a tree this seed cannot accept; "
                    f"entry={str(entry_path)!r}"
                )
            staging = await to_thread.run_sync(cache.open_staging, identity)
            async with cache.hold_build_inputs():
                await self._create_seeded_environment(
                    staging,
                    location="task_environment.shared_cache",
                )
            await to_thread.run_sync(seal_read_only, staging)
            fingerprint = await to_thread.run_sync(_environment_fingerprint, staging)
            if fingerprint is not None:
                source = await to_thread.run_sync(
                    self._python_source, staging, identity
                )
                _PROVEN_SEALED_RUNTIMES.publish(
                    (identity, (*fingerprint, *source.fingerprint)), None
                )
            await to_thread.run_sync(cache.publish, staging, identity)
            accepted = await self._entry_if_current(cache, identity)
            if accepted is None:
                raise RuntimeError(
                    "task_environment.shared_cache: publication did not leave "
                    "an acceptable tree at the stable path; "
                    f"entry={str(entry_path)!r}"
                )
            return accepted

        entry = await shared_build(
            cache,
            identity,
            build_or_reuse,
            downloads=await self._python_downloads(),
        )
        self._entries[identity] = entry
        await self.enforce_bound(identity)
        return entry

    async def enforce_bound(self, identity: TaskEnvironmentSeedIdentity) -> None:
        """Enforce retention for sealed runtimes and rebuildable inputs."""

        cache = self._shared_cache
        bound = cache.bound
        if bound is None:
            return
        await to_thread.run_sync(cache.record_use, identity)
        evicted = await to_thread.run_sync(cache.evict_beyond_bound, identity)
        if evicted:
            logger.info("[task-environment] evicted sealed runtimes keys={}", evicted)
        try:
            reclaimed = await to_thread.run_sync(cache.reclaim_build_inputs)
        except OSError as error:
            logger.warning(
                "[task-environment] could not retire build inputs: {}", error
            )
            return
        if reclaimed is not None:
            logger.info(
                "[task-environment] retired build inputs over budget; size={} max_bytes={}",
                reclaimed,
                bound.uv_cache_max_bytes,
            )

    async def _python_downloads(self) -> Path:
        """Where uv puts a Python it downloads for this build, as uv resolves it.

        The build's own `uv venv` downloads a uv-managed Python on a fresh
        machine, into this directory rather than the staging tree or uv cache,
        so the build's progress window watches it too.
        """

        async with self.hold_build_inputs():
            resolved = await _run_within(
                self._runner,
                ("uv", "python", "dir"),
                env=_uv_environment(self._shared_cache.uv_cache),
                location="task_environment.shared_cache",
            )
        if resolved.returncode != 0:
            raise RuntimeError(
                "task_environment.shared_cache: uv could not name its Python "
                f"install directory; returncode={resolved.returncode!r} "
                f"stderr={stderr_text(resolved.stderr)!r}"
            )
        directory = Path(resolved.stdout.decode("utf-8", errors="strict").strip())
        if not directory.is_absolute():
            raise RuntimeError(
                "task_environment.shared_cache: uv named no absolute Python "
                f"install directory; stdout={resolved.stdout!r}"
            )
        return directory

    def proven_entries(self) -> tuple[Path, ...]:
        """Every runtime this Host has handed a sandbox, which it must be able to read."""

        return tuple(dict.fromkeys(self._entries.values()))

    def distributions(self) -> frozenset[str]:
        """Canonical names of what the runtimes this Host provisioned hold."""

        names: set[str] = set()
        for entry in self.proven_entries():
            manifest = _read_seed_manifest(entry)
            names.update(
                canonicalize_name(line.split("==", 1)[0]) for line in manifest.installed
            )
        return frozenset(names)

    async def _entry_if_current(
        self,
        cache: SharedTaskEnvironmentCache,
        identity: TaskEnvironmentSeedIdentity,
    ) -> Path | None:
        entry = cache.entry(identity)
        if not entry.exists() and not entry.is_symlink():
            return None
        # Take the lease before trusting the tree, and hold it for this
        # runtime's lifetime once the tree is accepted, including later imports
        # through the same path. Releasing it on a rejection lets eviction
        # remove an unused entry. Publication never retargets the path.
        lease = await to_thread.run_sync(cache.acquire_reader, identity)
        accepted = False
        try:
            if not entry.exists() and not entry.is_symlink():
                return None
            manifest = await to_thread.run_sync(_read_seed_manifest_if_valid, entry)
            if manifest is None or manifest.identity != identity:
                return None
            await to_thread.run_sync(seal_read_only, entry)
            try:
                source = await to_thread.run_sync(self._python_source, entry, identity)
            except (OSError, RuntimeError, ValueError):
                return None
            source.require_current()
            await self._prove_once(entry, identity)
            source.require_current()
            accepted = True
            return entry
        finally:
            if accepted:
                self._reader_leases.append(lease)
            else:
                await to_thread.run_sync(cache.release_reader, lease)

    async def _prove_once(
        self, entry: Path, identity: TaskEnvironmentSeedIdentity
    ) -> None:
        """Hold the runtime to the metadata refusals and a real import probe, once.

        A runtime whose on-disk fingerprint changed since its proof is proved
        again.
        """

        fingerprint = await to_thread.run_sync(_environment_fingerprint, entry)
        source = await to_thread.run_sync(self._python_source, entry, identity)
        source.require_current()
        if fingerprint is None:
            await self._prove_environment(entry)
            return
        await _PROVEN_SEALED_RUNTIMES.resolve(
            (identity, (*fingerprint, *source.fingerprint)),
            partial(self._prove_published, entry),
        )
        source.require_current()

    async def _create_seeded_environment(
        self,
        environment_root: Path,
        *,
        location: str,
    ) -> tuple[Path, tuple[str, ...]]:
        """Build one sealed runtime. Called only under its build lock."""

        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(_remove_tree, environment_root)
            # The Host's own interpreter: uv builds the venv on its base
            # installation, so no other Python is searched for or downloaded.
            command = (
                "uv",
                "venv",
                "--no-python-downloads",
                "--python",
                sys.executable,
                str(environment_root),
            )
            # No clock: the build's progress window bounds it.
            created = await self._runner.run(
                command,
                env=_uv_environment(self._shared_cache.uv_cache),
                timeout=None,
            )
            if created.returncode != 0:
                stderr = stderr_text(created.stderr)
                raise RuntimeError(
                    f"{location}: uv failed to create Task environment; "
                    f"environment_root={str(environment_root)!r} "
                    f"returncode={created.returncode!r} stderr={stderr!r}"
                )
            await self._seed(environment_root, uv_cache=self._shared_cache.uv_cache)
            await self._prove_environment(environment_root)
            environment_python = find_environment_python(environment_root)
            if environment_python is None:
                raise RuntimeError(
                    f"{location}: seeded environment has no Python; "
                    f"environment_root={str(environment_root)!r}"
                )
            baseline = await self._freeze(environment_python, location=location)
            identity = await self._seed.identity()
            await to_thread.run_sync(
                _write_seed_manifest,
                environment_root,
                baseline,
                identity,
            )
            cleanup.pop_all()
        return environment_python, baseline

    async def _prove_published(self, entry: Path) -> None:
        await to_thread.run_sync(_verify_recorded_files, entry)
        await self._prove_environment(entry)

    async def _prove_environment(self, environment_root: Path) -> None:
        identity = await self._seed.identity()
        source = await to_thread.run_sync(
            self._python_source, environment_root, identity
        )
        source.require_current()
        await to_thread.run_sync(_validate_environment_metadata, environment_root)
        environment_python = source.launcher
        probe = (
            "from pathlib import Path; "
            "import perdura.infra.runtime.sandbox.bootstrap as bootstrap; "
            "print(Path(bootstrap.__file__).resolve())"
        )
        completed = await _run_within(
            self._runner,
            (str(environment_python), "-c", probe),
            # The venv uses the base interpreter's standard library, which can
            # be inside the sealed macOS application bundle.
            env=bounded_child_environment(
                CORE_ENVIRONMENT_NAMES, PYTHONDONTWRITEBYTECODE="1"
            ),
            location="task_environment.SealedRuntime._prove_environment",
        )
        source.require_current()
        if completed.returncode != 0:
            stderr = stderr_text(completed.stderr)
            raise RuntimeError(
                "task_environment.SealedRuntime._prove_environment: perdura import failed; "
                f"environment_root={str(environment_root)!r} "
                f"returncode={completed.returncode!r} stderr={stderr!r}"
            )
        imported = Path(
            completed.stdout.decode("utf-8", errors="strict").strip()
        ).resolve()
        if imported.is_relative_to(environment_root):
            return
        raise RuntimeError(
            "task_environment.SealedRuntime._prove_environment: perdura resolved outside "
            f"the sealed runtime; environment_root={str(environment_root)!r} "
            f"imported={str(imported)!r}"
        )

    async def _freeze(
        self,
        venv_python: Path,
        *,
        location: str,
    ) -> tuple[str, ...]:
        freeze_command = (
            "uv",
            "pip",
            "freeze",
            "--python",
            str(venv_python),
        )
        frozen = await _run_within(
            self._runner,
            freeze_command,
            env=_uv_environment(self._shared_cache.uv_cache),
            location=location,
        )
        if frozen.returncode != 0:
            stderr = stderr_text(frozen.stderr)
            raise RuntimeError(
                f"{location}: uv failed to inspect installed packages; "
                f"returncode={frozen.returncode!r} stderr={stderr!r}"
            )
        return tuple(
            sorted(
                line.strip()
                for line in frozen.stdout.decode(
                    "utf-8",
                    errors="replace",
                ).splitlines()
                if line.strip() and " @ " not in line
            )
        )


class TaskEnvironmentRuntimeSource(Protocol):
    @property
    def uv_cache(self) -> Path: ...
    def hold_build_inputs(self) -> AbstractAsyncContextManager[None]: ...
    async def entry(self) -> Path: ...


@dataclass(frozen=True)
class EnvironmentChange:
    """One change of a venv, which its record states for as long as it lasts.

    A change that is cut off leaves the record, whoever cut it: nothing can
    tell afterwards what it had done.
    """

    manager: TaskEnvironmentManager
    held: str | None
    """What the venv held; None when an earlier change that was cut off says it."""

    async def begin(self) -> None:
        if self.held is not None:
            await self.manager.publish_record(self.held)

    async def ended(self) -> None:
        if self.held is None:
            await self.manager.restate_record()
        else:
            self.manager.withdraw_record()


class TaskEnvironmentManager:
    """Own one Context's Python environment and serialize its provision and reclaim.

    The environment is the Context's own venv, created empty with the sealed
    runtime's Python; the Agent installs into it through `me.packages`.
    The sandbox child imports the sealed runtime first and this venv second.
    A tree that leaves -- a venv of
    another Python minor version, or the whole venv at Context delete -- is
    discarded by one rename.
    """

    def __init__(
        self,
        runtime_root: Path,
        *,
        runtime: TaskEnvironmentRuntimeSource,
        runner: TaskEnvironmentCommandRunner,
        discard: TreeDiscardPort,
    ) -> None:
        self._runtime_root = runtime_root.resolve()
        self._runtime = runtime
        self._runner = runner
        self._discard = discard
        self._lock = Lock()

    async def ensure(
        self, *, context_id: ContextId, shared_dir: Path
    ) -> TaskEnvironmentProvision:
        """Provision this environment before the first sandbox boot."""

        async with self._lock:
            return await self._ensure_unlocked(
                context_id=context_id, shared_dir=shared_dir
            )

    async def reclaim(self) -> None:
        """Discard this Context's venv; a missing venv is success."""

        async with self._lock:
            venv = runtime_environment_root(self._runtime_root)
            if venv.exists() or venv.is_symlink():
                self._discard.discard(venv)
            self._birth_path.unlink(missing_ok=True)
            self._record_path.unlink(missing_ok=True)

    async def evict(self, still_closed: Callable[[], Awaitable[bool]]) -> bool:
        """Record what this closed Context's venv holds, then discard the venv.

        `still_closed` is asked under the lock provisioning holds, so a reopen
        either provisions after this eviction, rebuilding from the record, or
        is seen here and keeps the venv. The record is published before the
        rename, so a crash between them leaves the venv, and the next eviction
        records it again. Returns whether a venv was evicted.
        """

        async with self._lock:
            if not await still_closed():
                return False
            venv = runtime_environment_root(self._runtime_root)
            if not (venv.exists() or venv.is_symlink()):
                return False
            if _read_kept(self._record_path) is None:
                await self.publish_record(await self._installed())
            self._discard.discard(venv)
            self._birth_path.unlink(missing_ok=True)
            return True

    async def _installed(self) -> str:
        """What the venv holds, and what it still lacks."""

        interpreter = find_venv_python(self._runtime_root)
        held = (
            ""
            if interpreter is None or self.environment_root.is_symlink()
            else await self._freeze(interpreter)
        )
        receipt = self._receipt()
        if receipt is None or not receipt.missing:
            return held
        lines = held.splitlines()
        present = {_distribution_name(line) for line in lines}
        return _as_record(
            (
                *lines,
                *(
                    line
                    for line in receipt.missing
                    if _distribution_name(line) not in present
                ),
            )
        )

    async def publish_record(self, installed: str) -> None:
        await to_thread.run_sync(_publish_text, self._record_path, installed)

    async def _freeze(self, interpreter: Path) -> str:
        async with self._runtime.hold_build_inputs():
            frozen = await _run_within(
                self._runner,
                ("uv", "pip", "freeze", "--python", str(interpreter)),
                env=_uv_environment(self._runtime.uv_cache),
                location="task_environment.record",
            )
        if frozen.returncode != 0:
            raise RuntimeError(
                "task_environment.record: uv could not list the Context venv; "
                f"returncode={frozen.returncode!r} "
                f"stderr={stderr_text(frozen.stderr)!r}"
            )
        return frozen.stdout.decode("utf-8")

    async def _install(self, interpreter: Path, lines: tuple[str, ...]) -> int | None:
        """Install these distributions; uv's exit code, or None when it was cut off."""

        await self.publish_record(_as_record(lines))
        if not lines:
            return 0
        try:
            async with self._runtime.hold_build_inputs():
                rebuilt = await self._runner.run(
                    (
                        "uv",
                        "pip",
                        "install",
                        "--python",
                        str(interpreter),
                        "--requirements",
                        str(self._record_path),
                    ),
                    env=_uv_environment(
                        self._runtime.uv_cache, UV_PYTHON_DOWNLOADS="never"
                    ),
                    timeout=_ENVIRONMENT_REBUILD_TIMEOUT_SECONDS,
                )
        except TimeoutError:
            return None
        if rebuilt.returncode != 0:
            logger.warning(
                "[task-environment] recorded environment could not be "
                "rebuilt; returncode={} stderr={}",
                rebuilt.returncode,
                stderr_text(rebuilt.stderr),
            )
        code = rebuilt.returncode
        return code if code is not None and 0 <= code < 128 else None

    @property
    def _birth_path(self) -> Path:
        return self._runtime_root.parent / f".{self._runtime_root.name}-birth.json"

    @property
    def _record_path(self) -> Path:
        """What the venv held before it was evicted or began to change.

        Beside a venv it states that a change is under way or was cut off, so
        that venv is rebuilt and not used.
        """

        return self._runtime_root.parent / f".{self._runtime_root.name}-installed.txt"

    @property
    def runtime_root(self) -> Path:
        return self._runtime_root

    @property
    def environment_root(self) -> Path:
        return runtime_environment_root(self._runtime_root)

    def _receipt(self) -> TaskEnvironmentBirth | None:
        """The receipt beside the venv, or None when it is absent or damaged."""

        recorded = _read_kept(self._birth_path)
        if recorded is None:
            return None
        try:
            return TaskEnvironmentBirth.model_validate_json(recorded)
        except ValueError:
            return None

    def _read_birth(self, context_id: ContextId) -> TaskEnvironmentBirth | None:
        birth = self._receipt()
        if birth is None:
            return None
        if birth.context_id != context_id:
            raise PermissionError(
                "Managed Python environment belongs to another Context"
            )
        if self.environment_root.is_symlink():
            return None
        try:
            actual = _environment_directory_identity(self.environment_root)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as error:
            raise _environment_unreadable(error) from error
        if actual != (birth.directory_device, birth.directory_inode):
            return None
        return birth

    def require_birth(self, context_id: ContextId) -> TaskEnvironmentBirth:
        birth = self._read_birth(context_id)
        if birth is None or find_venv_python(self._runtime_root) is None:
            raise PermissionError(
                "Managed Python environment has no current provisioning receipt"
            )
        return birth

    @asynccontextmanager
    async def lease(
        self, *, context_id: ContextId, expected_birth: str, changes: bool
    ) -> AsyncIterator[EnvironmentChange]:
        """Exclude replacement and reclaim while one admitted environment effect runs.

        An effect that `changes` the venv says through what it is given when its
        change begins and when it has ended.
        """
        async with self._lock:
            birth = self.require_birth(context_id)
            if birth.birth_id != expected_birth:
                raise PermissionError("The prepared Python environment was replaced")
            held = (
                await self._installed()
                if changes and _read_kept(self._record_path) is None
                else None
            )
            yield EnvironmentChange(self, held)
            if self.require_birth(context_id) != birth:
                raise PermissionError("The running Python environment was replaced")

    async def restate_record(self) -> None:
        """Let a rebuild that is already due bring back what the venv holds now."""

        await self.publish_record(await self._installed())

    def withdraw_record(self) -> None:
        self._record_path.unlink(missing_ok=True)

    async def _ensure_unlocked(
        self, *, context_id: ContextId, shared_dir: Path
    ) -> TaskEnvironmentProvision:
        await to_thread.run_sync(self._runtime_root.mkdir, 0o755, True, True)
        await to_thread.run_sync(shared_dir.mkdir, 0o755, True, True)
        birth = self._read_birth(context_id)
        recorded = _read_kept(self._record_path)
        runtime = await self._runtime.entry()
        venv = runtime_environment_root(self._runtime_root)
        usable = (
            await to_thread.run_sync(_venv_python_minor, venv)
            == _runtime_python_minor()
            and find_venv_python(self._runtime_root) is not None
            and birth is not None
            and recorded is None
        )
        if usable and birth is not None and not birth.missing:
            return TaskEnvironmentProvision.REUSED
        # What code put into a venv itself is in no record.
        lost_files = birth is not None and not usable
        existed = venv.exists() or venv.is_symlink()
        if usable:
            recorded = (await self._installed()).encode()
        else:
            if existed:
                self._discard.discard(venv)
            self._birth_path.unlink(missing_ok=True)
            await self._create_empty_venv(venv, runtime)
        listed = () if recorded is None else tuple(recorded.decode().splitlines())
        # A distribution whose own file is gone cannot come back; it is left
        # out, so the others are still installed.
        wanted = tuple(line for line in listed if not _names_a_lost_file(line))
        interpreter = find_venv_python(self._runtime_root)
        if _venv_python_minor(venv) != _runtime_python_minor() or interpreter is None:
            raise RuntimeError(
                "Task environment construction did not publish a usable interpreter"
            )
        exit_code = 0 if recorded is None else await self._install(interpreter, wanted)
        installed = exit_code == 0
        device, inode = _environment_directory_identity(venv)
        birth = TaskEnvironmentBirth(
            context_id=context_id,
            birth_id=uuid.uuid4().hex,
            directory_device=device,
            directory_inode=inode,
            missing=() if installed else wanted,
        )
        receipt = self._birth_path.with_name(
            f".environment-birth-{uuid.uuid4().hex}.json"
        )
        try:
            with receipt.open("x", encoding="utf-8") as target:
                os.chmod(receipt, 0o600)
                target.write(birth.model_dump_json())
            receipt.replace(self._birth_path)
        finally:
            receipt.unlink(missing_ok=True)
        # The record has served once the new birth is published; a later
        # eviction writes a fresh one. An install that was cut off leaves it.
        if exit_code is not None:
            self.withdraw_record()
        if recorded is not None and installed and wanted == listed and not lost_files:
            return TaskEnvironmentProvision.REBUILT
        return (
            TaskEnvironmentProvision.REPLACED
            if existed or recorded is not None
            else TaskEnvironmentProvision.CREATED
        )

    async def _create_empty_venv(self, venv: Path, runtime: Path) -> None:
        runtime_python = find_environment_python(runtime)
        if runtime_python is None:
            raise RuntimeError(
                "task_environment.ensure: the sealed runtime has no Python; "
                f"runtime={str(runtime)!r}"
            )
        async with self._runtime.hold_build_inputs():
            created = await _run_within(
                self._runner,
                ("uv", "venv", "--python", str(runtime_python), str(venv)),
                env=_uv_environment(self._runtime.uv_cache),
                location="task_environment.ensure",
            )
        if created.returncode != 0:
            stderr = stderr_text(created.stderr)
            raise RuntimeError(
                "task_environment.ensure: uv failed to create the Context venv; "
                f"environment_root={str(venv)!r} "
                f"returncode={created.returncode!r} stderr={stderr!r}"
            )


__all__ = [
    "PERDURA_ABI_BUILD_FINGERPRINT_ENV",
    "PERDURA_BUILD_FINGERPRINT_ENV",
    "PERDURA_TASK_ENVIRONMENT_BUILD_PROFILE_ENV",
    "SANDBOX_RUNTIME_GROUP",
    "TASK_RUNTIME_BUILD_PROFILE",
    "EnvironmentChange",
    "SealedRuntime",
    "SealedRuntimeDamaged",
    "TaskEnvironmentBirth",
    "TaskEnvironmentCommandRunner",
    "TaskEnvironmentManager",
    "TaskEnvironmentProvision",
    "TaskEnvironmentRuntimeSource",
    "TaskEnvironmentSeedIdentity",
    "TreeDiscardPort",
]
