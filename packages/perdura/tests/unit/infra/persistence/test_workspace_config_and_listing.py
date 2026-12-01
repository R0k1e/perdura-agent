"""Recovered behavior for the Agent-visible workspace listing."""

from __future__ import annotations

from pathlib import Path

from perdura.app.file_use_cases import BackendFileReadFailureKind
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.persistence.fs.backend_files import LocalBackendFileAccess
from perdura.primitive.identities import ContextId
from returns.result import Failure


def durable_tree(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(root.iterdir())
        if path.is_file()
    }


def test_agent_visible_listing_is_a_read_projection_that_retains_no_snapshot(
    tmp_path: Path,
) -> None:
    storage_root = context_workspace_root(tmp_path, ContextId("context"))
    workdir = storage_root
    (workdir / "docs").mkdir(parents=True)
    (workdir / "docs" / "plan.md").write_text("plan\n", encoding="utf-8")
    (storage_root / ".git").mkdir()
    before_tree = durable_tree(workdir)
    before_names = sorted(entry.name for entry in workdir.iterdir())
    files = LocalBackendFileAccess(instance_dir=tmp_path / "instance")

    first = files.list_files(workdir, "")
    second = files.list_files(workdir, "")
    absent = files.list_files(
        context_workspace_root(tmp_path, ContextId("absent-context")),
        "",
    )

    assert {node.path for node in first.unwrap()} == {
        node.path for node in second.unwrap()
    }
    assert durable_tree(workdir) == before_tree
    assert sorted(entry.name for entry in workdir.iterdir()) == before_names
    assert not (workdir / ".snap").exists()
    assert not (workdir / ".perdura").exists()
    assert isinstance(absent, Failure)
    assert absent.failure().kind is BackendFileReadFailureKind.NOT_FOUND
