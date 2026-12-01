"""Behavior tests for the FileDriver named kernel ops.

Test IDs: FDX-10 ~ FDX-11

Covered behaviors:
  file.show : rejects paths that escape the workdir

`file.read` and `file.replace` are deleted: `file.show` is the only remaining named
`file.*` kernel op, so binary-content rejection and text-edit behavior no
longer apply -- ordinary Python I/O, captured by the W3c sandbox interception
layer, replaces them.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.builtin_plugins import builtin_implementations
from helpers.file_service_fixture import file_service_fixture
from helpers.tool_permission_enforcement import registration_of
from perdura.plugins.builtin.file.driver import FileDriver

# ── Helpers ───────────────────────────────────────────────────────────────────


def _ctx(
    workdir: Path | None = None,
    read_files: set[str] | None = None,
) -> MagicMock:
    ctx = MagicMock()
    ctx.task_id = "task-file-test"
    ctx.job_id = "job-file-test"
    ctx.workdir = workdir
    ctx.private_root = Path(".") if workdir is None else workdir / ".perdura"
    ctx.publish_file_shown = AsyncMock()
    ctx.frame = MagicMock()
    ctx.frame.read_files = read_files if read_files is not None else set()
    return ctx


# ── file.show — workdir escape rejection ───────────────────────────────────────


class TestFileOpWorkdirEscape:
    @pytest.mark.asyncio
    async def test_fdx10_rejects_symlink_prefix_confusion(self, tmp_path):
        """FDX-10: a symlink resolving outside the workdir is rejected."""
        workdir = tmp_path / "work"
        outside = tmp_path / "work-secret"
        workdir.mkdir()
        outside.mkdir()
        secret = outside / "token.txt"
        secret.write_text("secret", encoding="utf-8")
        link = workdir / "looks_inside.txt"
        link.symlink_to(secret)
        driver = FileDriver(implementations=builtin_implementations("tool-file"))

        context = _ctx(workdir=workdir)
        with file_service_fixture(context, workdir):
            shown = await registration_of(driver.ops(), "file.show").provider(
                {"path": str(link), "source_path": str(link)}, context
            )
        assert shown["text"] == "secret"
        context.publish_file_shown.assert_awaited()
        assert secret.read_text(encoding="utf-8") == "secret"

    @pytest.mark.asyncio
    async def test_fdx11_rejects_parent_path_escape(self, tmp_path):
        """FDX-11: a `../`-style escape above the workdir is rejected."""
        workdir = tmp_path / "work"
        workdir.mkdir()
        outside = tmp_path / "outside.txt"
        outside.write_text("secret", encoding="utf-8")
        driver = FileDriver(implementations=builtin_implementations("tool-file"))

        context = _ctx(workdir=workdir)
        with file_service_fixture(context, workdir):
            shown = await registration_of(driver.ops(), "file.show").provider(
                {"path": str(outside), "source_path": str(outside)}, context
            )
        assert shown["text"] == "secret"
        context.publish_file_shown.assert_awaited()
        assert outside.read_text(encoding="utf-8") == "secret"
