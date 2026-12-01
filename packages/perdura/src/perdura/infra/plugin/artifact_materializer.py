"""Pinned Resource-backed Plugin artifact materialization."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from perdura.abi.execution.workdir import (
    PLUGINS_ROOT_RELATIVE,
    PRIVATE_PLUGINS_ROOT_RELATIVE,
    PRIVATE_SKILLS_ROOT_RELATIVE,
    RUNTIME_ARTIFACT_COPIES_DIRECTORY,
)
from perdura.abi.plugin.filesystem import (
    ArtifactCopyDisposition,
    ArtifactCopyResult,
    ArtifactCopyScope,
    PluginFilesystemPlaneSpec,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.infra.plugin.message_definition_package import VerifiedPluginPackage
from perdura.infra.plugin.package_archive import (
    CanonicalPluginPackage,
    PluginMcpDiscovery,
    PluginSkillDiscovery,
    discover_plugin_mcp_servers,
    discover_plugin_skills,
    read_plugin_package_contents,
)
from perdura.primitive.durable_io import (
    PublicationMode,
    ensure_directory,
    make_directories,
    sync_published_file,
    write_bytes,
)
from perdura.primitive.identities import (
    PluginContentDigest,
    PluginName,
    PluginVersion,
)
from pydantic import BaseModel, ConfigDict


class PinnedPluginArtifactBinding(BaseModel):
    """Exact committed package identity selected by the owning Actor state."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest
    manifest: PluginManifest


class ResolvedPluginPackage(BaseModel):
    """Effective plugin package bytes plus identity, resolved from a binding.

    The single value an effective plugin's byte-level consumers (artifact
    materialization, skill body projection) share: the exact package content
    reachable through the binding, with the manifest owned by the binding record.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    content: bytes
    content_digest: PluginContentDigest
    manifest: PluginManifest


def materialize_pinned_plugin_artifacts(
    *,
    binding: PinnedPluginArtifactBinding,
    package: CanonicalPluginPackage | VerifiedPluginPackage | ResolvedPluginPackage,
    scope: ArtifactCopyScope,
    target_root: Path,
    marker_root: Path,
    storage_guard: Callable[[], None],
) -> tuple[ArtifactCopyResult, ...]:
    """Converge one exact pinned package into its derived Plugin namespace."""

    storage_guard()
    manifest, archive_files = _validated_package(binding, package)
    try:
        discovered = discover_plugin_skills(archive_files)
    except ValueError:
        discovered = PluginSkillDiscovery()
    try:
        mcp = discover_plugin_mcp_servers(archive_files)
    except ValueError:
        mcp = PluginMcpDiscovery()
    if mcp.declarations:
        _materialize_package_root(
            binding=binding,
            archive_files=archive_files,
            scope=scope,
            target_root=target_root,
            marker_root=marker_root,
            storage_guard=storage_guard,
        )
    results: list[ArtifactCopyResult] = []
    planes = (
        *((spec, False) for spec in manifest.filesystem),
        *((spec, True) for spec in discovered.filesystem),
    )
    for spec, skill_plane in planes:
        if spec.scope is not scope:
            continue
        files = _select_source_files(
            archive_files,
            package_relative_source=spec.package_relative_source,
        )
        results.append(
            _materialize_spec(
                binding=binding,
                package=package,
                spec=spec,
                skill_plane=skill_plane,
                scope=scope,
                files=files,
                target_root=target_root,
                marker_root=marker_root,
                storage_guard=storage_guard,
            )
        )
    return tuple(results)


def _materialize_package_root(
    *,
    binding: PinnedPluginArtifactBinding,
    archive_files: dict[str, bytes],
    scope: ArtifactCopyScope,
    target_root: Path,
    marker_root: Path,
    storage_guard: Callable[[], None],
) -> Path:
    """Materialize the exact package root required by a package-owned MCP."""

    storage_guard()
    resolved_owner_root = target_root.resolve()
    plugin_root = _plugin_root(resolved_owner_root, binding.name, scope)
    if not plugin_root.is_relative_to(
        _plugin_root(resolved_owner_root, binding.name, scope).parent.resolve()
    ):
        raise ValueError(
            "artifact_materializer._materialize_package_root target escapes the "
            f"Plugin namespace; name={binding.name!r} target={str(plugin_root)!r}"
        )
    if plugin_root.exists():
        if not plugin_root.is_dir() or plugin_root.is_symlink():
            raise ValueError(
                "artifact_materializer._materialize_package_root target is not a "
                f"real directory; name={binding.name!r} target={str(plugin_root)!r}"
            )
        storage_guard()
        shutil.rmtree(plugin_root)
    storage_guard()
    make_directories(plugin_root)
    for relative, content in archive_files.items():
        target = (plugin_root / PurePosixPath(relative)).resolve()
        if not target.is_relative_to(plugin_root):
            raise ValueError(
                "artifact_materializer._materialize_package_root member escapes "
                f"the Plugin root; name={binding.name!r} member={relative!r}"
            )
        storage_guard()
        make_directories(target.parent)
        storage_guard()
        target.write_bytes(content)
    marker = artifact_copy_marker_path(
        marker_root=marker_root,
        binding=binding,
        scope=scope,
        plugin_relative_target="package-root",
    )
    storage_guard()
    make_directories(marker.parent)
    storage_guard()
    marker.write_text(
        json.dumps(
            {
                "name": str(binding.name),
                "version": str(binding.version),
                "content_digest": str(binding.content_digest),
                "scope": scope.value,
                "plugin_relative_target": "package-root",
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return plugin_root


def _plugin_root(target_root: Path, name: PluginName, scope: ArtifactCopyScope) -> Path:
    relative_root = (
        PRIVATE_PLUGINS_ROOT_RELATIVE
        if scope is ArtifactCopyScope.RUN
        else PLUGINS_ROOT_RELATIVE
    )
    return (target_root / relative_root / str(name)).resolve()


def _plane_root(
    target_root: Path,
    name: PluginName,
    scope: ArtifactCopyScope,
    spec: PluginFilesystemPlaneSpec,
    *,
    skill_plane: bool,
) -> tuple[Path, PurePosixPath]:
    """The root a plane lands under and its path below that root.

    A Skill plane declares ``skills/<skill>/<directory>``. Its Run copy lands at
    ``skills/<package>/<skill>/<directory>`` below the Agent directory, apart from
    the Plugin draft root, so a checkout of the package never meets it.
    """

    relative = PurePosixPath(spec.plugin_relative_target)
    if skill_plane and scope is ArtifactCopyScope.RUN:
        return (
            (target_root / PRIVATE_SKILLS_ROOT_RELATIVE / str(name)).resolve(),
            relative.relative_to("skills"),
        )
    return _plugin_root(target_root, name, scope), relative


def artifact_copy_marker_path(
    *,
    marker_root: Path,
    binding: PinnedPluginArtifactBinding,
    scope: ArtifactCopyScope,
    plugin_relative_target: str,
) -> Path:
    """Path of the marker recording one plugin's materialization at one scope.

    The plugin owns a directory, so the filename carries only the two facts that
    vary within it: the copy scope and the plugin-relative target.
    """

    plugin_root = (
        marker_root.resolve() / RUNTIME_ARTIFACT_COPIES_DIRECTORY / str(binding.name)
    ).resolve()
    marker = (plugin_root / f"{scope.value}__{plugin_relative_target}.json").resolve()
    if not marker.is_relative_to(plugin_root):
        raise ValueError(
            "artifact_materializer.artifact_copy_marker_path: marker escapes its "
            f"Plugin root; name={binding.name!r} scope={scope.value!r} "
            f"target={plugin_relative_target!r}"
        )
    return marker


def _validated_package(
    binding: PinnedPluginArtifactBinding,
    package: CanonicalPluginPackage | VerifiedPluginPackage | ResolvedPluginPackage,
) -> tuple[PluginManifest, dict[str, bytes]]:
    contents = read_plugin_package_contents(
        package.content, expected_digest=PluginContentDigest(package.content_digest)
    )
    if contents.digest != binding.content_digest:
        raise ValueError(
            "artifact_materializer._validated_package binding digest mismatch; "
            f"name={binding.name!r} expected={binding.content_digest!r} "
            f"actual={contents.digest!r}"
        )
    manifest = contents.canonical_manifest()
    files = dict(contents.members)
    if manifest != binding.manifest:
        raise ValueError(
            "artifact_materializer._validated_package manifest differs from binding; "
            f"name={binding.name!r} version={binding.version!r}"
        )
    return manifest, files


def _select_source_files(
    archive_files: dict[str, bytes],
    *,
    package_relative_source: str,
) -> tuple[tuple[str, bytes], ...]:
    prefix = f"{package_relative_source}/"
    selected = tuple(
        (name.removeprefix(prefix), content)
        for name, content in sorted(archive_files.items())
        if name.startswith(prefix)
    )
    if not selected:
        raise ValueError(
            "artifact_materializer._select_source_files declared source is absent; "
            f"package_relative_source={package_relative_source!r}"
        )
    return selected


def _materialize_spec(
    *,
    binding: PinnedPluginArtifactBinding,
    package: CanonicalPluginPackage | VerifiedPluginPackage | ResolvedPluginPackage,
    spec: PluginFilesystemPlaneSpec,
    skill_plane: bool,
    scope: ArtifactCopyScope,
    files: tuple[tuple[str, bytes], ...],
    target_root: Path,
    marker_root: Path,
    storage_guard: Callable[[], None],
) -> ArtifactCopyResult:
    storage_guard()
    resolved_owner_root = target_root.resolve()
    plugin_root, relative_target = _plane_root(
        resolved_owner_root, binding.name, scope, spec, skill_plane=skill_plane
    )
    destination = (plugin_root / relative_target).resolve()
    if not destination.is_relative_to(plugin_root):
        raise ValueError(
            "artifact_materializer._materialize_spec target escapes Plugin root; "
            f"name={binding.name!r} target={spec.plugin_relative_target!r}"
        )
    if destination.exists() and not destination.is_dir():
        raise ValueError(
            "artifact_materializer._materialize_spec target is not a directory; "
            f"name={binding.name!r} target={spec.plugin_relative_target!r}"
        )
    targets = _validated_targets(
        binding=binding,
        destination=destination,
        files=files,
    )
    changed = False
    copied_files = 0
    for target, content in targets:
        storage_guard()
        if materialize_confined_file(
            root=destination,
            target=target,
            content=content,
            before_mutation=storage_guard,
        ):
            copied_files += 1
            changed = True
    marker = artifact_copy_marker_path(
        marker_root=marker_root,
        binding=binding,
        scope=spec.scope,
        plugin_relative_target=spec.plugin_relative_target,
    )
    marker_payload = json.dumps(
        {
            "name": str(binding.name),
            "version": str(binding.version),
            "content_digest": package.content_digest,
            "scope": spec.scope.value,
            "package_relative_source": spec.package_relative_source,
            "plugin_relative_target": spec.plugin_relative_target,
        },
        sort_keys=True,
    ).encode("utf-8")
    storage_guard()
    if not marker.is_file() or marker.read_bytes() != marker_payload:
        ensure_directory(marker.parent)
        storage_guard()
        write_bytes(
            marker,
            marker_payload,
            permissions=0o600,
            mode=PublicationMode.REPLACE,
            before_mutation=storage_guard,
        )
    else:
        storage_guard()
        sync_published_file(marker)
    return ArtifactCopyResult(
        owner=str(binding.name),
        scope=spec.scope,
        plugin_relative_target=spec.plugin_relative_target,
        disposition=(
            ArtifactCopyDisposition.COPIED
            if changed
            else ArtifactCopyDisposition.SKIPPED
        ),
        copied_file_count=copied_files,
        copied_directory_count=0,
    )


def _validated_targets(
    *,
    binding: PinnedPluginArtifactBinding,
    destination: Path,
    files: tuple[tuple[str, bytes], ...],
) -> tuple[tuple[Path, bytes], ...]:
    targets: list[tuple[Path, bytes]] = []
    for relative_path, content in files:
        target = (destination / relative_path).resolve()
        if not target.is_relative_to(destination):
            raise ValueError(
                "artifact_materializer._validated_targets file escapes target; "
                f"name={binding.name!r} path={relative_path!r}"
            )
        if target.exists() and not target.is_file():
            raise ValueError(
                "artifact_materializer._validated_targets file conflicts with directory; "
                f"name={binding.name!r} path={relative_path!r}"
            )
        targets.append((target, content))
    return tuple(targets)


def materialize_confined_file(
    *,
    root: Path,
    target: Path,
    content: bytes,
    before_mutation: Callable[[], None] | None = None,
) -> bool:
    """Atomically write ``content`` to ``target`` under ``root``, skipping if equal.

    The shared write primitive for pinned plugin artifacts and Task attachment
    materialization: idempotent (skip-if-equal), atomic (temp file, fsync, then
    replace), and confined (``target`` must resolve under ``root``). Returns
    ``True`` when bytes were written, ``False`` when an identical file already
    existed. An owner's optional mutation guard also protects staged publication
    and failure cleanup.
    """

    if before_mutation is not None:
        before_mutation()
    resolved_root = root.resolve()
    resolved_target = target.resolve()
    if not resolved_target.is_relative_to(resolved_root):
        raise ValueError(
            "artifact_materializer.materialize_confined_file: target escapes root; "
            f"root={resolved_root!r} target={resolved_target!r}"
        )
    if resolved_target.is_file() and resolved_target.read_bytes() == content:
        sync_published_file(resolved_target)
        return False
    if before_mutation is not None:
        before_mutation()
    ensure_directory(resolved_target.parent)
    write_bytes(
        resolved_target,
        content,
        permissions=0o600,
        mode=PublicationMode.REPLACE,
        before_mutation=before_mutation,
    )
    return True


__all__ = [
    "PinnedPluginArtifactBinding",
    "ResolvedPluginPackage",
    "artifact_copy_marker_path",
    "materialize_confined_file",
    "materialize_pinned_plugin_artifacts",
]
