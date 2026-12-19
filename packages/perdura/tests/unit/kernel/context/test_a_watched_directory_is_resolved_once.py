"""Prepared file watches retain actual sources rather than a path-resolution oracle."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.native_creation_scenario import native_creation_scenario
from helpers.watch_storage_profile import watch_storage_profile
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.syscall import StepOperationOrigin
from perdura.abi.plugin.data_plane import DataPlaneContentRoot
from perdura.abi.plugin.events import FileWatchDirectoryMissing
from perdura.abi.plugin.permission import FilesystemPermissionObject
from perdura.infra.runtime.file_watch_authority import FileWatchAuthority
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.plugins.builtin.events.events import FileWatchSourceTool


@asynccontextmanager
async def _watch_context(
    tmp_path: Path,
) -> AsyncIterator[tuple[StepKernelCtx, FileWatchAuthority]]:
    async with native_creation_scenario(tmp_path / "instance") as scenario:
        caller = await scenario.record("events.subscribe", {})
        builder = scenario.views.lookup_execution(
            LOCAL_INSTANCE_ID, scenario.context_id, scenario.run_id
        )
        ctx = await builder.build_context(
            operation_id=caller.operation_id,
            origin=StepOperationOrigin(step_id=scenario.step_id),
            step_id=scenario.step_id,
            deadline=actor_test_deadline(),
        )
        authority = FileWatchAuthority(
            contexts=scenario.opened.contexts,
            configurations=scenario.opened.configurations,
            coordinator=scenario.coordinator,
            filesystems=scenario.filesystems,
            directories=scenario.opened.contexts.directories,
            instance=lambda: scenario.opened.instance.state,
            views=scenario.views,
            profile=watch_storage_profile(scenario.root),
            approval_grants=HostApprovalGrants(),
        )
        try:
            yield ctx, authority
        finally:
            authority.close_context(scenario.context_id)


@pytest.mark.anyio
async def test_a_linked_directory_prepares_the_actual_source_and_requested_alias(
    tmp_path: Path,
) -> None:
    real = tmp_path / "volume" / "exports"
    real.mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "volume", target_is_directory=True)
    async with _watch_context(tmp_path) as (ctx, authority):
        source = FileWatchSourceTool()(
            [f"{link}/exports/*.csv", f"{link}/exports/*.xlsx"]
        )
        prepared = await authority.prepare(source, ctx)
        try:
            assert prepared.source.identity.namespace is FilesystemNamespace.HOST
            assert prepared.source.identity.path == str(real.resolve())
            assert prepared.source.requested_identity.path == str(link / "exports")
            assert prepared.specification.paths == ("*.csv", "*.xlsx")
            requirement = prepared.requirements[0]
            assert isinstance(requirement.object, FilesystemPermissionObject)
            assert requirement.object.path == str(real.resolve())
        finally:
            prepared.close()


@pytest.mark.anyio
async def test_a_home_directory_is_expanded_then_prepared_from_the_actual_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    directory = home / "inbox" / "exports"
    directory.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    async with _watch_context(tmp_path) as (ctx, authority):
        prepared = await authority.prepare(
            FileWatchSourceTool()(["~/inbox/exports/"]), ctx
        )
        try:
            assert prepared.source.identity.namespace is FilesystemNamespace.HOST
            assert prepared.source.identity.path == str(directory.resolve())
            assert prepared.specification.paths == ("*",)
        finally:
            prepared.close()


@pytest.mark.anyio
@pytest.mark.parametrize("which", ["workspace", "shared"])
async def test_an_actual_context_directory_keeps_its_task_source_identity(
    tmp_path: Path, which: str
) -> None:
    async with _watch_context(tmp_path) as (ctx, authority):
        assert ctx.workdir is not None
        directory = ctx.workdir / "inbox" if which == "workspace" else ctx.private_root
        directory.mkdir(parents=True, exist_ok=True)
        prepared = await authority.prepare(
            FileWatchSourceTool()([f"{directory}/*.txt"]), ctx
        )
        try:
            assert prepared.source.identity.namespace is FilesystemNamespace.TASK
            assert prepared.source.identity.owner_context_id == ctx.context_id
            assert prepared.source.identity.path == (
                "/workspace/inbox" if which == "workspace" else "/agent"
            )
            assert prepared.specification.paths == ("*.txt",)
        finally:
            prepared.close()


@pytest.mark.anyio
async def test_a_missing_directory_cannot_supply_prepared_source_evidence(
    tmp_path: Path,
) -> None:
    async with _watch_context(tmp_path) as (ctx, authority):
        with pytest.raises(FileWatchDirectoryMissing) as refused:
            await authority.prepare(
                FileWatchSourceTool()([f"{tmp_path}/not-yet/*"]), ctx
            )
    assert refused.value.directory == str(tmp_path / "not-yet")


@pytest.mark.parametrize(
    "patterns",
    [
        ["/data/a/*.csv", "/data/b/*.csv"],
        ["/data/a/*.csv", "inbox/*.csv"],
        ["/data/*/exports/*.csv"],
    ],
)
def test_one_source_names_one_literal_directory(patterns: list[str]) -> None:
    with pytest.raises(ValueError):
        FileWatchSourceTool()(patterns)


def test_relative_patterns_name_no_directory() -> None:
    source = FileWatchSourceTool()(["inbox/*.txt"])
    assert (source.root, source.directory, source.paths) == (
        DataPlaneContentRoot.RUN_WORKDIR,
        None,
        ("inbox/*.txt",),
    )


@pytest.mark.anyio
async def test_named_folder_and_file_prepare_the_directory_that_supplies_entries(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    directory = home / "inbox" / "exports"
    directory.mkdir(parents=True)
    report = home / "inbox" / "report.csv"
    report.write_text("id\n", encoding="utf-8")
    async with _watch_context(tmp_path) as (ctx, authority):
        folder = await authority.prepare(FileWatchSourceTool()([str(directory)]), ctx)
        try:
            file = await authority.prepare(FileWatchSourceTool()([str(report)]), ctx)
            try:
                assert (folder.source.identity.path, folder.specification.paths) == (
                    str(directory.resolve()),
                    ("*",),
                )
                assert (file.source.identity.path, file.specification.paths) == (
                    str(report.parent.resolve()),
                    ("report.csv",),
                )
            finally:
                file.close()
        finally:
            folder.close()
