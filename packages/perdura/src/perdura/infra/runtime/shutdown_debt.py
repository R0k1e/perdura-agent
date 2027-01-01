"""What the next Host of an Instance has to end or release before it starts.

A Host names every process here before the process runs, and at its stop also
the process homes it still holds. A clean stop removes the record.
"""

from __future__ import annotations

from pathlib import Path
from threading import Lock

from anyio import current_time, fail_after, to_thread
from loguru import logger
from perdura.infra.persistence.instance.store_layout import (
    instance_private_root,
    instance_process_mark_path,
)
from perdura.infra.process.process_broker import ProcessRecord
from perdura.infra.process.process_liveness import ProcessIdentity
from perdura.infra.process.process_session import end_recorded_session
from perdura.infra.process.stored_process_identity import StoredProcessIdentity
from perdura.infra.runtime.instance_root_lease import InstanceRootLease
from perdura.infra.runtime.sandbox.process_home import (
    UnreleasedProcessHome,
    reclaim_process_home,
)
from perdura.primitive.durable_io import (
    PublicationMode,
    make_directories,
    sync_directory,
    write_bytes,
)
from pydantic import BaseModel, ConfigDict, model_validator

# A statement this process could not publish leaves the outstanding resources
# unknown; the next start of the same Instance in this process refuses on it.
_unpublished: dict[Path, Exception] = {}
_unpublished_lock = Lock()


class ShutdownDebtRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    processes: tuple[StoredProcessIdentity, ...] = ()
    entries: tuple[UnreleasedProcessHome, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def _drop_shared_sockets(cls, value: object) -> object:
        """A stop before each sandbox had its own channel also named two sockets."""

        if not isinstance(value, dict):
            return value
        return {name: item for name, item in value.items() if name != "hub_sockets"}

    @property
    def is_clean(self) -> bool:
        return not (self.processes or self.entries)


def shutdown_debt_path(instance_root: Path) -> Path:
    # The filename and home-entry field are the established sidecar storage contract.
    return instance_private_root(instance_root.resolve()) / "process_home_debt.json"


def _publish_record(path: Path, record: ShutdownDebtRecord) -> None:
    if record.is_clean:
        try:
            path.unlink()
        except FileNotFoundError:
            return
        sync_directory(path.parent)
        return
    make_directories(path.parent)
    write_bytes(
        path,
        record.model_dump_json().encode("utf-8"),
        permissions=0o600,
        mode=PublicationMode.REPLACE,
    )


def _read_record(path: Path) -> ShutdownDebtRecord | None:
    try:
        return ShutdownDebtRecord.model_validate_json(path.read_text("utf-8"))
    except FileNotFoundError:
        return None


class ShutdownDebtPublication:
    """Write what this Host holds where the next start reads it.

    Every write completes on the caller's thread before it returns, so the
    statement never waits on the stop budget and a process that exits right
    after a write keeps it. What an earlier Host left and this one could not
    decide stays in every statement.
    """

    def __init__(
        self, instance_root: Path, *, root_lease: InstanceRootLease | None = None
    ) -> None:
        self._instance_root = instance_root
        self._path = shutdown_debt_path(instance_root)
        self._root_lease = root_lease
        self._kept = _read_record(self._path) or ShutdownDebtRecord()
        self._written = False
        self._stopping: ShutdownDebtRecord | None = None
        self._lock = Lock()

    def of_processes(self) -> ProcessRecord:
        """This statement as the broker keeps it while the Host runs."""

        mark = instance_process_mark_path(self._instance_root)
        make_directories(mark.parent)
        mark.touch(mode=0o600)
        return ProcessRecord(keep=self._keep_running, mark=mark)

    def _keep_running(self, processes: tuple[ProcessIdentity, ...]) -> None:
        """Name every process there is, or raise.

        The statement of a stop names more than these: what each process
        started. Only a process it does not name is added to it.
        """

        if self._root_lease is not None:
            self._root_lease.require()
        with self._lock:
            if self._stopping is not None:
                started = tuple(
                    process
                    for process in processes
                    if process not in self._stopping.processes
                )
                if not started:
                    return
                record = self._stopping.model_copy(
                    update={"processes": (*self._stopping.processes, *started)}
                )
                self._stopping = record
            else:
                record = ShutdownDebtRecord(processes=processes)
            self._write(record)

    def _write(self, record: ShutdownDebtRecord) -> None:
        whole = ShutdownDebtRecord(
            processes=(*self._kept.processes, *record.processes),
            entries=(*self._kept.entries, *record.entries),
        )
        _publish_record(self._path, whole)
        self._written = not whole.is_clean

    def publish(self, record: ShutdownDebtRecord) -> bool:
        """Write a stop's `record`, or clear an earlier write when it is clean."""

        if self._root_lease is not None and not self._root_lease.available():
            return False
        try:
            with self._lock:
                self._stopping = record
                if record.is_clean and not self._written:
                    return True
                self._write(record)
        except Exception as error:
            with _unpublished_lock:
                _unpublished[self._path] = error
            logger.exception("[shutdown_debt] resource evidence publication failed")
            return False
        with _unpublished_lock:
            _unpublished.pop(self._path, None)
        return True


async def reclaim_shutdown_debt(
    instance_root: Path, *, reclaim_timeout: float = 5.0
) -> ShutdownDebtRecord:
    path = shutdown_debt_path(instance_root)
    deadline_at = current_time() + reclaim_timeout
    with _unpublished_lock:
        unpublished = _unpublished.get(path)
    if unpublished is not None:
        raise unpublished
    record = await to_thread.run_sync(_read_record, path)
    if record is None:
        return ShutdownDebtRecord()
    mark = instance_process_mark_path(instance_root)
    undecided = [
        identity
        for identity in record.processes
        if not await to_thread.run_sync(end_recorded_session, identity, mark)
    ]
    if undecided:
        # Not proven to be of this Instance, or run as root and so not to be
        # ended from here. It may still use what the record names, so that is
        # not touched and the next start asks again.
        logger.warning(
            "[shutdown_debt] left alone what may be processes of others, and kept "
            "the record: {}",
            undecided,
        )
        return record
    for home in record.entries:
        with fail_after(max(0.0, deadline_at - current_time())):
            await reclaim_process_home(home)
    await to_thread.run_sync(path.unlink)
    logger.warning("[shutdown_debt] reconciled outstanding resources: {}", record)
    return record
