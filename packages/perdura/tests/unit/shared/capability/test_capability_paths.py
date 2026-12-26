"""Prepared file sources replace free-standing path constraint dictionaries."""

from pathlib import Path

import pytest
from helpers.plugin_acquisition_context import context
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.access_level import FilesystemObjectExtent


async def test_a_prepared_workspace_file_reads_its_held_source(tmp_path: Path):
    async with context(tmp_path / "workspace") as (ctx, _):
        path = ctx.workdir / "question_image.jpg"
        path.write_bytes(b"selected-image")
        target = await ctx.prepare_file_service_target(
            str(path), required_access=FileAccess.READ_ONLY
        )
        try:
            async with ctx.admit_filesystem_route(
                target, required_access=FileAccess.READ_ONLY
            ) as route:
                assert target.read_bytes(route, limit=64) == b"selected-image"
        finally:
            target.close()


async def test_a_host_file_outside_the_workspace_does_not_inherit_its_authority(
    tmp_path: Path,
):
    external = tmp_path / "external.txt"
    external.write_bytes(b"unowned")
    async with context(tmp_path / "workspace") as (ctx, _):
        target = await ctx.prepare_file_service_target(
            str(external), required_access=FileAccess.READ_ONLY
        )
        try:
            async with ctx.admit_filesystem_route(
                target, required_access=FileAccess.READ_ONLY
            ) as route:
                assert target.read_bytes(route, limit=64) == b"unowned"
        finally:
            target.close()


async def test_a_prepared_file_does_not_follow_a_replaced_entry(tmp_path: Path):
    async with context(tmp_path / "workspace") as (ctx, _):
        path = ctx.workdir / "question_image.jpg"
        path.write_bytes(b"selected-image")
        target = await ctx.prepare_file_service_target(
            str(path),
            required_access=FileAccess.READ_ONLY,
            extent=FilesystemObjectExtent.EXACT,
        )
        try:
            path.unlink()
            path.write_bytes(b"replacement-image")
            with pytest.raises(PermissionError):
                async with ctx.admit_filesystem_route(
                    target, required_access=FileAccess.READ_ONLY
                ):
                    pass
        finally:
            target.close()
