from __future__ import annotations

import os
import stat
import threading
from enum import StrEnum, unique
from pathlib import Path

import perdura.infra.persistence.instance.generation_gate as generation_gate_module
import pytest
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_namespace_root,
    context_resources_root,
    context_runtime_artifacts_root,
    context_runtime_root,
    context_shared_root,
    context_store_path,
    context_store_root,
    context_workspace_root,
)
from perdura.infra.persistence.instance.generation_gate import (
    InstanceStoreGenerationRejected,
    InstanceStoreInspection,
    inspect_instance_store_generation,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_cache_root,
    instance_task_environments_root,
)
from perdura.infra.persistence.message_log.schema import (
    CURRENT_MESSAGE_LOG_GENERATION,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.first_rows import write_first_rows
from perdura.kernel.context.models import ContextDeclarations, ContextMetadata
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.kernel.messaging.rows import RowStore
from perdura.primitive.identities import ContextId, LogPosition


@unique
class _RootKind(StrEnum):
    SYMLINK = "symlink"
    REGULAR_FILE = "regular-file"


def _definitions() -> EffectiveMessageDefinitionRegistry:
    bootstrap = MessageDefinitionRegistry()
    bootstrap.close()
    definitions = EffectiveMessageDefinitionRegistry(bootstrap)
    return definitions


async def _create_current_log(
    path: Path,
    *,
    scope: MessageScope,
    context_id: ContextId | None = None,
) -> None:
    if scope is MessageScope.CONTEXT:
        if context_id is None:
            raise ValueError("A Context log requires its exact Context owner")
        metadata = ContextMetadata(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title=str(context_id),
            instructions="Generation gate fixture",
        )
        owner_id = LogOwnerId(str(context_id))

        def first_rows(rows: RowStore) -> None:
            write_first_rows(
                ContextTransaction(rows, LogPosition(0)),
                metadata,
                ContextDeclarations(),
            )

    else:
        owner_id = LogOwnerId("local")
        first_rows = None
    log = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=_definitions(),
        scope=scope,
        owner_id=owner_id,
        first_rows=first_rows,
    )
    await log.close()


def _tree_snapshot(root: Path) -> tuple[tuple[str, int, int, int, bytes], ...]:
    paths = (root, *sorted(root.iterdir(), key=lambda path: path.as_posix()))
    entries: list[tuple[str, int, int, int, bytes]] = []
    for path in paths:
        metadata = path.stat(follow_symlinks=False)
        payload = _path_payload(path, mode=metadata.st_mode)
        relative = _relative_name(root, path)
        entries.append(
            (
                relative,
                metadata.st_mode,
                metadata.st_ino,
                metadata.st_mtime_ns,
                payload,
            )
        )
    return tuple(entries)


def _path_payload(path: Path, *, mode: int) -> bytes:
    if stat.S_ISREG(mode):
        return path.read_bytes()
    if stat.S_ISLNK(mode):
        return os.readlink(path).encode("utf-8")
    return b""


def _relative_name(root: Path, path: Path) -> str:
    if path == root:
        return "."
    return path.relative_to(root).as_posix()


@pytest.mark.anyio
async def test_absent_instance_root_is_accepted_without_creation(
    tmp_path: Path,
) -> None:
    instance_root = tmp_path / "absent-instance"

    inspection = await inspect_instance_store_generation(instance_root)

    assert inspection == InstanceStoreInspection(
        instance_root=instance_root,
        instance_log_path=instance_root / "_instance" / "db" / "domain.db",
        instance_log_exists=False,
        context_roots=(),
    )
    assert not instance_root.exists()


@pytest.mark.anyio
async def test_current_numbered_malformed_instance_log_is_rejected_without_mutation(
    tmp_path: Path,
) -> None:
    instance_root = tmp_path / "instance"
    instance_log = instance_root / "_instance" / "db" / "domain.db"
    instance_log.parent.mkdir(parents=True)
    with sqlite_transaction(instance_log) as connection:
        connection.execute("CREATE TABLE malformed (value INTEGER)")
        connection.execute(f"PRAGMA user_version = {CURRENT_MESSAGE_LOG_GENERATION}")
    before = _tree_snapshot(instance_root)

    with pytest.raises(InstanceStoreGenerationRejected) as captured:
        await inspect_instance_store_generation(instance_root)

    assert captured.value.relative_paths == (instance_log.relative_to(instance_root),)
    assert "invalid_message_log" in str(captured.value)
    assert _tree_snapshot(instance_root) == before


@pytest.mark.anyio
async def test_current_instance_and_context_logs_are_inspected_off_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance_root = tmp_path / "instance"
    instance_log = instance_root / "_instance" / "db" / "domain.db"
    context_z_log = context_store_path(instance_root, ContextId("context-z"))
    context_a_log = context_store_path(instance_root, ContextId("context-a"))
    await _create_current_log(instance_log, scope=MessageScope.INSTANCE)
    await _create_current_log(
        context_z_log, scope=MessageScope.CONTEXT, context_id=ContextId("context-z")
    )
    await _create_current_log(
        context_a_log, scope=MessageScope.CONTEXT, context_id=ContextId("context-a")
    )
    (instance_root / "config.yml").write_text("runtime: {}\n", encoding="utf-8")
    with sqlite_transaction(instance_root / "traces.db") as connection:
        connection.execute("CREATE TABLE spans (value INTEGER)")
    event_loop_thread = threading.get_ident()
    validation_calls: list[tuple[Path, int]] = []

    original_plan = generation_gate_module.plan_message_log_generation

    def _tracked_plan(path: Path):
        validation_calls.append((path, threading.get_ident()))
        return original_plan(path)

    monkeypatch.setattr(
        generation_gate_module,
        "plan_message_log_generation",
        _tracked_plan,
    )

    inspection = await inspect_instance_store_generation(instance_root)

    assert inspection.instance_log_exists is True
    assert inspection.instance_log_path == instance_log
    assert inspection.context_roots == (
        *sorted(
            (
                context_store_root(instance_root, ContextId("context-a")),
                context_store_root(instance_root, ContextId("context-z")),
            )
        ),
    )
    assert tuple(path for path, _thread_id in validation_calls) == (
        instance_log,
        *sorted((context_a_log, context_z_log)),
    )
    assert all(thread_id != event_loop_thread for _path, thread_id in validation_calls)


@pytest.mark.anyio
async def test_legacy_and_unknown_store_paths_are_aggregated_without_mutation(
    tmp_path: Path,
) -> None:
    instance_root = tmp_path / "instance"
    wrong_generation = instance_root / "job-b" / "db" / "domain.db"
    wrong_generation.parent.mkdir(parents=True)
    with sqlite_transaction(wrong_generation) as connection:
        connection.execute("PRAGMA user_version = 999")
    misplaced_domain = instance_root / "nested" / "job-c" / "db" / "domain.db"
    await _create_current_log(
        misplaced_domain,
        scope=MessageScope.CONTEXT,
        context_id=ContextId("misplaced-context"),
    )
    unknown_sqlite = instance_root / "unknown.sqlite"
    with sqlite_transaction(unknown_sqlite) as connection:
        connection.execute("CREATE TABLE unknown (value INTEGER)")
    marker_paths = (
        instance_root / "setup_state.json",
        instance_root / "secrets.env",
        instance_root / "plugin_assembly.yml",
        instance_root / "job-b" / ".view_state.json",
    )
    for marker in marker_paths:
        marker.write_text("legacy", encoding="utf-8")
    legacy_directories = (
        instance_root / "job-b" / "tasks" / "task-1" / "runtime_state",
        instance_root / "job-b" / "tasks" / "task-1" / "wal",
        instance_root / "job-b" / "tasks" / "task-1" / "snapshots",
    )
    for directory in legacy_directories:
        directory.mkdir(parents=True)
    before = _tree_snapshot(instance_root)

    with pytest.raises(InstanceStoreGenerationRejected) as captured:
        await inspect_instance_store_generation(instance_root)

    assert captured.value.relative_paths == tuple(
        sorted(
            (
                Path("job-b/.view_state.json"),
                Path("job-b/db/domain.db"),
                Path("job-b/tasks/task-1/runtime_state"),
                Path("job-b/tasks/task-1/snapshots"),
                Path("job-b/tasks/task-1/wal"),
                Path("nested/job-c/db/domain.db"),
                Path("plugin_assembly.yml"),
                Path("secrets.env"),
                Path("setup_state.json"),
                Path("unknown.sqlite"),
            ),
            key=lambda path: path.as_posix(),
        )
    )
    assert _tree_snapshot(instance_root) == before


@pytest.mark.anyio
async def test_nonregular_domain_path_and_sqlite_sidecar_are_rejected(
    tmp_path: Path,
) -> None:
    instance_root = tmp_path / "instance"
    invalid_domain_directory = instance_root / "job-a" / "db" / "domain.db"
    invalid_domain_directory.mkdir(parents=True)
    sqlite_sidecar = instance_root / "job-b" / "db" / "domain.db-wal"
    sqlite_sidecar.parent.mkdir(parents=True)
    sqlite_sidecar.write_bytes(b"legacy WAL")
    (instance_root / "traces.db-shm").write_bytes(b"observation SHM")
    before = _tree_snapshot(instance_root)

    with pytest.raises(InstanceStoreGenerationRejected) as captured:
        await inspect_instance_store_generation(instance_root)

    assert captured.value.relative_paths == (
        Path("job-a/db/domain.db"),
        Path("job-b/db/domain.db-wal"),
    )
    assert _tree_snapshot(instance_root) == before


@pytest.mark.anyio
@pytest.mark.parametrize("left", ["domain.db-shm", "domain.db-wal"])
async def test_what_is_left_of_a_lost_instance_store_refuses_the_start(
    tmp_path: Path, left: str
) -> None:
    """A start would make a new Instance store, which names no Context."""

    instance_root = tmp_path / "instance"
    side_file = instance_root / "_instance" / "db" / left
    side_file.parent.mkdir(parents=True)
    side_file.write_bytes(b"what was left")

    with pytest.raises(InstanceStoreGenerationRejected) as captured:
        await inspect_instance_store_generation(instance_root)

    assert captured.value.relative_paths == (Path("_instance/db") / left,)
    assert side_file.read_bytes() == b"what was left"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "root_kind",
    [_RootKind.SYMLINK, _RootKind.REGULAR_FILE],
)
async def test_invalid_instance_root_kind_is_rejected_without_mutation(
    tmp_path: Path,
    root_kind: _RootKind,
) -> None:
    instance_root = tmp_path / "instance"
    if root_kind is _RootKind.SYMLINK:
        target = tmp_path / "target"
        target.mkdir()
        instance_root.symlink_to(target, target_is_directory=True)
    if root_kind is _RootKind.REGULAR_FILE:
        instance_root.write_bytes(b"not-a-directory")
    metadata_before = instance_root.stat(follow_symlinks=False)
    payload_before = _path_payload(instance_root, mode=metadata_before.st_mode)

    with pytest.raises(InstanceStoreGenerationRejected) as captured:
        await inspect_instance_store_generation(instance_root)

    assert captured.value.relative_paths == (Path("."),)
    metadata_after = instance_root.stat(follow_symlinks=False)
    assert metadata_after.st_ino == metadata_before.st_ino
    assert metadata_after.st_mtime_ns == metadata_before.st_mtime_ns
    payload_after = _path_payload(instance_root, mode=metadata_after.st_mode)
    assert payload_after == payload_before


@pytest.mark.anyio
async def test_retired_observation_database_is_no_longer_admitted(
    tmp_path: Path,
) -> None:
    # The legacy trace database was deleted along with its migration, so no
    # writer targets that name any more. Admitting it would keep a file the
    # runtime can neither produce nor explain.
    instance_root = tmp_path / "instance"
    instance_log = instance_root / "_instance" / "db" / "domain.db"
    await _create_current_log(instance_log, scope=MessageScope.INSTANCE)
    with sqlite_transaction(instance_root / "telemetry.db") as connection:
        connection.execute("CREATE TABLE observation (value INTEGER)")

    with pytest.raises(InstanceStoreGenerationRejected) as captured:
        await inspect_instance_store_generation(instance_root)

    assert Path("telemetry.db") in captured.value.relative_paths


_ORIGINAL_SCANDIR = os.scandir


class _CountingListing:
    """One `os.scandir` iterator whose entries are counted as they are listed."""

    def __init__(self, path: str, counter: list[int]) -> None:
        self._listing = _ORIGINAL_SCANDIR(path)
        self._counter = counter

    def __enter__(self) -> _CountingListing:
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self._listing.close()

    def __iter__(self) -> _CountingListing:
        return self

    def __next__(self) -> os.DirEntry[str]:
        entry = next(self._listing)
        self._counter[0] += 1
        return entry

    def close(self) -> None:
        self._listing.close()


def _fill_runtime_content(root: Path, *, file_count: int) -> None:
    """Content a package or an Agent may produce, including files named like store state."""

    (root / "snapshot").mkdir(parents=True, exist_ok=True)
    package = root / "lib" / "site-packages" / "bundled"
    package.mkdir(parents=True, exist_ok=True)
    with sqlite_transaction(package / "bundled.sqlite") as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS bundled (value INTEGER)")
    with sqlite_transaction(package / "domain.db") as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS bundled (value INTEGER)")
    for index in range(file_count):
        (package / f"module_{index}.py").write_text("VALUE = 1\n", encoding="utf-8")


@pytest.mark.anyio
async def test_context_runtime_content_is_neither_listed_nor_judged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance_root = tmp_path / "instance"
    owner = ContextId("context-a")
    job_root = context_store_root(instance_root, owner)
    await _create_current_log(
        instance_root / "_instance" / "db" / "domain.db",
        scope=MessageScope.INSTANCE,
    )
    await _create_current_log(
        context_store_path(instance_root, owner),
        scope=MessageScope.CONTEXT,
        context_id=owner,
    )
    # Validating a WAL domain log leaves its sidecars beside it; settle them
    # so both measured inspections list the same store.
    await inspect_instance_store_generation(instance_root)
    runtime_root = context_runtime_root(instance_root, owner)
    runtime_content = (
        runtime_root / "venv",
        context_runtime_artifacts_root(instance_root, owner),
        runtime_root / "process-home",
        context_workspace_root(instance_root, owner),
        context_namespace_root(instance_root, owner),
        context_environment_root(instance_root, owner),
        context_shared_root(instance_root, owner),
        context_resources_root(instance_root, owner),
        instance_task_environments_root(instance_root) / "entry",
    )
    listed_entries = [0]

    def _counting_scandir(path: str) -> _CountingListing:
        return _CountingListing(path, listed_entries)

    monkeypatch.setattr(os, "scandir", _counting_scandir)

    async def _inspect_with_content(file_count: int) -> tuple[Path, ...]:
        for root in runtime_content:
            _fill_runtime_content(root, file_count=file_count)
        listed_entries[0] = 0
        inspection = await inspect_instance_store_generation(instance_root)
        return inspection.context_roots

    context_roots_small = await _inspect_with_content(4)
    entries_listed_small = listed_entries[0]
    context_roots_large = await _inspect_with_content(200)
    entries_listed_large = listed_entries[0]

    assert context_roots_small == context_roots_large == (job_root,)
    assert entries_listed_large == entries_listed_small


@pytest.mark.anyio
async def test_the_plugin_runtime_cache_is_neither_listed_nor_judged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance_root = tmp_path / "instance"
    await _create_current_log(
        instance_root / "_instance" / "db" / "domain.db",
        scope=MessageScope.INSTANCE,
    )
    misplaced_domain = instance_root / "nested" / "job-c" / "db" / "domain.db"
    await _create_current_log(
        misplaced_domain,
        scope=MessageScope.CONTEXT,
        context_id=ContextId("misplaced-context"),
    )
    # Validating the misplaced WAL database leaves its sidecars beside it, and
    # those sidecars are refused because they are not a canonical store. Settle
    # them so both measured inspections list and judge the same store.
    with pytest.raises(InstanceStoreGenerationRejected):
        await inspect_instance_store_generation(instance_root)
    package_root = (
        instance_cache_root(instance_root) / "plugin-packages" / "extracted-package"
    )
    listed_entries = [0]

    def _counting_scandir(path: str) -> _CountingListing:
        return _CountingListing(path, listed_entries)

    monkeypatch.setattr(os, "scandir", _counting_scandir)
    misplaced_relative = misplaced_domain.relative_to(instance_root)
    expected_rejection = (
        misplaced_relative,
        misplaced_relative.with_name("domain.db-shm"),
        misplaced_relative.with_name("domain.db-wal"),
    )

    async def _inspect_with_content(file_count: int) -> None:
        _fill_runtime_content(package_root, file_count=file_count)
        listed_entries[0] = 0
        with pytest.raises(InstanceStoreGenerationRejected) as captured:
            await inspect_instance_store_generation(instance_root)
        assert captured.value.relative_paths == expected_rejection

    await _inspect_with_content(4)
    entries_listed_small = listed_entries[0]
    await _inspect_with_content(200)
    entries_listed_large = listed_entries[0]

    assert entries_listed_large == entries_listed_small
