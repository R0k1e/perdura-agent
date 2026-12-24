from __future__ import annotations

import math
import time
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Self, TextIO
from urllib.parse import urlparse

import portalocker
from loguru import logger
from perdura.infra.process.process_liveness import ProcessIdentity
from perdura.infra.runtime.stop_budget import HOST_STOP_DEADLINE_SECONDS
from perdura.primitive.durable_io import sync_directory, sync_file
from pydantic import BaseModel, ConfigDict, field_validator

# An observation holds its shared lock for an instant; one that is suspended
# there delays a new owner for at most this long.
_OBSERVATION_WAIT_SECONDS = 5.0
_OBSERVATION_POLL_SECONDS = 0.01
_STOPPING_POLL_SECONDS = 0.05


class InstanceLockHolder(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    pid: int
    started_at: float
    runtime_id: str
    listen_origin: str | None = None
    product_version: str | None = None
    stopping: bool | None = None
    # Set by a holder that another process may have to signal.
    process: ProcessIdentity | None = None

    @field_validator("pid")
    @classmethod
    def _validate_pid(cls, value: int) -> int:
        if value <= 0:
            raise ValueError(
                "InstanceLockHolder.pid: expected a positive process id; "
                f"received pid={value!r}"
            )
        return value

    @field_validator("started_at")
    @classmethod
    def _validate_started_at(cls, value: float) -> float:
        if not math.isfinite(value) or value < 0:
            raise ValueError(
                "InstanceLockHolder.started_at: expected a finite non-negative "
                f"timestamp; received started_at={value!r}"
            )
        return value

    @field_validator("runtime_id")
    @classmethod
    def _validate_runtime_id(cls, value: str) -> str:
        if not value:
            raise ValueError(
                "InstanceLockHolder.runtime_id: expected a non-empty runtime id; "
                f"received runtime_id={value!r}"
            )
        return value

    @field_validator("listen_origin")
    @classmethod
    def _validate_listen_origin(cls, value: str | None) -> str | None:
        if value is None:
            return None
        origin = urlparse(value)
        port = origin.port
        if origin.scheme not in {"http", "https"} or origin.hostname is None:
            raise ValueError(
                "InstanceLockHolder.listen_origin: expected an HTTP listening origin"
            )
        if port == 0:
            raise ValueError(
                "InstanceLockHolder.listen_origin: a bound port must be positive"
            )
        return value


class InstanceLockState(StrEnum):
    HELD = "held"
    NOT_HELD = "not_held"
    UNKNOWN = "unknown"


class InstanceLockObservation(BaseModel):
    """One read-only ownership observation, distinct from process health."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: InstanceLockState
    holder: InstanceLockHolder | None = None
    reason: str | None = None


class InstanceLockDiagnostic(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    location: str
    reason: str
    path: Path
    requested_holder: InstanceLockHolder
    current_holder: InstanceLockHolder | None


class InstanceLockUnavailable(RuntimeError):
    def __init__(self, diagnostic: InstanceLockDiagnostic) -> None:
        self.diagnostic = diagnostic
        super().__init__(
            "InstanceLock.acquire: instance lock already held; "
            f"path={str(diagnostic.path)!r} "
            f"requested_holder={diagnostic.requested_holder.model_dump(mode='json')!r} "
            f"current_holder={None if diagnostic.current_holder is None else diagnostic.current_holder.model_dump(mode='json')!r}"
        )


class InstanceLockFailure(RuntimeError):
    def __init__(self, diagnostic: InstanceLockDiagnostic) -> None:
        self.diagnostic = diagnostic
        super().__init__(
            f"{diagnostic.location}: instance lock operation failed; "
            f"reason={diagnostic.reason} path={str(diagnostic.path)!r} "
            f"requested_holder={diagnostic.requested_holder.model_dump(mode='json')!r}"
        )


def read_instance_lock_holder(path: Path) -> InstanceLockHolder | None:
    try:
        encoded_holder = path.read_text(encoding="utf-8")
        return InstanceLockHolder.model_validate_json(encoded_holder)
    except (OSError, ValueError):
        return None


def _read_holder(path: Path) -> InstanceLockHolder | None:
    return read_instance_lock_holder(path)


def _open_lock_stream(path: Path) -> TextIO:
    return path.open(mode="a+", encoding="utf-8")


def declare_instance_stopping(path: Path, holder: InstanceLockHolder) -> None:
    """Say in ``holder``'s lock record that its Host is stopping.

    A later start then waits for the lock instead of attaching to this Host.
    Only the owner's own record is rewritten.
    """

    try:
        with path.open(mode="r+", encoding="utf-8") as stream:
            recorded = InstanceLockHolder.model_validate_json(stream.read())
            if recorded.runtime_id == holder.runtime_id:
                _write_holder(stream, recorded.model_copy(update={"stopping": True}))
    except (OSError, ValueError):
        logger.exception("[instance] the stop could not be recorded; path={}", path)


def _lock_as_owner(stream: TextIO, stop_record: Path) -> InstanceLockHolder | None:
    """Take exclusive ownership, waiting only for what is about to end.

    Observations end at once. An owner whose ``stop_record`` says its Host is
    stopping is waited for within that stop's own limit. Return that Host when
    it outlasted the limit; any other refusal is raised.
    """

    deadline = time.monotonic() + _OBSERVATION_WAIT_SECONDS
    stop_seen_at: float | None = None
    while True:
        try:
            portalocker.lock(
                stream,
                portalocker.LockFlags.EXCLUSIVE | portalocker.LockFlags.NON_BLOCKING,
            )
        except portalocker.LockException:
            pause = _OBSERVATION_POLL_SECONDS
            if _is_owned(stream):
                stopping = read_instance_lock_holder(stop_record)
                if stopping is None or not stopping.stopping:
                    raise
                now = time.monotonic()
                if stop_seen_at is None:
                    stop_seen_at = now
                    logger.info(
                        "[instance] waiting for the Host that is stopping; pid={}",
                        stopping.pid,
                    )
                elif now - stop_seen_at >= HOST_STOP_DEADLINE_SECONDS:
                    return stopping
                deadline = now + _OBSERVATION_WAIT_SECONDS
                pause = _STOPPING_POLL_SECONDS
            elif time.monotonic() >= deadline:
                raise
        else:
            return None
        time.sleep(pause)


def _is_owned(stream: TextIO) -> bool:
    """Whether an owner holds the lock; other observations do not count.

    The system's query for a lock does not see this kind of lock on Linux, so
    an observation takes a shared one, which only an owner's lock refuses.
    """

    try:
        portalocker.lock(
            stream, portalocker.LockFlags.SHARED | portalocker.LockFlags.NON_BLOCKING
        )
    except portalocker.LockException:
        return True
    portalocker.unlock(stream)
    return False


def _write_holder(stream: TextIO, holder: InstanceLockHolder) -> None:
    stream.seek(0)
    stream.truncate()
    # An older version refuses a field it does not know, so an unset one is absent.
    stream.write(holder.model_dump_json(exclude_none=True))
    sync_file(stream)


def instance_lock_path(instance_root: Path) -> Path:
    """Return the lock sidecar without placing state inside the audited root."""

    resolved_root = instance_root.expanduser().resolve(strict=False)
    if not resolved_root.name:
        raise ValueError(
            "instance_lock_path: expected an instance root with a final path "
            f"component; instance_root={str(instance_root)!r}"
        )
    return resolved_root.parent / f"{resolved_root.name}.lock"


class InstanceLock:
    """Exclusive ownership of one Instance, or of its supervision.

    ``stop_record`` is the lock file whose holder says whether the owner is
    stopping; it is this lock's own file unless named.
    """

    @staticmethod
    def observe(path: Path) -> InstanceLockObservation:
        """Read ownership without creating a lock or replacing its metadata."""
        try:
            with path.open(mode="r", encoding="utf-8") as stream:
                if not _is_owned(stream):
                    return InstanceLockObservation(state=InstanceLockState.NOT_HELD)
                holder = InstanceLockHolder.model_validate_json(stream.read())
                return InstanceLockObservation(
                    state=InstanceLockState.HELD, holder=holder
                )
        except FileNotFoundError:
            return InstanceLockObservation(state=InstanceLockState.NOT_HELD)
        except (OSError, ValueError):
            return InstanceLockObservation(
                state=InstanceLockState.UNKNOWN,
                reason="Instance lock ownership could not be observed.",
            )

    @staticmethod
    def read_live_holder(path: Path) -> InstanceLockHolder | None:
        """Return the current holder only when its ownership was observed."""
        return InstanceLock.observe(path).holder

    def __init__(
        self,
        *,
        path: Path,
        holder: InstanceLockHolder,
        stop_record: Path | None = None,
    ) -> None:
        if not path.name:
            raise ValueError(
                "InstanceLock.__init__: expected a file path with a name; "
                f"received path={str(path)!r}"
            )
        self._path = path
        self._holder = holder
        self._stop_record = path if stop_record is None else stop_record
        self._stream: TextIO | None = None

    @property
    def path(self) -> Path:
        return self._path

    @property
    def holder(self) -> InstanceLockHolder:
        return self._holder

    def acquire(self) -> None:
        if self._stream is not None:
            raise ValueError(
                "InstanceLock.acquire: lock instance is already acquired; "
                f"path={str(self._path)!r} holder={self._holder.model_dump(mode='json')!r}"
            )

        try:
            candidate_stream = _open_lock_stream(self._path)
        except OSError as error:
            raise self._failure(
                location="InstanceLock.acquire",
                reason="open_lock_file_failed",
            ) from error
        try:
            outlasted = _lock_as_owner(candidate_stream, self._stop_record)
        except portalocker.LockException as error:
            candidate_stream.close()
            diagnostic = InstanceLockDiagnostic(
                location="InstanceLock.acquire",
                reason="instance_lock_already_held",
                path=self._path,
                requested_holder=self._holder,
                current_holder=_read_holder(self._path),
            )
            raise InstanceLockUnavailable(diagnostic) from error
        except BaseException as error:
            candidate_stream.close()
            raise self._failure(
                location="InstanceLock.acquire",
                reason="acquire_operating_system_lock_failed",
            ) from error

        if outlasted is not None:
            candidate_stream.close()
            raise InstanceLockUnavailable(
                InstanceLockDiagnostic(
                    location="InstanceLock.acquire",
                    reason="stopping_host_outlasted_the_stop_limit",
                    path=self._path,
                    requested_holder=self._holder,
                    current_holder=outlasted,
                )
            )

        try:
            _write_holder(candidate_stream, self._holder)
            sync_directory(self._path.parent)
        except BaseException as error:
            try:
                self._close_locked_stream(candidate_stream)
            except BaseException as cleanup_error:
                raise self._failure(
                    location="InstanceLock.acquire",
                    reason=(
                        "write_holder_failed_and_cleanup_failed "
                        f"cleanup_error={cleanup_error}"
                    ),
                ) from error
            raise self._failure(
                location="InstanceLock.acquire",
                reason="write_holder_failed",
            ) from error
        self._stream = candidate_stream

    def release(self) -> None:
        active_stream = self._stream
        if active_stream is None:
            return
        try:
            portalocker.unlock(active_stream)
        except BaseException as error:
            try:
                active_stream.close()
            finally:
                self._stream = None
            raise self._failure(
                location="InstanceLock.release",
                reason="release_operating_system_lock_failed",
            ) from error
        try:
            active_stream.close()
        except BaseException as error:
            self._stream = None
            raise self._failure(
                location="InstanceLock.release",
                reason="close_lock_file_failed",
            ) from error
        self._stream = None

    def _close_locked_stream(self, stream: TextIO) -> None:
        try:
            portalocker.unlock(stream)
        finally:
            stream.close()

    def _failure(self, *, location: str, reason: str) -> InstanceLockFailure:
        return InstanceLockFailure(
            InstanceLockDiagnostic(
                location=location,
                reason=reason,
                path=self._path,
                requested_holder=self._holder,
                current_holder=None,
            )
        )

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        del exc_type, exc_value, traceback
        self.release()


__all__ = [
    "InstanceLock",
    "InstanceLockDiagnostic",
    "InstanceLockFailure",
    "InstanceLockHolder",
    "InstanceLockUnavailable",
    "declare_instance_stopping",
    "instance_lock_path",
    "read_instance_lock_holder",
]
