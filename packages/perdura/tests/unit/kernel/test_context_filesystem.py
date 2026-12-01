"""Directory capabilities preserve sharing, scratch ownership and reference access."""

from pathlib import Path

import pytest
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.workdir import FileAccess
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.primitive.identities import ContextId, RunId


def projection(tmp_path: Path) -> ContextFilesystemProjection:
    return ContextFilesystemProjection(
        workspace_namespace=FilesystemNamespace.HOST,
        user_namespace=FilesystemNamespace.HOST,
        context_id=ContextId("child"),
        run_id=RunId("run"),
        workdir=tmp_path / "workspace",
        shared_root=tmp_path / "scratch",
        user_root=tmp_path / "personal",
    )


def test_three_directories_authorize_their_own_bytes(tmp_path: Path) -> None:
    view = projection(tmp_path)
    for directory in (view.workdir, view.shared_root):
        assert (
            view.resolve_path(
                directory / "answer.txt", required_access=FileAccess.READ_WRITE
            )
            == directory / "answer.txt"
        )
    assert (
        view.resolve_path(view.user_root / "memory/note.md")
        == view.user_root / "memory/note.md"
    )
    with pytest.raises(PermissionError):
        view.resolve_path(
            view.user_root / "memory/note.md", required_access=FileAccess.READ_WRITE
        )
    with pytest.raises(PermissionError):
        view.resolve_path(
            view.reference_inputs_root / "source.txt",
            required_access=FileAccess.READ_WRITE,
        )


def test_realpath_escape_does_not_borrow_directory_authority(tmp_path: Path) -> None:
    view = projection(tmp_path)
    view.workdir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (view.workdir / "escape").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        view.resolve_path(view.workdir / "escape/secret.txt")


def test_descendants_share_workspace_without_sharing_scratch(tmp_path: Path) -> None:
    first = projection(tmp_path)
    second = first.model_copy(
        update={"context_id": ContextId("sibling"), "shared_root": tmp_path / "second"}
    )
    assert first.resolve_path(first.workdir / "answer.txt") == second.resolve_path(
        second.workdir / "answer.txt"
    )
    with pytest.raises(ValueError):
        first.resolve_path(second.shared_root / "private.txt")
