"""Compile source placement intent without attesting a native filesystem view."""

from collections.abc import Callable
from pathlib import Path, PureWindowsPath
from typing import Self

from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.execution.sandbox import SandboxFileBoundary, SandboxFileRange
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import FilesystemPermissionObject
from perdura.primitive.identities import ContextId, InstanceId
from pydantic import BaseModel, ConfigDict, model_validator


def _comparison_parts(path: Path) -> tuple[str, ...]:
    # Match pathlib's native flavour comparison without constructing every
    # parent Path. The original parts remain the source for relative suffixes.
    parts = path.parts
    return (
        tuple(part.lower() for part in parts)
        if isinstance(path, PureWindowsPath)
        else parts
    )


class FilesystemSourceBinding(BaseModel):
    """A source construction origin and its planned native-view placement."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    native_root: Path
    identity: FilesystemIdentity

    @model_validator(mode="after")
    def _require_canonical_native_root(self) -> Self:
        if (
            not self.native_root.is_absolute()
            or ".." in self.native_root.parts
            or str(self.native_root).startswith("//")
        ):
            raise ValueError(
                "Filesystem source placement must be canonical and absolute"
            )
        return self


class FilesystemSourceRegistry(BaseModel):
    """Derived source placement; permission answers remain in CurrentFilePolicy."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    instance_id: InstanceId
    bindings: tuple[FilesystemSourceBinding, ...] = ()

    @model_validator(mode="after")
    def _require_own_instance(self) -> Self:
        if any(item.identity.instance_id != self.instance_id for item in self.bindings):
            raise ValueError("Filesystem source belongs to another Instance")
        roots: dict[Path, FilesystemIdentity] = {}
        for binding in self.bindings:
            previous = roots.setdefault(binding.native_root, binding.identity)
            if previous != binding.identity:
                raise ValueError("Native source placement has conflicting identities")
        return self

    def object_at(
        self,
        path: Path,
        *,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> FilesystemPermissionObject:
        if not path.is_absolute() or ".." in path.parts or str(path).startswith("//"):
            raise ValueError("Native source lookup requires a canonical absolute path")
        native = path
        native_parts = _comparison_parts(native)
        matches = tuple(
            item
            for item in self.bindings
            if native_parts[: len(item.native_root.parts)]
            == _comparison_parts(item.native_root)
        )
        if not matches:
            raise PermissionError("Native path has no registered filesystem source")
        binding = max(reversed(matches), key=lambda item: len(item.native_root.parts))
        if binding.identity.instance_id != self.instance_id:
            raise ValueError("Filesystem source belongs to another Instance")
        return FilesystemPermissionObject(
            instance_id=binding.identity.instance_id,
            namespace=binding.identity.namespace,
            owner_context_id=binding.identity.owner_context_id,
            path=str(
                Path(binding.identity.path)
                / Path(*native.parts[len(binding.native_root.parts) :])
            ),
            extent=extent,
        )

    def native_ranges(
        self, target: FilesystemPermissionObject
    ) -> tuple[SandboxFileBoundary, ...]:
        if target.instance_id != self.instance_id:
            raise ValueError("Filesystem target belongs to another Instance")
        candidates: list[tuple[Path, FilesystemIdentity]] = []
        source_target = Path(target.path)
        target_parts = _comparison_parts(source_target)
        for binding in self.bindings:
            identity = binding.identity
            if (
                identity.instance_id,
                identity.namespace,
                identity.owner_context_id,
            ) != (
                target.instance_id,
                target.namespace,
                target.owner_context_id,
            ):
                continue
            source_root = Path(identity.path)
            root_parts = _comparison_parts(source_root)
            if target_parts[: len(root_parts)] == root_parts:
                candidates.append(
                    (
                        binding.native_root
                        / Path(*source_target.parts[len(root_parts) :]),
                        target.identity,
                    )
                )
            elif (
                target.extent is FilesystemObjectExtent.DIRECTORY
                and root_parts[: len(target_parts)] == target_parts
            ):
                candidates.append((binding.native_root, identity))
        ranges: list[SandboxFileBoundary] = []
        for native, expected in candidates:
            native_parts = _comparison_parts(native)
            if self.object_at(native).identity != expected:
                continue
            exclusions = (
                tuple(
                    SandboxFileRange(
                        path=str(item.native_root),
                        extent=FilesystemObjectExtent.DIRECTORY,
                    )
                    for item in self.bindings
                    if item.native_root != native
                    and _comparison_parts(item.native_root)[: len(native_parts)]
                    == native_parts
                    and self.object_at(item.native_root).identity
                    != expected.model_copy(
                        update={
                            "path": str(
                                Path(expected.path)
                                / Path(*item.native_root.parts[len(native_parts) :])
                            )
                        }
                    )
                )
                if target.extent is FilesystemObjectExtent.DIRECTORY
                else ()
            )
            ranges.append(
                SandboxFileBoundary(
                    path=str(native),
                    extent=target.extent,
                    excluded_ranges=exclusions,
                )
            )
        return tuple(dict.fromkeys(ranges))


def source_binding(
    instance_id: InstanceId,
    root: Path,
    namespace: FilesystemNamespace,
    owner: ContextId | None,
    *,
    logical_root: str | None = None,
    resolve: Callable[[Path], Path],
) -> FilesystemSourceBinding:
    native_root = resolve(root)
    if namespace is FilesystemNamespace.TASK and logical_root is None:
        raise ValueError("Task source construction requires its explicit logical root")
    if namespace is FilesystemNamespace.HOST and logical_root is not None:
        raise ValueError("Host source identity uses its actual canonical path")
    return FilesystemSourceBinding(
        native_root=native_root,
        identity=FilesystemIdentity(
            instance_id=instance_id,
            namespace=namespace,
            owner_context_id=owner,
            path=str(native_root) if logical_root is None else logical_root,
        ),
    )
