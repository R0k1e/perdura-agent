"""One filesystem materialization mechanism for MessageLog generations."""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

from perdura.infra.persistence.message_log.generation_upgrade import (
    GenerationMigrator,
    GenerationMigratorChain,
    GenerationUpgradeRejection,
    UpgradePlan,
    default_generation_migrator_chain,
)
from perdura.infra.persistence.message_log.schema import (
    read_store_generation,
    validate_store_at_generation,
)
from perdura.infra.persistence.message_log.store_publication import (
    publish_owned_reservation,
    remove_owned_reservation,
    reserve_store_exclusively,
)
from perdura.infra.runtime.process_scratch import ProcessScratch


class MessageLogGenerationMaterializationRejected(ValueError):
    """One source cannot reach the current MessageLog generation."""

    def __init__(self, message: str, *, rejection: GenerationUpgradeRejection) -> None:
        super().__init__(message)
        self.rejection = rejection


class CurrentMessageLogLease:
    """Reference-count one process-local current-generation database view."""

    def __init__(
        self,
        *,
        path: Path,
        scratch_directory: Path | None,
    ) -> None:
        self._path = path
        self._scratch_directory = scratch_directory
        self._lock = Lock()
        self._active_readers = 0
        self._retired = False
        self._cleaned = False

    @property
    def path(self) -> Path:
        return self._path

    @contextmanager
    def acquire(self) -> Iterator[Path]:
        with self._lock:
            if self._retired:
                raise RuntimeError(
                    "CurrentMessageLogLease.acquire: lease is retired; "
                    f"path={str(self._path)!r}"
                )
            self._active_readers += 1
        try:
            yield self._path
        finally:
            cleanup = False
            with self._lock:
                self._active_readers -= 1
                cleanup = self._retired and self._active_readers == 0
            if cleanup:
                self._cleanup()

    def retire(self) -> None:
        cleanup = False
        with self._lock:
            self._retired = True
            cleanup = self._active_readers == 0
        if cleanup:
            self._cleanup()

    def _cleanup(self) -> None:
        scratch_directory: Path | None = None
        with self._lock:
            if self._cleaned:
                return
            self._cleaned = True
            scratch_directory = self._scratch_directory
            self._scratch_directory = None
        if scratch_directory is not None:
            shutil.rmtree(scratch_directory, ignore_errors=True)


def plan_message_log_generation(
    source: Path,
    *,
    chain: GenerationMigratorChain | None = None,
) -> UpgradePlan:
    """Plan one source through the sole registered generation chain."""

    resolved_chain = default_generation_migrator_chain() if chain is None else chain
    generation = read_store_generation(source)
    outcome = resolved_chain.plan_upgrade(generation)
    if isinstance(outcome, GenerationUpgradeRejection):
        raise MessageLogGenerationMaterializationRejected(
            "plan_message_log_generation: source cannot reach current generation; "
            f"path={str(source)!r} reason={outcome.reason.value!r} "
            f"from_generation={outcome.from_generation!r} "
            f"to_generation={outcome.to_generation!r} detail={outcome.detail!r}",
            rejection=outcome,
        )
    return outcome


def materialize_current_message_log(
    source: Path,
    *,
    scratch: ProcessScratch,
    chain: GenerationMigratorChain | None = None,
) -> CurrentMessageLogLease:
    """Return a leased current view without changing the source database.

    An upgraded copy lives in this process's scratch lease until the lease
    retires it, or until the scratch lease is reclaimed after any death.
    """

    plan = plan_message_log_generation(source, chain=chain)
    if not plan.steps:
        validate_store_at_generation(source, plan.to_generation)
        return CurrentMessageLogLease(path=source, scratch_directory=None)
    scratch_directory = scratch.directory("message-log-generation-")
    target = scratch_directory / source.name
    try:
        _copy_database(source, target)
        apply_generation_plan(target, plan, owner_database=source)
        return CurrentMessageLogLease(
            path=target,
            scratch_directory=scratch_directory,
        )
    except BaseException:
        shutil.rmtree(scratch_directory, ignore_errors=True)
        raise


def publish_message_log_upgrade(
    source: Path,
    *,
    plan: UpgradePlan,
) -> None:
    """Validate an upgraded copy before the shared owner publishes it."""

    target, identity = reserve_store_exclusively(source)
    try:
        _copy_database(source, target)
        apply_generation_plan(target, plan, owner_database=source)
        publish_owned_reservation(target, source, identity, replace=True)
    finally:
        remove_owned_reservation(target, identity)


def apply_generation_plan(
    target: Path, plan: UpgradePlan, *, owner_database: Path
) -> None:
    """Apply every adjacent registered step to one copy, then validate it.

    Only the current revision has a structural contract, so the copy is
    validated once it has reached the plan's target revision.
    """

    for step in plan.steps:
        _apply_step(target, step, owner_database)
    if plan.steps:
        validate_store_at_generation(target, plan.to_generation)


def _copy_database(source_path: Path, target_path: Path) -> None:
    """Byte-copy the source file (and WAL/SHM sidecars) without opening it.

    SQLite backup against a live file can checkpoint WAL into the source.
    Public export and retained reads must not mutate the caller's store.
    """

    shutil.copy2(source_path, target_path)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{source_path}{suffix}")
        if sidecar.is_file():
            shutil.copy2(sidecar, Path(f"{target_path}{suffix}"))


def _apply_step(target: Path, step: GenerationMigrator, owner_database: Path) -> None:
    connection = sqlite3.connect(target)
    try:
        step.upgrade(connection, owner_database)
        connection.commit()
    finally:
        connection.close()


__all__ = [
    "CurrentMessageLogLease",
    "MessageLogGenerationMaterializationRejected",
    "apply_generation_plan",
    "materialize_current_message_log",
    "plan_message_log_generation",
    "publish_message_log_upgrade",
]
