"""One Instance's outstanding shutdown resources and startup reconciliation."""

from __future__ import annotations

import stat
from pathlib import Path
from threading import Lock

import psutil
from anyio import current_time, fail_after, to_thread
from loguru import logger
from perdura.infra.persistence.instance.store_layout import instance_private_root
from perdura.infra.process.process_liveness import (
    ProcessIdentity,
    capture_process_identity,
    same_process,
)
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
from pydantic import BaseModel, ConfigDict

# A statement this process could not publish leaves the outstanding resources
# unknown; the next start of the same Instance in this process refuses on it.
_unpublished: dict[Path, Exception] = {}
_unpublished_lock = Lock()


class OwnedSocketIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    device: int
    inode: int

    @classmethod
    def capture(cls, path: Path) -> OwnedSocketIdentity:
        observed = path.lstat()
        if not stat.S_ISSOCK(observed.st_mode):
            raise ValueError(
                f"shutdown_debt: owned endpoint is not a socket; path={path}"
            )
        return cls(path=str(path), device=observed.st_dev, inode=observed.st_ino)

    def reclaim(self) -> None:
        path = Path(self.path)
        try:
            observed = path.lstat()
        except FileNotFoundError:
            return
        if (observed.st_dev, observed.st_ino) != (self.device, self.inode):
            return
        if not stat.S_ISSOCK(observed.st_mode):
            raise ValueError(f"shutdown_debt: owned endpoint changed type; path={path}")
        path.unlink()


class ShutdownDebtRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    processes: tuple[StoredProcessIdentity, ...] = ()
    hub_sockets: tuple[OwnedSocketIdentity, ...] = ()
    entries: tuple[UnreleasedProcessHome, ...] = ()

    @property
    def is_clean(self) -> bool:
        return not (self.processes or self.hub_sockets or self.entries)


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


class ShutdownDebtPublication:
    """Write one stop's resource statement where the next start reads it.

    Every write completes on the caller's thread before it returns, so the
    statement never waits on the stop budget and a process that exits right
    after a write keeps it.
    """

    def __init__(
        self, instance_root: Path, *, root_lease: InstanceRootLease | None = None
    ) -> None:
        self._path = shutdown_debt_path(instance_root)
        self._root_lease = root_lease
        self._written = False

    def publish(self, record: ShutdownDebtRecord) -> bool:
        """Write `record`, or clear an earlier write when `record` is clean."""

        if self._root_lease is not None and not self._root_lease.available():
            return False
        if record.is_clean and not self._written:
            return True
        try:
            _publish_record(self._path, record)
        except Exception as error:
            with _unpublished_lock:
                _unpublished[self._path] = error
            logger.exception("[shutdown_debt] resource evidence publication failed")
            return False
        with _unpublished_lock:
            _unpublished.pop(self._path, None)
        self._written = not record.is_clean
        return True


def _reclaim_process(identity: ProcessIdentity) -> bool:
    """End the recorded process; False when a live one may or may not be it."""
    try:
        process = psutil.Process(identity.pid)
        live = capture_process_identity(identity.pid)
        same = False if live is None else same_process(identity, live)
        if same is False or process.status() == psutil.STATUS_ZOMBIE:
            return True
        if same is None:
            return False
        process.kill()
        process.wait(timeout=5.0)
    except psutil.NoSuchProcess:
        pass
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
    try:
        raw = await to_thread.run_sync(path.read_text, "utf-8")
    except FileNotFoundError:
        return ShutdownDebtRecord()
    record = ShutdownDebtRecord.model_validate_json(raw)
    undecided = [
        identity
        for identity in record.processes
        if not await to_thread.run_sync(_reclaim_process, identity)
    ]
    if undecided:
        # The record holds start times only, and the clock has moved since. The
        # process may still use what the record names, and it may be a stranger,
        # so neither is touched and the next start asks again.
        logger.warning(
            "[shutdown_debt] kept outstanding resources whose processes may live: {}",
            undecided,
        )
        return record
    for socket in record.hub_sockets:
        await to_thread.run_sync(socket.reclaim)
    for home in record.entries:
        with fail_after(max(0.0, deadline_at - current_time())):
            await reclaim_process_home(home)
    await to_thread.run_sync(path.unlink)
    logger.warning("[shutdown_debt] reconciled outstanding resources: {}", record)
    return record
