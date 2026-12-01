"""Property tests for the attachment path composing/decomposing authority."""

from __future__ import annotations

from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.workdir import (
    PRIVATE_ATTACHMENTS_ROOT_RELATIVE,
    attachment_absolute_path,
    attachment_basename,
    attachment_relative_path,
)

_RESOURCE_ID = st.text(
    alphabet=st.characters(
        min_codepoint=33,
        max_codepoint=126,
        blacklist_characters=("/", "\\"),
    ),
    min_size=1,
    max_size=20,
).filter(lambda value: value not in (".", ".."))
_NAME = st.text(min_size=1, max_size=40)


@given(resource_id=_RESOURCE_ID, name=_NAME)
def test_the_absolute_path_is_the_relative_path_below_the_private_root(
    resource_id: str,
    name: str,
) -> None:
    """The stored suffix names the attachment wherever its root is."""

    relative = attachment_relative_path(resource_id, name)

    assert relative == (
        f"{PRIVATE_ATTACHMENTS_ROOT_RELATIVE}/{resource_id}/{attachment_basename(name)}"
    )
    for root in (Path("/task-private-a"), Path("/elsewhere/task-private-b")):
        assert attachment_absolute_path(root, resource_id, name) == root / relative


@pytest.mark.parametrize("resource_id", ["", "/", "\\", "a/b", "a\\b", ".", ".."])
def test_attachment_paths_reject_every_non_opaque_resource_id(
    resource_id: str,
) -> None:
    """`.` and `..` are path components, not opaque ids, same as `/` and `\\`.

    `.` silently disappears when pathlib joins it onto the attachments root;
    `..` would escape the attachments root entirely.
    """

    with pytest.raises(ValueError, match="not a path component"):
        attachment_relative_path(resource_id, "name")
    with pytest.raises(ValueError, match="not a path component"):
        attachment_absolute_path(Path("/task-private"), resource_id, "name")
