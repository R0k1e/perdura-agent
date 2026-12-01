"""Physical Context placement independent of logical containment depth."""

from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.workdir import RUNTIME_MEDIA_INPUTS_DIRECTORY
from perdura.abi.plugin.manifest import plugin_name
from perdura.infra.persistence.instance.store_layout import (
    SQLITE_JOURNAL_SIDECAR_SUFFIXES,
    instance_cache_root,
    instance_contexts_root,
)
from perdura.kernel.context.filesystem import ContextFilesystemRoots
from perdura.kernel.context.workspace import workspace_of
from perdura.kernel.execution.termination import core_dump_path
from perdura.primitive.identities import ContextId

if TYPE_CHECKING:
    from perdura.kernel.instance.context_provisioning import ContextDirectory


def context_store_root(instance_root: Path, context_id: ContextId) -> Path:
    identity_segment = sha256(str(context_id).encode("utf-8")).hexdigest()
    return instance_contexts_root(instance_root) / identity_segment


def context_store_path(instance_root: Path, context_id: ContextId) -> Path:
    return context_store_root(instance_root, context_id) / "domain.db"


def context_resources_root(instance_root: Path, context_id: ContextId) -> Path:
    return context_store_root(instance_root, context_id) / "resources"


def context_media_inputs_root(instance_root: Path, context_id: ContextId) -> Path:
    """Raw `file.show` inputs a retained turn replays; history, not cache.

    Any Run of the Context writes here and every prompt that retains a turn
    reads its media back, whichever Run showed it.
    """
    return (
        context_store_root(instance_root, context_id) / RUNTIME_MEDIA_INPUTS_DIRECTORY
    )


def context_workspace_root(instance_root: Path, context_id: ContextId) -> Path:
    return context_store_root(instance_root, context_id) / "workspace"


def context_shared_root(instance_root: Path, context_id: ContextId) -> Path:
    """The Context's one private directory, `me.agentdir`, across its Runs."""
    return context_store_root(instance_root, context_id) / "shared"


def context_app_data_dir(instance_root: Path, context_id: ContextId, name: str) -> Path:
    """Resolve an admitted app name under the using Context's Agent directory."""
    path = (
        context_shared_root(instance_root.resolve(), context_id)
        / "apps"
        / plugin_name(name)
    )
    if path.resolve() != path:
        raise ValueError("App data directory must stay at its Context-owned path")
    return path


def context_runtime_state_root(instance_root: Path, context_id: ContextId) -> Path:
    """Runtime bookkeeping of the Context, outside every Agent-visible directory.

    Plugin artifact materialization markers live here, never below `me.agentdir`.
    """
    return context_store_root(instance_root, context_id) / "runtime-state"


def context_memory_root(instance_root: Path, context_id: ContextId) -> Path:
    return context_workspace_root(instance_root, context_id) / "memory"


def context_plugin_data_root(instance_root: Path, context_id: ContextId) -> Path:
    """Plugin-owned data of the Context, outside every Agent capability."""
    return context_store_root(instance_root, context_id) / "plugin-data"


def context_namespace_root(instance_root: Path, context_id: ContextId) -> Path:
    """The Context's namespace head generation; state, never cache."""
    return context_store_root(instance_root, context_id) / "namespace"


def context_environment_root(instance_root: Path, context_id: ContextId) -> Path:
    """The directory holding the Context's one Python environment (`.venv`)."""
    return context_store_root(instance_root, context_id) / "environment"


CONTEXT_RUNTIME_CACHE_AREA = "context-runtime"


def context_runtime_cache_key(context_id: ContextId) -> str:
    return sha256(str(context_id).encode("utf-8")).hexdigest()


def context_runtime_root(instance_root: Path, context_id: ContextId) -> Path:
    """The Context's cache entry: everything a residency can rebuild or lose."""
    return (
        instance_cache_root(instance_root)
        / CONTEXT_RUNTIME_CACHE_AREA
        / context_runtime_cache_key(context_id)
    )


def context_runtime_artifacts_root(instance_root: Path, context_id: ContextId) -> Path:
    return context_runtime_root(instance_root, context_id) / "artifacts"


def context_filesystem_roots(
    instance_root: Path, context_id: ContextId
) -> ContextFilesystemRoots:
    """The Context-owned directories of a Context that records no folder."""
    return ContextFilesystemRoots(
        workspace=context_workspace_root(instance_root, context_id),
        shared=context_shared_root(instance_root, context_id),
        workspace_owner_context_id=context_id,
        workspace_namespace=FilesystemNamespace.TASK,
    )


WORKSPACE_FOLDER_MEMORY_RELATIVE = PurePosixPath(".perdura") / "memory"
"""Where the memory of a workspace on an existing folder lives inside it."""


class ContextDirectories:
    """The one resolver of a Context's workspace and memory directories.

    A workspace of Personal may record an existing Host folder at provisioning;
    that folder is then its workspace and holds its memory beneath `.perdura`.
    Every other Context uses its own directories under its Context root.
    """

    def __init__(
        self, *, instance_root: Path, directory: Callable[[], ContextDirectory]
    ) -> None:
        self._instance_root = instance_root
        self._directory = directory

    @property
    def instance_root(self) -> Path:
        return self._instance_root

    def workspace_folder(self, context_id: ContextId) -> Path | None:
        """The existing folder the Context's provisioning recorded, if any."""
        folder = next(
            (
                entry.intent.workspace_folder
                for entry in self._directory().entries
                if entry.intent.context_id == context_id
            ),
            None,
        )
        return None if folder is None else Path(folder)

    def shared_workspace_folder(self, context_id: ContextId) -> Path | None:
        """The existing folder the Context's workspace works in, at any depth."""
        intents = {
            entry.intent.context_id: entry.intent for entry in self._directory().entries
        }
        chain: list[ContextId] = []
        current: ContextId | None = context_id
        while current is not None and current in intents:
            chain.append(current)
            current = intents[current].parent_context_id
        if not chain:
            return None
        owner = workspace_of((item, intents[item].layer) for item in chain)
        return None if owner is None else self.workspace_folder(owner)

    def workspace(self, context_id: ContextId) -> Path:
        folder = self.workspace_folder(context_id)
        return (
            context_workspace_root(self._instance_root, context_id)
            if folder is None
            else folder
        )

    def memory(self, context_id: ContextId) -> Path:
        folder = self.workspace_folder(context_id)
        return (
            context_memory_root(self._instance_root, context_id)
            if folder is None
            else folder / WORKSPACE_FOLDER_MEMORY_RELATIVE
        )

    def memory_relative(self, context_id: ContextId) -> str:
        """The memory directory as a path inside the Context's workspace."""
        return (
            self.memory(context_id).relative_to(self.workspace(context_id)).as_posix()
        )

    def roots(self, context_id: ContextId) -> ContextFilesystemRoots:
        """Project one owner scope without exposing the domain store or ancestor roots."""
        owned = context_filesystem_roots(self._instance_root, context_id)
        folder = self.workspace_folder(context_id)
        if folder is None:
            return owned
        return ContextFilesystemRoots(
            workspace=folder,
            shared=owned.shared,
            workspace_namespace=FilesystemNamespace.HOST,
            workspace_owner_context_id=None,
        )


def folded_stdout_relative(step_seq: int) -> PurePosixPath:
    """The path beneath `me.agentdir` holding one Step's folded stdout."""
    return PurePosixPath("stdout") / f"{int(step_seq)}.txt"


def folded_stdout_path(agentdir: Path, step_seq: int) -> Path:
    return agentdir / folded_stdout_relative(step_seq)


def step_output_root(runtime_artifacts_root: Path) -> Path:
    """Private transport spool under the Context's runtime artifacts root."""
    return runtime_artifacts_root / "step-output"


def writable_artifact_roots(
    runtime_artifacts_root: Path,
    media_inputs_root: Path,
    *,
    is_symlink: Callable[[Path], bool],
) -> tuple[Path, ...]:
    """Runtime output staging and media inputs that the sandbox itself produces."""
    roots = (
        step_output_root(runtime_artifacts_root),
        media_inputs_root,
    )
    for root in roots:
        if is_symlink(root):
            raise ValueError(
                "Sandbox writable artifact root cannot be a symbolic link; "
                f"path={str(root)!r}"
            )
    return roots


def core_dump_root(runtime_artifacts_root: Path, runtime_identity: str) -> Path:
    """The current residency's trusted diagnostic writer directory."""
    root = core_dump_path(runtime_artifacts_root, runtime_identity).parent
    for directory in (runtime_artifacts_root, root.parent, root):
        if directory.is_symlink():
            raise ValueError(
                "Core dump artifact root cannot be a symbolic link; "
                f"path={str(directory)!r}"
            )
    return root


def context_runtime_cache_entries(instance_root: Path) -> tuple[Path, ...]:
    """Every Context's cache entry, protected like the runtime root it is."""
    area = instance_cache_root(instance_root.resolve()) / CONTEXT_RUNTIME_CACHE_AREA
    if area.is_symlink() or not area.is_dir():
        return ()
    return tuple(
        entry
        for entry in sorted(area.iterdir())
        if entry.is_dir() and not entry.is_symlink()
    )


def _context_protected_storage_paths(
    instance_root: Path,
) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """Locate retained stores and volatile execution roots without decoding identities."""
    directory = instance_contexts_root(instance_root.resolve())
    if directory.is_symlink() or not directory.is_dir():
        return (), ()
    directories: list[Path] = []
    files: list[Path] = []
    for owner in sorted(directory.iterdir()):
        if owner.is_symlink() or not owner.is_dir():
            continue
        database = owner / "domain.db"
        files.extend(
            (
                database,
                *(
                    Path(str(database) + suffix)
                    for suffix in SQLITE_JOURNAL_SIDECAR_SUFFIXES
                ),
            )
        )
        directories.extend(
            (
                owner / "resources",
                owner / RUNTIME_MEDIA_INPUTS_DIRECTORY,
                owner / "namespace",
                owner / "environment",
            )
        )
    return tuple(directories), tuple(files)


def context_protected_storage_directories(instance_root: Path) -> tuple[Path, ...]:
    directories, _files = _context_protected_storage_paths(instance_root)
    return directories


def context_protected_storage_files(instance_root: Path) -> tuple[Path, ...]:
    _directories, files = _context_protected_storage_paths(instance_root)
    return files


BOOT_STATE_FILENAME = "sandbox-boot.json"
BOOT_PROFILE_FILENAME = "sandbox-profile.txt"
BOOT_PATCH_CONFIG_FILENAME = "patch-config.json"


def runtime_environment_root(runtime_root: Path) -> Path:
    return runtime_root / ".venv"


def runtime_environment_uv_cache(runtime_root: Path) -> Path:
    """The uv cache an Agent install uses, inside the venv it installs into.

    Linux refuses a hard link between two bind mounts, even of one
    filesystem, and the sandbox binds the venv as a mount of its own. Inside
    the venv the cache shares that mount, so an install links from it.
    """
    return runtime_environment_root(runtime_root) / ".uv-cache"


def runtime_boot_root(runtime_artifacts_root: Path) -> Path:
    return runtime_artifacts_root / "boot"


def sandbox_boot_root(runtime_artifacts_root: Path, runtime_identity: str) -> Path:
    if (
        not runtime_identity
        or runtime_identity in {".", ".."}
        or any(character in runtime_identity for character in ("/", "\\", "\x00"))
    ):
        raise ValueError("Sandbox runtime identity must be one path segment")
    return runtime_boot_root(runtime_artifacts_root) / runtime_identity


def sandbox_boot_path(runtime_artifacts_root: Path, runtime_identity: str) -> Path:
    return (
        sandbox_boot_root(runtime_artifacts_root, runtime_identity)
        / BOOT_STATE_FILENAME
    )


def sandbox_profile_path(runtime_artifacts_root: Path, runtime_identity: str) -> Path:
    return (
        sandbox_boot_root(runtime_artifacts_root, runtime_identity)
        / BOOT_PROFILE_FILENAME
    )


def sandbox_patch_config_path(
    runtime_artifacts_root: Path, runtime_identity: str
) -> Path:
    return (
        sandbox_boot_root(runtime_artifacts_root, runtime_identity)
        / BOOT_PATCH_CONFIG_FILENAME
    )


def is_context_store_directory(instance_root: Path, directory: Path) -> bool:
    """Recognize the physical digest segment without recovering a Context identity."""
    return (
        directory.parent == instance_contexts_root(instance_root)
        and len(directory.name) == 64
        and all(character in "0123456789abcdef" for character in directory.name)
    )


def context_runtime_content_roots(store_root: Path) -> tuple[Path, ...]:
    return tuple(
        store_root / name
        for name in (
            "workspace",
            "shared",
            "resources",
            RUNTIME_MEDIA_INPUTS_DIRECTORY,
            "plugin-data",
            "runtime-state",
            "namespace",
            "environment",
        )
    )
