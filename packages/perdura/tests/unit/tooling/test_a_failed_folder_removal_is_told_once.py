"""One folder that cannot be removed does not hide what later tests found."""

from __future__ import annotations

from pathlib import Path

import pytest
from scratch_tree_deletion import BackgroundTreeDeleter, remove_tree_in_child_process


def test_a_failed_removal_is_told_once_at_the_end(tmp_path: Path) -> None:
    def remove(tree: Path) -> None:
        if tree.name.endswith("stuck") and tree.parent.name == "pending":
            raise PermissionError("no interpreter")
        remove_tree_in_child_process(tree)

    deleter = BackgroundTreeDeleter(
        tmp_path / "pending", max_pending_trees=1, remove_tree=remove
    )
    for name in ("stuck", "second", "third"):
        tree = tmp_path / name
        tree.mkdir()
        assert deleter.discard(tree)
        assert not tree.exists()

    with pytest.raises(ExceptionGroup) as told:
        deleter.drain()

    (failure,) = told.value.exceptions
    assert isinstance(failure, PermissionError)
    assert "stuck" in failure.__notes__[0]
    assert not (tmp_path / "pending").exists()
