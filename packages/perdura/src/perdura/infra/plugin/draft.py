"""Filesystem adapter for Plugin authoring under the Task filesystem capabilities."""

from __future__ import annotations

import os
from contextlib import AsyncExitStack, ExitStack
from pathlib import Path, PurePosixPath

from perdura.abi.execution.context import (
    FilesystemCreationPort,
    FilesystemEntryPort,
    FilesystemTargetPort,
    StepKernelCtx,
)
from perdura.abi.execution.workdir import (
    PRIVATE_PACKAGES_ROOT_RELATIVE,
    PRIVATE_PLUGINS_ROOT_RELATIVE,
    FileAccess,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.host_ports import PreparedEffect, PreparedEffectPort
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.app.plugin.package import PluginArchiveWrite
from perdura.app.plugin_scaffold import PluginScaffold
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import PluginName, PluginVersion


async def prepare_plugin_archive_write(
    *, ctx: StepKernelCtx, intent: PluginArchiveWrite
) -> PreparedEffectPort:
    """Hold finite output routes without creating a directory or writing bytes."""
    destination = PurePosixPath(intent.destination)
    if not destination.is_absolute() or ".." in destination.parts:
        raise ValueError("Plugin output requires a canonical absolute destination")
    if intent.directory:
        if destination.name != _normalized_name(str(intent.name)):
            raise ValueError("Plugin draft destination does not match its exact name")
        for member in intent.files:
            relative = PurePosixPath(member.path)
            if not relative.parts or relative.is_absolute() or ".." in relative.parts:
                raise ValueError(
                    "Plugin draft member must remain inside its destination"
                )
        paths = (
            str(destination),
            *(str(destination / member.path) for member in intent.files),
        )
    else:
        if destination.name != f"{intent.name}-{intent.version}.zip":
            raise ValueError(
                "Plugin archive destination does not match its canonical filename"
            )
        if len(intent.files) != 1 or intent.files[0].path:
            raise ValueError(
                "Plugin archive output requires exactly one frozen byte stream"
            )
        paths = (str(destination), str(destination.with_suffix(".zip.tmp")))
    leases = ExitStack()
    targets: dict[str, FilesystemEntryPort] = {}
    creations: dict[str, FilesystemCreationPort] = {}
    existing: dict[str, FilesystemTargetPort] = {}
    missing: set[str] = set()
    requirements: list[PermissionRequirement] = []
    aliases: dict[PermissionRequirement, tuple[FilesystemPermissionObject, ...]] = {}

    def retain_aliases(
        requirement: PermissionRequirement,
        targets: tuple[FilesystemPermissionObject, ...],
    ) -> None:
        aliases[requirement] = tuple(
            dict.fromkeys((*aliases.get(requirement, ()), *targets))
        )

    try:
        for path in dict.fromkeys(paths):
            target: FilesystemEntryPort
            try:
                found = ctx.prepare_filesystem_target(path, follow_final_symlink=False)
                leases.callback(found.close)
                existing[path] = found
                target = found
            except FileNotFoundError:
                creation = ctx.prepare_filesystem_creation(path)
                leases.callback(creation.close)
                creations[path] = creation
                target = creation
                missing.add(path)
                for (
                    identity,
                    requested,
                    component_aliases,
                ) in creation.missing_ancestor_requirements(creation.observe_route()):
                    requirement = PermissionRequirement(
                        object=FilesystemPermissionObject(**identity.model_dump()),
                        level=PermissionLevel.READ_WRITE,
                    )
                    requirements.append(requirement)
                    retain_aliases(
                        requirement,
                        tuple(
                            FilesystemPermissionObject(**alias.model_dump())
                            for alias in dict.fromkeys((requested, *component_aliases))
                            if alias != identity
                        ),
                    )
            targets[path] = target
            admission = await ctx.admit_filesystem(
                target, required_access=FileAccess.READ_WRITE
            )
            requirements.append(admission.requirement)
            retain_aliases(admission.requirement, admission.refusal_aliases)
        requirements_tuple = tuple(dict.fromkeys(requirements))
        aliases_tuple = tuple(aliases.items())
        owner = (ctx.instance_id, ctx.context_id, ctx.run_id, ctx.operation_id)

        async def invoke(
            value: PluginArchiveWrite, current: StepKernelCtx
        ) -> JsonObject:
            if (
                value != intent
                or (
                    current.instance_id,
                    current.context_id,
                    current.run_id,
                    current.operation_id,
                )
                != owner
            ):
                raise PermissionError(
                    "Prepared Plugin output belongs to another invocation"
                )
            await current.require_permissions(
                requirements_tuple,
                ownership=current.filesystem_ownership,
                refusal_aliases=aliases_tuple,
            )
            async with AsyncExitStack() as admitted:
                routes_by_path = {
                    path: await admitted.enter_async_context(
                        current.admit_filesystem_route(
                            target, required_access=FileAccess.READ_WRITE
                        )
                    )
                    for path, target in targets.items()
                }
                # Every absence witness is checked and every original parent is
                # borrowed before our first mkdir invalidates shared missing tails.
                with ExitStack() as borrowed:
                    routes: dict[str, tuple[int, tuple[str, ...]]] = {}
                    for path, target in targets.items():
                        if path in missing:
                            creation = creations[path]
                            routes[path] = (
                                borrowed.enter_context(
                                    creation.borrow_existing_parent(
                                        routes_by_path[path]
                                    )
                                ),
                                creation.missing_components,
                            )
                        else:
                            parent, name = borrowed.enter_context(
                                target.borrow_parent(routes_by_path[path])
                            )
                            routes[path] = (parent, (name,))
                    if value.directory and str(destination) not in missing:
                        raise ValueError(_existing_draft_message(destination))
                    created: dict[tuple[int, int, tuple[str, ...]], int] = {}

                    def parent_for(
                        path: str, *, create_final_directory: bool = False
                    ) -> tuple[int, str]:
                        base, tail = routes[path]
                        base_stat = os.fstat(base)
                        parent = base
                        count = len(tail) if create_final_directory else len(tail) - 1
                        for index, name in enumerate(tail[:count], 1):
                            key = (base_stat.st_dev, base_stat.st_ino, tail[:index])
                            held = created.get(key)
                            if held is None:
                                os.mkdir(name, mode=0o700, dir_fd=parent)
                                held = os.open(
                                    name,
                                    os.O_RDONLY
                                    | os.O_DIRECTORY
                                    | os.O_NOFOLLOW
                                    | os.O_CLOEXEC,
                                    dir_fd=parent,
                                )
                                borrowed.callback(os.close, held)
                                created[key] = held
                            parent = held
                        return parent, tail[-1]

                    def write_file(
                        path: str, content: bytes, *, exclusive: bool
                    ) -> None:
                        parent, name = parent_for(path)
                        flags = os.O_WRONLY | os.O_CLOEXEC | os.O_NOFOLLOW
                        flags |= os.O_CREAT | os.O_EXCL if exclusive else os.O_TRUNC
                        descriptor = os.open(name, flags, 0o600, dir_fd=parent)
                        try:
                            remaining = memoryview(content)
                            while remaining:
                                written = os.write(descriptor, remaining)
                                if written == 0:
                                    raise OSError(
                                        "Plugin output write made no progress"
                                    )
                                remaining = remaining[written:]
                        finally:
                            os.close(descriptor)

                    if value.directory:
                        parent_for(str(destination), create_final_directory=True)
                        for member in value.files:
                            write_file(
                                str(destination / member.path),
                                member.content,
                                exclusive=True,
                            )
                    else:
                        temporary = str(destination.with_suffix(".zip.tmp"))
                        # An existing temporary route is held too; it cannot be
                        # exchanged for a symlink before it is opened.
                        if temporary not in missing:
                            with existing[temporary].open_descriptor(
                                routes_by_path[temporary], os.O_WRONLY | os.O_TRUNC
                            ) as descriptor:
                                remaining = memoryview(value.files[0].content)
                                while remaining:
                                    written = os.write(descriptor, remaining)
                                    if written == 0:
                                        raise OSError(
                                            "Plugin output write made no progress"
                                        )
                                    remaining = remaining[written:]
                        else:
                            write_file(
                                temporary, value.files[0].content, exclusive=True
                            )
                        source_parent, source_name = parent_for(temporary)
                        destination_parent, destination_name = parent_for(
                            str(destination)
                        )
                        os.replace(
                            source_name,
                            destination_name,
                            src_dir_fd=source_parent,
                            dst_dir_fd=destination_parent,
                        )
            result: JsonObject = {
                "name": value.name,
                "version": value.version,
                "path": value.destination,
            }
            if value.content_digest is not None:
                result["content_digest"] = value.content_digest
                result["components"] = list(value.components)
            return result

        return PreparedEffect(
            provider_input=intent,
            _execute=invoke,
            requirements=requirements_tuple,
            ownership=ctx.filesystem_ownership,
            refusal_aliases=aliases_tuple,
            _close=leases.close,
        )
    except BaseException:
        leases.close()
        raise


def checkout_plugin_package_draft(
    *,
    entries: tuple[tuple[str, bytes], ...],
    private_root: Path,
    name: PluginName,
    version: PluginVersion,
) -> JsonObject:
    destination = (
        private_root.resolve()
        / PRIVATE_PLUGINS_ROOT_RELATIVE
        / _normalized_name(str(name))
    )
    make_directories(destination.parent)
    if destination.exists():
        raise ValueError(
            "Plugin checkout destination already exists; refusing to overwrite "
            f"local edits path={destination!s} name={str(name)!r} version={str(version)!r}"
        )
    destination.mkdir()
    for member, content in entries:
        relative = PurePosixPath(member)
        output = destination.joinpath(*relative.parts)
        make_directories(output.parent)
        output.write_bytes(content)
    return _workspace_result(name, version, destination)


def initialize_plugin_draft(
    *,
    private_root: Path,
    scaffold: PluginScaffold,
) -> JsonObject:
    normalized_name = _normalized_name(str(scaffold.name))
    destination = (
        private_root.resolve() / PRIVATE_PLUGINS_ROOT_RELATIVE / normalized_name
    )
    if destination.exists():
        raise ValueError(_existing_draft_message(destination))
    output_paths: list[tuple[Path, str]] = []
    for scaffold_file in scaffold.files:
        relative_path = PurePosixPath(scaffold_file.relative_path)
        if relative_path.is_absolute() or ".." in relative_path.parts:
            raise ValueError(
                "Plugin scaffold file must remain inside its private root; "
                f"path={scaffold_file.relative_path!r}"
            )
        output_paths.append(
            (destination.joinpath(*relative_path.parts), scaffold_file.content)
        )
    make_directories(destination)
    for output_path, content in output_paths:
        make_directories(output_path.parent)
        output_path.write_text(content, encoding="utf-8")
    return _workspace_result(scaffold.name, scaffold.version, destination)


def resolve_plugin_draft_path(
    filesystem_projection: ContextFilesystemProjection,
    raw_path: str,
) -> Path:
    """Resolve one Agent-supplied absolute capability path to an existing draft.

    The sole read-side resolver for `workspace.plugins.dev.pack`'s source directory: the Task
    filesystem projection already owns confinement, symlink resolution, and
    capability-root refusal for every Agent-supplied absolute path, so this only adds
    the postcondition specific to a Plugin draft -- that the resolved path is an
    existing directory.
    """

    resolved = filesystem_projection.resolve_path(Path(raw_path))
    if not resolved.is_dir():
        raise ValueError(
            "Plugin draft path must be an existing directory under a declared "
            "Task filesystem capability; "
            f"path={raw_path!r} resolved={resolved!s}"
        )
    return resolved


def resolve_plugin_install_source(
    filesystem_projection: ContextFilesystemProjection,
    raw_path: str,
) -> tuple[Path, bool]:
    """Resolve one Agent-supplied absolute capability path to an install source.

    Returns the resolved path and whether it is a source directory (``True``)
    or a canonical ZIP (``False``).
    """

    resolved = filesystem_projection.resolve_path(Path(raw_path))
    if resolved.is_dir():
        return resolved, True
    if resolved.is_file() and resolved.suffix == ".zip":
        return resolved, False
    raise ValueError(
        "Plugin install source must be a source directory or .zip file under a "
        f"declared Task filesystem capability; path={raw_path!r} resolved={resolved!s}"
    )


def task_package_root(private_root: Path) -> Path:
    return private_root.resolve() / PRIVATE_PACKAGES_ROOT_RELATIVE


def _normalized_name(name: str) -> str:
    normalized = name.strip()
    if not normalized:
        raise ValueError("PluginName must be non-empty")
    if Path(normalized).name != normalized or normalized in {".", ".."}:
        raise ValueError(f"PluginName must be one path segment; name={name!r}")
    if (
        not normalized[0].isalpha()
        or not normalized.replace("_", "").replace("-", "").isalnum()
    ):
        raise ValueError(
            "PluginName must start with a letter and contain only lowercase "
            f"letters, digits, underscores, and hyphens; name={name!r}"
        )
    if normalized != normalized.lower():
        raise ValueError(f"PluginName must be lowercase; name={name!r}")
    return normalized


def _existing_draft_message(destination: Path | PurePosixPath) -> str:
    return (
        f"Plugin draft already exists at {destination}. Edit that draft to update "
        "the app, or create a reference draft under a temporary name and delete "
        "it when finished."
    )


def _workspace_result(
    name: PluginName,
    version: PluginVersion,
    destination: Path,
) -> JsonObject:
    return {
        "name": name,
        "version": version,
        "path": str(destination.resolve()),
    }


__all__ = [
    "checkout_plugin_package_draft",
    "initialize_plugin_draft",
    "resolve_plugin_draft_path",
    "resolve_plugin_install_source",
    "task_package_root",
]
