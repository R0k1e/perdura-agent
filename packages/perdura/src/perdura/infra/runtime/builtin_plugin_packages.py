"""Package-owned builtin Plugin loading."""

from __future__ import annotations

import ast
import json
import os
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Lock

from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.surfaces import RESERVED_SURFACE_BUCKET_NAMES
from perdura.infra.plugin.manager import PluginPackage, PluginPackageLoadError
from perdura.infra.plugin.message_definition_package import (
    BuiltinPluginPackageIdentity,
    LoadedPluginMessageArtifacts,
    materialize_message_declarations,
)
from perdura.infra.plugin.package_archive import (
    CanonicalPluginPackage,
    build_canonical_source_members,
    canonical_source_members,
    read_plugin_package_contents,
)
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.primitive.identities import PluginName, PluginVersion
from pydantic import ValidationError


def builtin_plugins_root() -> Path:
    return Path(__file__).resolve().parents[2] / "plugins" / "builtin"


_SHIPPED_LOCK = Lock()
_shipped: tuple[CanonicalPluginPackage, ...] | None = None


def shipped_builtin_plugin_packages() -> tuple[CanonicalPluginPackage, ...]:
    """The shipped Builtin packages, canonicalized once per process.

    The shipped sources are this process's own code, like the Builtin modules
    it imports, so every Host start, settings command and check of the
    process uses one result. Concurrent first callers wait for one attempt; a
    failed attempt is not kept, so a later caller tries again.
    """

    global _shipped
    with _SHIPPED_LOCK:
        if _shipped is None:
            _shipped = canonical_builtin_plugin_packages()
        return _shipped


def canonical_builtin_plugin_packages(
    source_root: Path | None = None,
) -> tuple[CanonicalPluginPackage, ...]:
    """Canonicalize every Builtin package in memory, writing nothing."""

    resolved_source = (
        builtin_plugins_root() if source_root is None else source_root.resolve()
    )
    if not resolved_source.is_dir():
        raise PluginPackageLoadError(
            f"Builtin Plugin root is not a directory; root={resolved_source!s}"
        )
    source_bytes: dict[Path, bytes] = {}
    source_imports: dict[bytes, tuple[str, ...]] = {}
    source_locations: dict[str, tuple[tuple[str, Path], ...]] = {}
    return tuple(
        _canonical_builtin_package(
            resolved_source,
            manifest_path,
            source_bytes,
            source_imports,
            source_locations,
        )
        for manifest_path in _iter_manifest_paths(resolved_source)
    )


@contextmanager
def open_builtin_plugin_package_snapshot(
    store: PluginPackageRootStore,
    packages: Iterable[CanonicalPluginPackage],
    *,
    names: frozenset[str] | None = None,
) -> Iterator[tuple[PluginPackage, ...]]:
    """Hold one immutable Builtin package snapshot from the Instance store.

    The caller captures canonical packages before opening its cache. Holding
    never resamples mutable source; the verified digest entries stay held for
    the block. `names` selects the Builtins the caller imports.
    """

    captured = tuple(packages)
    available = frozenset(
        (package.manifest.name, package.manifest.version) for package in captured
    )
    selected = tuple(
        package
        for package in captured
        if names is None or str(package.manifest.name) in names
    )
    with ExitStack() as holds:
        snapshots: list[PluginPackage] = []
        for package in selected:
            root = holds.enter_context(store.hold(package))
            identity = store.module_package(
                name=package.manifest.name,
                content_digest=package.content_digest,
                root=root,
            )
            snapshots.append(
                PluginPackage(
                    manifest=package.manifest,
                    root=root,
                    content=package.content,
                    content_digest=package.content_digest,
                    declarations=store.declaration_document(
                        package, available_plugins=available, trusted_builtin=True
                    )[0],
                    lease_lock=identity.lease_lock,
                )
            )
        yield tuple(snapshots)


# Each missing document costs one spawned validation interpreter, which is CPU
# bound; the ceiling bounds the interpreters alive at once on a large machine.
ADMISSION_WORKER_CEILING = 8


def admission_worker_count() -> int:
    """How many Builtin documents are admitted at once on this machine."""

    return max(1, min(os.cpu_count() or 1, ADMISSION_WORKER_CEILING))


def prepare_builtin_plugin_declarations(
    store: PluginPackageRootStore,
    packages: Iterable[CanonicalPluginPackage],
    *,
    names: frozenset[str] | None = None,
    workers: int | None = None,
) -> None:
    """Prepare missing digest artifacts before entering metadata-only scopes.

    Documents that miss every cache are admitted concurrently, at most
    `workers` at a time, each in its own isolated validation child. The first
    failure in package order is raised after cancelling work not yet started.
    """

    captured = tuple(packages)
    available = frozenset(
        (package.manifest.name, package.manifest.version) for package in captured
    )
    selected = tuple(
        package
        for package in captured
        if names is None or str(package.manifest.name) in names
    )
    width = min(len(selected), workers or admission_worker_count())
    if width <= 1:
        for package in selected:
            store.declaration_document(
                package, available_plugins=available, trusted_builtin=True
            )
        return
    with ThreadPoolExecutor(
        max_workers=width, thread_name_prefix="builtin-declarations"
    ) as pool:
        attempts = [
            pool.submit(
                store.declaration_document,
                package,
                available_plugins=available,
                trusted_builtin=True,
            )
            for package in selected
        ]
        try:
            for attempt in attempts:
                attempt.result()
        except BaseException:
            for attempt in attempts:
                attempt.cancel()
            raise


def load_builtin_plugin_message_artifacts(
    packages: Iterable[CanonicalPluginPackage | PluginPackage],
    *,
    scope: MessageScope,
) -> LoadedPluginMessageArtifacts:
    package_artifacts = []
    for package in packages:
        if not isinstance(package, PluginPackage) or package.declarations is None:
            raise ValueError(
                "Builtin message metadata requires an admitted declaration document"
            )
        if package.content_digest is None:
            raise ValueError("Builtin message metadata requires a content digest")
        package_artifacts.append(
            materialize_message_declarations(
                package.declarations.message_definitions,
                package.declarations.message_presentations,
                package=PluginModulePackage(
                    name=package.manifest.name,
                    content_digest=package.content_digest,
                    root=package.root,
                    lease_lock=package.lease_lock,
                ),
                scope=scope,
            )
        )
    return LoadedPluginMessageArtifacts(
        definitions=tuple(
            definition
            for artifacts in package_artifacts
            for definition in artifacts.definitions
        ),
        presentations=tuple(
            presentation
            for artifacts in package_artifacts
            for presentation in artifacts.presentations
        ),
    )


def builtin_plugin_package_identities(
    packages: Iterable[CanonicalPluginPackage | PluginPackage],
) -> frozenset[BuiltinPluginPackageIdentity]:
    identities: set[BuiltinPluginPackageIdentity] = set()
    for package in packages:
        content_digest = package.content_digest
        if content_digest is None:
            raise ValueError(
                "Builtin Plugin package identity requires a canonical digest; "
                f"name={package.manifest.name!r} version={package.manifest.version!r}"
            )
        identities.add(
            (
                PluginName(package.manifest.name),
                PluginVersion(package.manifest.version),
                content_digest,
            )
        )
    return frozenset(identities)


def builtin_plugin_package_members(
    package: CanonicalPluginPackage,
) -> frozenset[str]:
    """The package-relative member paths of one canonical Builtin package."""

    return frozenset(
        read_plugin_package_contents(
            package.content, expected_digest=package.content_digest
        ).members
    )


def read_plugin_manifest(path: Path) -> PluginManifest:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return PluginManifest.model_validate(raw)
    except (
        OSError,
        TypeError,
        ValueError,
        ValidationError,
        json.JSONDecodeError,
    ) as error:
        raise PluginPackageLoadError(
            "read_plugin_manifest failed; "
            f"path={path!s} reason={type(error).__name__}: {error}"
        ) from error


def _iter_manifest_paths(root: Path) -> tuple[Path, ...]:
    return tuple(
        sorted(
            {
                *root.glob("*/plugin.json"),
                *root.glob("*/*/plugin.json"),
            }
        )
    )


def _canonical_builtin_package(
    root: Path,
    manifest_path: Path,
    source_bytes: dict[Path, bytes],
    source_imports: dict[bytes, tuple[str, ...]],
    source_locations: dict[str, tuple[tuple[str, Path], ...]],
) -> CanonicalPluginPackage:
    parts = manifest_path.relative_to(root).parts
    if len(parts) not in (2, 3):
        raise PluginPackageLoadError(
            "Builtin Plugin manifest has invalid package layout; "
            f"root={root!s} path={manifest_path!s} parts={parts!r}"
        )
    if len(parts) == 3 and parts[0] in RESERVED_SURFACE_BUCKET_NAMES:
        raise PluginPackageLoadError(
            "Builtin Plugin namespace uses a reserved surface name; "
            f"path={manifest_path!s} namespace={parts[0]!r}"
        )
    package_root = manifest_path.parent.resolve()
    members = {
        member.path: _source_content(package_root / member.path, source_bytes)
        for member in canonical_source_members(package_root)
    }
    return build_canonical_source_members(
        package_root,
        _capture_shared_plugin_sources(
            root, package_root, members, source_bytes, source_imports, source_locations
        ),
    )


def _capture_shared_plugin_sources(
    builtin_root: Path,
    package_root: Path,
    members: dict[str, bytes],
    source_bytes: dict[Path, bytes],
    source_imports: dict[bytes, tuple[str, ...]],
    source_locations: dict[str, tuple[tuple[str, Path], ...]],
) -> dict[str, bytes]:
    """Capture the static Plugin source closure without importing its code."""

    plugin_sources = builtin_plugins_root().resolve().parent
    captured = dict(members)
    pending = [content for name, content in members.items() if name.endswith(".py")]
    visited: set[Path] = set()
    while pending:
        content = pending.pop()
        imports = source_imports.get(content)
        if imports is None:
            imports = _imported_plugin_modules(content)
            source_imports[content] = imports
        for module in imports:
            locations = source_locations.get(module)
            if locations is None:
                locations = _plugin_source_locations(
                    module, builtin_root, plugin_sources
                )
                source_locations[module] = locations
            for member, resolved in locations:
                if resolved in visited or resolved.is_relative_to(package_root):
                    continue
                visited.add(resolved)
                source = _source_content(resolved, source_bytes)
                captured[member] = source
                pending.append(source)
    return captured


def _plugin_source_locations(
    module: str, builtin_root: Path, plugin_sources: Path
) -> tuple[tuple[str, Path], ...]:
    parts = module.split(".")
    if parts[:3] == ["perdura", "plugins", "builtin"]:
        source_base = builtin_root.joinpath(*parts[3:])
    else:
        source_base = plugin_sources.joinpath(*parts[2:])
    relative = "/".join(parts)
    return tuple(
        (member, candidate.resolve())
        for member, candidate in (
            (f"{relative}.py", source_base.with_suffix(".py")),
            (f"{relative}/__init__.py", source_base / "__init__.py"),
        )
        if candidate.is_file()
    )


def _source_content(path: Path, captured: dict[Path, bytes]) -> bytes:
    resolved = path.resolve()
    remembered = captured.get(resolved)
    if remembered is not None:
        return remembered
    content = resolved.read_bytes()
    captured[resolved] = content
    return content


def _imported_plugin_modules(content: bytes) -> tuple[str, ...]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(content)):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.add(node.module)
            modules.update(f"{node.module}.{alias.name}" for alias in node.names)
    return tuple(
        sorted(module for module in modules if module.startswith("perdura.plugins."))
    )


__all__ = [
    "PluginPackage",
    "PluginPackageLoadError",
    "builtin_plugin_package_identities",
    "builtin_plugin_package_members",
    "builtin_plugins_root",
    "canonical_builtin_plugin_packages",
    "load_builtin_plugin_message_artifacts",
    "open_builtin_plugin_package_snapshot",
    "read_plugin_manifest",
]
