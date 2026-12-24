"""A cheap memory read still decides and observes every document it returns."""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.memory_provider import MemoryFilesystemPort
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionRequirement,
)


class _Decisions:
    """Records what is asked and refuses the files the test names."""

    def __init__(self, refused: Path | None = None) -> None:
        self.asked: list[Path] = []
        self.refused = refused

    def authorize(
        self,
        requirement: PermissionRequirement,
        aliases: tuple[FilesystemPermissionObject, ...],
    ) -> None:
        assert isinstance(requirement.object, FilesystemPermissionObject)
        path = Path(requirement.object.path)
        self.asked.append(path)
        if self.refused in {path, *(Path(alias.path) for alias in aliases)}:
            raise PermissionError(f"refused {path}")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path.resolve() / "memory"
    for name in ("top.md", "area/one.md", "area/two.md", "area/deep/three.md"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
    return root


@contextmanager
def _operation(root: Path, decisions: _Decisions) -> Iterator[MemoryFilesystemPort]:
    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )
    with store._resource(FileAccess.READ_ONLY) as (resource, _authority):
        filesystem = resource.filesystem(decisions)
        try:
            yield filesystem
        finally:
            filesystem.close()


def test_every_entry_is_decided_once(root: Path) -> None:
    decisions = _Decisions()

    with _operation(root, decisions) as filesystem:
        assert filesystem.read_text(root / "area/deep/three.md") == "area/deep/three.md"

    assert Counter(decisions.asked) == Counter((root, *root.rglob("*")))


@pytest.mark.parametrize("name", ("area/one.md", "area/deep"))
def test_one_refused_entry_is_not_read(root: Path, name: str) -> None:
    with (
        pytest.raises(PermissionError, match="refused"),
        _operation(root, _Decisions(root / name)),
    ):
        pass


@pytest.mark.parametrize("refuses_the_target", (True, False))
def test_a_linked_document_is_decided_by_its_target_and_its_spelling(
    root: Path, refuses_the_target: bool
) -> None:
    secret = root.parent / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    link = root / "area/linked.md"
    link.symlink_to(secret)

    with (
        pytest.raises(PermissionError, match="refused"),
        _operation(root, _Decisions(secret if refuses_the_target else link)),
    ):
        pass
    with _operation(root, _Decisions()) as filesystem:
        assert filesystem.read_text(link) == "secret"


def _replace_document(root: Path) -> None:
    other = root.parent / "other.md"
    other.write_text("other", encoding="utf-8")
    os.replace(other, root / "area/one.md")


def _replace_document_by_a_link(root: Path) -> None:
    (root / "area/one.md").unlink()
    (root / "area/one.md").symlink_to(root / "top.md")


def _replace_directory(root: Path) -> None:
    (root / "area").rename(root.parent / "moved")
    (root / "area").mkdir()
    (root / "area/one.md").write_text("other", encoding="utf-8")


def _replace_store(root: Path) -> None:
    root.rename(root.parent / "moved")
    (root / "area").mkdir(parents=True)
    (root / "area/one.md").write_text("other", encoding="utf-8")


@pytest.mark.parametrize(
    "replace",
    (
        _replace_document,
        _replace_document_by_a_link,
        _replace_directory,
        _replace_store,
    ),
)
def test_what_is_replaced_during_an_operation_is_refused(
    root: Path, replace: Callable[[Path], None]
) -> None:
    with _operation(root, _Decisions()) as filesystem:
        replace(root)
        with pytest.raises(PermissionError):
            filesystem.read_text(root / "area/one.md")
