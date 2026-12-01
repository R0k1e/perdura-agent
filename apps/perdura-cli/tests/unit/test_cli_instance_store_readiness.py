from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import aiosqlite
import anyio
import pytest
from helpers.sqlite_transaction import sqlite_transaction
from perdura import __main__ as cli_entrypoint
from perdura.infra.config.paths import current_instance_selection
from perdura.infra.persistence.instance.generation_gate import (
    InstanceStoreGenerationRejected,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_message_log_path,
)
from perdura.infra.persistence.message_log.schema import (
    CURRENT_MESSAGE_LOG_GENERATION,
    PERSISTENCE_FORMAT_ID,
    initialize_store,
    read_store_generation,
)
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    instance_lock_path,
)
from perdura.kernel.actor.instance_current_state import plan_initial_instance_state
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.message_log import LegacyRuntimeStateDetected


async def _initialize_current_instance_log(path: Path) -> None:
    path.parent.mkdir(parents=True)
    async with aiosqlite.connect(path) as connection:
        await initialize_store(
            connection,
            plan=plan_initial_instance_state(ActorStateOwnerId(str(LOCAL_INSTANCE_ID))),
            path=path,
        )


def _write_current_instance_log(instance_root: Path) -> Path:
    path = instance_message_log_path(instance_root)
    anyio.run(_initialize_current_instance_log, path)
    return path


def _write_future_instance_log(instance_root: Path) -> Path:
    path = instance_message_log_path(instance_root)
    path.parent.mkdir(parents=True)
    with sqlite_transaction(path) as connection:
        connection.execute("CREATE TABLE future_store (value INTEGER)")
        connection.execute(
            f"PRAGMA user_version = {CURRENT_MESSAGE_LOG_GENERATION + 1}"
        )
        connection.execute(f"PRAGMA application_id = {PERSISTENCE_FORMAT_ID}")
    return path


def _write_malformed_instance_log(instance_root: Path) -> Path:
    path = instance_message_log_path(instance_root)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"not a SQLite database")
    return path


def _write_incompatible_current_format(instance_root: Path) -> Path:
    """A current-revision store whose declared format identity does not match."""

    path = _write_current_instance_log(instance_root)
    with sqlite_transaction(path) as connection:
        connection.execute("PRAGMA application_id = 0")
        version = connection.execute("PRAGMA user_version").fetchone()
        format_id = connection.execute("PRAGMA application_id").fetchone()
    if version != (CURRENT_MESSAGE_LOG_GENERATION,) or format_id != (0,):
        raise AssertionError(
            "incompatible current format fixture must keep the current revision "
            f"and replace only the format id; version={version!r} format_id={format_id!r}"
        )
    return path


def _stored_file_identities(root: Path) -> dict[Path, tuple[int, int, bytes]]:
    identities: dict[Path, tuple[int, int, bytes]] = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        metadata = path.stat()
        identities[path] = (metadata.st_dev, metadata.st_ino, path.read_bytes())
    return identities


def _holder(runtime_id: str) -> InstanceLockHolder:
    return InstanceLockHolder(pid=1, started_at=1.0, runtime_id=runtime_id)


def test_provider_list_reads_current_store_when_host_owns_instance_lock(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance_root = tmp_path / "current-instance"
    _write_current_instance_log(instance_root)
    lock = InstanceLock(
        path=instance_lock_path(instance_root),
        holder=_holder("resident-host"),
    )
    lock.acquire()
    try:
        exit_code = cli_entrypoint.main(
            ["--instance", str(instance_root), "provider", "list"]
        )
    finally:
        lock.release()

    assert exit_code == 0
    assert "providers" in capsys.readouterr().out
    assert (
        read_store_generation(instance_message_log_path(instance_root))
        == CURRENT_MESSAGE_LOG_GENERATION
    )


@pytest.mark.parametrize(
    "write_store",
    (
        _write_future_instance_log,
        _write_malformed_instance_log,
    ),
    ids=("future-generation", "malformed"),
)
def test_provider_list_preserves_resident_holder_for_inexact_store(
    tmp_path: Path,
    write_store: Callable[[Path], Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance_root = tmp_path / "resident-inexact-instance"
    instance_log = write_store(instance_root)
    bytes_before = instance_log.read_bytes()
    holder = _holder("resident-inexact")
    lock = InstanceLock(
        path=instance_lock_path(instance_root),
        holder=holder,
    )
    lock.acquire()
    try:
        code = cli_entrypoint.main(
            ["--instance", str(instance_root), "provider", "list"]
        )
    finally:
        lock.release()

    assert code == 2
    assert '"error": "INSTANCE_IN_USE"' in capsys.readouterr().err
    assert instance_log.read_bytes() == bytes_before
    assert not (instance_root / "_instance" / "superseded").exists()


def test_provider_list_preserves_resident_holder_when_instance_is_missing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance_root = tmp_path / "missing-resident-instance"
    holder = _holder("resident-missing")
    lock = InstanceLock(
        path=instance_lock_path(instance_root),
        holder=holder,
    )
    lock.acquire()
    try:
        code = cli_entrypoint.main(
            ["--instance", str(instance_root), "provider", "list"]
        )
    finally:
        lock.release()

    assert code == 2
    assert '"error": "INSTANCE_IN_USE"' in capsys.readouterr().err
    assert not instance_root.exists()


def test_empty_unlocked_provider_list_does_not_create_a_message_log(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance_root = tmp_path / "empty-instance"

    exit_code = cli_entrypoint.main(
        ["--instance", str(instance_root), "provider", "list"]
    )

    assert exit_code == 0
    assert "providers" in capsys.readouterr().out
    assert not instance_message_log_path(instance_root).exists()


def test_cli_rejects_future_generation_without_empty_state_fallback(
    tmp_path: Path,
) -> None:
    instance_root = tmp_path / "future-instance"
    _write_future_instance_log(instance_root)

    with pytest.raises(InstanceStoreGenerationRejected):
        cli_entrypoint.main(["--instance", str(instance_root), "provider", "list"])

    assert current_instance_selection() is None


def test_cli_rejects_malformed_store_without_mutation(tmp_path: Path) -> None:
    instance_root = tmp_path / "malformed-instance"
    instance_log = _write_malformed_instance_log(instance_root)
    bytes_before = instance_log.read_bytes()

    with pytest.raises(LegacyRuntimeStateDetected):
        cli_entrypoint.main(["--instance", str(instance_root), "provider", "list"])

    assert instance_log.read_bytes() == bytes_before
    assert current_instance_selection() is None


def test_cli_refuses_an_incompatible_current_revision_without_mutation(
    tmp_path: Path,
) -> None:
    instance_root = tmp_path / "incompatible-current-instance"
    _write_incompatible_current_format(instance_root)
    before = _stored_file_identities(instance_root)

    with pytest.raises(LegacyRuntimeStateDetected) as refusal:
        cli_entrypoint.main(["--instance", str(instance_root), "provider", "list"])

    assert refusal.value.actual_generation == CURRENT_MESSAGE_LOG_GENERATION
    assert refusal.value.expected_generation == CURRENT_MESSAGE_LOG_GENERATION
    assert refusal.value.reason.startswith("persistence_format_id_mismatch")
    assert _stored_file_identities(instance_root) == before
    assert current_instance_selection() is None
