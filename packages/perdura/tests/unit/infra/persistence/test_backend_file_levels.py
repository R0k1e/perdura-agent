from __future__ import annotations

import os
from pathlib import Path

import pytest
from perdura.app.file_use_cases import BackendFileReadFailureKind
from perdura.infra.persistence.fs.backend_files import LocalBackendFileAccess
from returns.result import Failure


def test_each_filesystem_root_is_listed_without_overlaying_another_root(
    tmp_path: Path,
) -> None:
    access = LocalBackendFileAccess(instance_dir=tmp_path / "instance")
    workspace = tmp_path / "workspace"
    private = tmp_path / "private"
    shared = tmp_path / "shared"
    mount = tmp_path / "mount"
    for root in (workspace, private, shared, mount):
        root.mkdir()
    (workspace / ".perdura").mkdir()
    (private / "attachments").mkdir()
    (shared / "brief.md").write_text("job", encoding="utf-8")
    (mount / "input.csv").write_text("1", encoding="utf-8")

    workspace_nodes = access.list_files(workspace, "").unwrap()
    private_nodes = access.list_files(private, "").unwrap()
    shared_nodes = access.list_files(shared, "").unwrap()
    mount_nodes = access.list_files(mount, "").unwrap()

    assert [node.path for node in workspace_nodes] == [".perdura"]
    assert [node.path for node in private_nodes] == ["attachments"]
    assert [node.path for node in shared_nodes] == ["brief.md"]
    assert [node.path for node in mount_nodes] == ["input.csv"]


def test_root_relative_file_reads_are_confined_to_the_selected_root(
    tmp_path: Path,
) -> None:
    access = LocalBackendFileAccess(instance_dir=tmp_path / "instance")
    root = tmp_path / "shared"
    root.mkdir()
    (root / "brief.md").write_text("shared", encoding="utf-8")
    (tmp_path / "outside.md").write_text("outside", encoding="utf-8")

    assert access.read_file(root, "brief.md", max_bytes=100).unwrap() == b"shared"
    escaped = access.read_file(root, "../outside.md", max_bytes=100)

    assert isinstance(escaped, Failure)
    assert escaped.failure().kind is BackendFileReadFailureKind.NOT_FOUND


def test_missing_root_and_missing_file_are_not_found(tmp_path: Path) -> None:
    access = LocalBackendFileAccess(instance_dir=tmp_path / "instance")
    missing_root = tmp_path / "absent"

    listed = access.list_files(missing_root, "")
    read = access.read_file(missing_root, "missing.txt", max_bytes=100)

    assert isinstance(listed, Failure)
    assert listed.failure().kind is BackendFileReadFailureKind.NOT_FOUND
    assert isinstance(read, Failure)
    assert read.failure().kind is BackendFileReadFailureKind.NOT_FOUND


def test_directory_level_order_is_type_then_casefolded_name(tmp_path: Path) -> None:
    access = LocalBackendFileAccess(instance_dir=tmp_path / "instance")
    root = tmp_path / "shared"
    (root / "zebra").mkdir(parents=True)
    (root / "Alpha").mkdir()
    (root / "Zoo.md").write_text("zoo", encoding="utf-8")
    (root / "apple.md").write_text("apple", encoding="utf-8")

    nodes = access.list_files(root, "").unwrap()

    assert [node.name for node in nodes] == ["Alpha", "zebra", "apple.md", "Zoo.md"]


def test_file_growth_is_bounded_on_the_opened_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "growing.txt"
    target.write_bytes(b"short")
    original_read = os.read
    grown = False

    def grow_before_read(descriptor: int, size: int) -> bytes:
        nonlocal grown
        if not grown:
            with target.open("ab") as stream:
                stream.write(b"extra-bytes")
            grown = True
        return original_read(descriptor, size)

    monkeypatch.setattr(os, "read", grow_before_read)
    result = LocalBackendFileAccess(instance_dir=tmp_path / "instance").read_file(
        tmp_path, target.name, max_bytes=8
    )
    assert isinstance(result, Failure)
    assert result.failure().kind is BackendFileReadFailureKind.TOO_LARGE


def test_nonregular_files_and_symlink_ancestors_are_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "file.txt").write_bytes(b"private")
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    access = LocalBackendFileAccess(instance_dir=tmp_path / "instance")
    aliased = access.read_file(alias, "file.txt", max_bytes=100)
    assert isinstance(aliased, Failure)
    assert aliased.failure().kind is BackendFileReadFailureKind.NOT_FOUND
    fifo = real / "pipe"
    os.mkfifo(fifo)
    nonregular = access.read_file(real, fifo.name, max_bytes=100)
    assert isinstance(nonregular, Failure)
    assert nonregular.failure().kind is BackendFileReadFailureKind.NOT_FOUND
