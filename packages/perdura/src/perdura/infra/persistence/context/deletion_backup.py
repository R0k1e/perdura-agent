"""Private, inert byte evidence for explicit damaged-workspace deletion."""

from __future__ import annotations

import hashlib
import os
import stat
import tarfile
import tempfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import IO

from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.persistence.instance.store_layout import instance_private_root
from perdura.primitive.durable_io import (
    PublicationMode,
    ensure_directory,
    publish_staged,
    staged_file,
    sync_directory,
    write_bytes,
)
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, Field, model_validator

DAMAGED_WORKSPACE_BACKUP_FORMAT_ID = "perdura.damaged-workspace-backup"
DAMAGED_WORKSPACE_BACKUP_FORMAT_REVISION = 1
DAMAGED_WORKSPACE_BACKUP_SELECTION_FORMAT_ID = (
    "perdura.damaged-workspace-backup-selection"
)
DAMAGED_WORKSPACE_BACKUP_SELECTION_FORMAT_REVISION = 1


class _Entry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    mode: int = Field(strict=True)
    digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    link_target: str | None = None

    @model_validator(mode="after")
    def _require_inert_entry(self) -> _Entry:
        path = PurePosixPath(self.path)
        if not self.path or path.is_absolute() or ".." in path.parts:
            raise ValueError("A backup entry requires a confined relative path")
        if stat.S_ISREG(self.mode):
            if self.digest is None or self.link_target is not None:
                raise ValueError("A regular backup entry requires only its digest")
        elif stat.S_ISLNK(self.mode):
            if self.link_target is None or self.digest is not None:
                raise ValueError("A backup link requires only its inert target")
        elif stat.S_ISDIR(self.mode):
            if self.digest is not None or self.link_target is not None:
                raise ValueError("A backup directory carries no file or link content")
        else:
            raise ValueError("A backup entry has an unsupported file type")
        return self


class DamagedWorkspaceBackupManifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    format_id: str = Field(strict=True)
    format_revision: int = Field(strict=True)
    members: dict[str, tuple[_Entry, ...]]

    @model_validator(mode="after")
    def _require_current_format(self) -> DamagedWorkspaceBackupManifest:
        if (
            self.format_id != DAMAGED_WORKSPACE_BACKUP_FORMAT_ID
            or self.format_revision != DAMAGED_WORKSPACE_BACKUP_FORMAT_REVISION
        ):
            raise ValueError("The retained workspace backup format is unsupported")
        if not self.members or any(not identity for identity in self.members):
            raise ValueError("A retained workspace backup requires member identities")
        for entries in self.members.values():
            paths = tuple(entry.path for entry in entries)
            if not entries or len(paths) != len(frozenset(paths)):
                raise ValueError("Backup member entries must be nonempty and unique")
            if entries[0].path != "." or not stat.S_ISDIR(entries[0].mode):
                raise ValueError("A backup member must retain its source root")
        return self


def decode_damaged_workspace_backup_manifest(
    source: bytes,
) -> DamagedWorkspaceBackupManifest:
    return DamagedWorkspaceBackupManifest.model_validate_json(source)


class DamagedWorkspaceBackupSelection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    format_id: str = Field(strict=True)
    format_revision: int = Field(strict=True)
    attempt_name: str = Field(pattern=r"^complete-[A-Za-z0-9_-]+$")
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _require_current_format(self) -> DamagedWorkspaceBackupSelection:
        if (
            self.format_id != DAMAGED_WORKSPACE_BACKUP_SELECTION_FORMAT_ID
            or self.format_revision
            != DAMAGED_WORKSPACE_BACKUP_SELECTION_FORMAT_REVISION
        ):
            raise ValueError(
                "The retained workspace backup selection format is unsupported"
            )
        return self


def decode_damaged_workspace_backup_selection(
    source: bytes,
) -> DamagedWorkspaceBackupSelection:
    return DamagedWorkspaceBackupSelection.model_validate_json(source)


def validate_damaged_workspace_backup(
    instance_root: Path,
    attempt: Path,
    members: tuple[ContextId, ...],
    require_storage: Callable[[], None],
) -> str:
    """Read retained evidence without extracting or admitting any stored object."""
    require_storage()
    manifest_path = attempt / "manifest.json"
    archive_path = attempt / "contents.tar.gz"
    if manifest_path.is_symlink() or archive_path.is_symlink():
        raise ValueError("Retained backup artifacts cannot be symbolic links")
    source = manifest_path.read_bytes()
    document = decode_damaged_workspace_backup_manifest(source)
    if frozenset(document.members) != frozenset(str(member) for member in members):
        raise ValueError("The retained backup does not cover the complete subtree")
    expected = {
        f"{context_store_root(instance_root, member).name}/{entry.path}": entry
        for member in members
        for entry in document.members[str(member)]
        if entry.digest is not None
    }
    require_storage()
    try:
        with tarfile.open(archive_path, mode="r:gz") as archive:
            archived = archive.getmembers()
            names = tuple(entry.name for entry in archived)
            if len(names) != len(frozenset(names)) or frozenset(names) != frozenset(
                expected
            ):
                raise ValueError("The retained archive and manifest disagree")
            for entry in archived:
                require_storage()
                described = expected[entry.name]
                if not entry.isfile() or entry.mode != stat.S_IMODE(described.mode):
                    raise ValueError(
                        "A retained archive entry has an invalid type or mode"
                    )
                content = archive.extractfile(entry)
                if content is None:
                    raise ValueError("A retained archive omitted file content")
                with content:
                    if _stream_digest(content) != described.digest:
                        raise ValueError("A retained archive failed byte verification")
    except (tarfile.TarError, EOFError) as error:
        raise ValueError("The retained workspace archive is unreadable") from error
    require_storage()
    if manifest_path.read_bytes() != source:
        raise ValueError(
            "The retained workspace backup manifest changed during verification"
        )
    return hashlib.sha256(source).hexdigest()


def selected_damaged_workspace_backup(
    instance_root: Path,
    members: tuple[ContextId, ...],
    require_storage: Callable[[], None],
) -> Path:
    require_storage()
    parent = damaged_workspace_backup_root(instance_root, members[0])
    selection_path = parent / "selection.json"
    if parent.is_symlink() or selection_path.is_symlink():
        raise ValueError("A selected retained backup cannot follow symbolic links")
    source = selection_path.read_bytes()
    selection = decode_damaged_workspace_backup_selection(source)
    attempt = parent / selection.attempt_name
    if attempt.is_symlink():
        raise ValueError("A selected retained backup cannot be a symbolic link")
    digest = validate_damaged_workspace_backup(
        instance_root, attempt, members, require_storage
    )
    if digest != selection.manifest_sha256:
        raise ValueError(
            "The selected backup manifest does not match its recorded digest"
        )
    require_storage()
    if selection_path.read_bytes() != source:
        raise ValueError("The retained backup selection changed during verification")
    return attempt


def damaged_workspace_backup_root(instance_root: Path, root: ContextId) -> Path:
    identity = hashlib.sha256(str(root).encode()).hexdigest()
    return (
        instance_private_root(instance_root) / "retained-workspace-backups" / identity
    )


def _private_directory(path: Path, require_storage: Callable[[], None]) -> None:
    require_storage()
    if path.is_symlink():
        raise ValueError("A retained backup directory cannot be a symbolic link")
    require_storage()
    ensure_directory(path)
    if not path.is_dir():
        raise ValueError("A retained backup location must be a directory")
    require_storage()
    path.chmod(0o700)


def _digest(path: Path) -> str:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
        before = os.fstat(source.fileno())
        digest = _stream_digest(source)
        after = os.fstat(source.fileno())
    if (before.st_ino, before.st_size, before.st_mtime_ns, before.st_mode) != (
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
        after.st_mode,
    ):
        raise ValueError("A damaged workspace changed during backup")
    return digest


def _stream_digest(source: IO[bytes]) -> str:
    digest = hashlib.sha256()
    while chunk := source.read(1024 * 1024):
        digest.update(chunk)
    return digest.hexdigest()


def _inventory(root: Path) -> tuple[_Entry, ...]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError(
            "Every damaged workspace member requires its complete source root"
        )
    entries: list[_Entry] = []

    def visit(path: Path) -> None:
        metadata = path.lstat()
        relative = path.relative_to(root).as_posix()
        if stat.S_ISLNK(metadata.st_mode):
            entries.append(
                _Entry(
                    path=relative, mode=metadata.st_mode, link_target=os.readlink(path)
                )
            )
        elif stat.S_ISREG(metadata.st_mode):
            entries.append(
                _Entry(path=relative, mode=metadata.st_mode, digest=_digest(path))
            )
        elif stat.S_ISDIR(metadata.st_mode):
            entries.append(_Entry(path=relative, mode=metadata.st_mode))
            for child in sorted(path.iterdir()):
                visit(child)
        else:
            raise ValueError(
                "A damaged workspace contains unsupported special-file evidence"
            )

    visit(root)
    return tuple(entries)


def backup_damaged_workspace(
    instance_root: Path,
    members: tuple[ContextId, ...],
    require_storage: Callable[[], None],
) -> None:
    """Publish a verified retained attempt; interruption never replaces an attempt."""

    require_storage()
    parent = damaged_workspace_backup_root(instance_root, members[0])
    selection_path = parent / "selection.json"
    if selection_path.is_symlink():
        raise ValueError("A retained backup selection cannot be a symbolic link")
    if selection_path.exists():
        require_storage()
        decode_damaged_workspace_backup_selection(selection_path.read_bytes())
    _private_directory(parent.parent, require_storage)
    _private_directory(parent, require_storage)
    require_storage()
    attempt = Path(tempfile.mkdtemp(prefix="attempt-", dir=parent))
    manifest: dict[str, tuple[_Entry, ...]] = {}
    archive_path = attempt / "contents.tar.gz"
    require_storage()
    with staged_file(
        archive_path,
        permissions=0o600,
        mode=PublicationMode.EXCLUSIVE,
        before_mutation=require_storage,
    ) as outgoing:
        with tarfile.open(fileobj=outgoing, mode="w:gz") as archive:
            for member in members:
                require_storage()
                source = context_store_root(instance_root, member)
                entries = _inventory(source)
                for entry in entries:
                    if entry.digest is None:
                        continue
                    require_storage()
                    with os.fdopen(
                        os.open(source / entry.path, os.O_RDONLY | os.O_NOFOLLOW), "rb"
                    ) as incoming:
                        info = tarfile.TarInfo(f"{source.name}/{entry.path}")
                        info.size = os.fstat(incoming.fileno()).st_size
                        info.mode = stat.S_IMODE(entry.mode)
                        archive.addfile(info, incoming)
                manifest[str(member)] = entries
        require_storage()
    require_storage()
    with tarfile.open(archive_path, mode="r:gz") as verification:
        for member in members:
            require_storage()
            source = context_store_root(instance_root, member)
            entries = manifest[str(member)]
            for entry in entries:
                if entry.digest is None:
                    continue
                content = verification.extractfile(f"{source.name}/{entry.path}")
                if content is None:
                    raise ValueError("A damaged workspace backup omitted file bytes")
                with content:
                    if _stream_digest(content) != entry.digest:
                        raise ValueError(
                            "A damaged workspace backup failed byte verification"
                        )
            if _inventory(source) != entries:
                raise ValueError("A damaged workspace changed before backup completion")
    manifest_path = attempt / "manifest.json"
    require_storage()
    write_bytes(
        manifest_path,
        DamagedWorkspaceBackupManifest(
            format_id=DAMAGED_WORKSPACE_BACKUP_FORMAT_ID,
            format_revision=DAMAGED_WORKSPACE_BACKUP_FORMAT_REVISION,
            members=manifest,
        )
        .model_dump_json()
        .encode(),
        permissions=0o600,
        mode=PublicationMode.EXCLUSIVE,
        before_mutation=require_storage,
    )
    # Publish completion only after both content and directory entries are durable.
    require_storage()
    sync_directory(attempt)
    completed = attempt.with_name(attempt.name.replace("attempt-", "complete-", 1))
    require_storage()
    publish_staged(attempt, completed, mode=PublicationMode.REPLACE)
    manifest_digest = validate_damaged_workspace_backup(
        instance_root, completed, members, require_storage
    )
    require_storage()
    write_bytes(
        parent / "selection.json",
        DamagedWorkspaceBackupSelection(
            format_id=DAMAGED_WORKSPACE_BACKUP_SELECTION_FORMAT_ID,
            format_revision=DAMAGED_WORKSPACE_BACKUP_SELECTION_FORMAT_REVISION,
            attempt_name=completed.name,
            manifest_sha256=manifest_digest,
        )
        .model_dump_json()
        .encode(),
        permissions=0o600,
        mode=PublicationMode.REPLACE,
        before_mutation=require_storage,
    )
