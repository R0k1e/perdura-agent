"""Bounded jsonl files of typed runtime diagnostics.

One JSON record per line under the Instance's log directory. The active file
holds half of the retention bound; when it is full it replaces the single
rotated generation, so the pair never holds more than the bound and the oldest
records leave first. A writer thread owns the only writes. Records are
observation-only state: a failure to store one never changes the runtime.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping
from pathlib import Path
from queue import Full, Queue
from threading import Lock, Thread
from typing import Protocol
from uuid import uuid4

from loguru import logger
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticRecord,
)
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    OperationId,
    RunId,
)
from pydantic import ValidationError

RUNTIME_DIAGNOSTIC_FILE_NAME = "diagnostics.jsonl"
ROTATED_RUNTIME_DIAGNOSTIC_FILE_NAME = "diagnostics.1.jsonl"

# Database files earlier releases kept in the Instance root. A current Host
# never opens, writes or deletes them; the storage gate still admits them where
# they exist and Agent code stays denied.
LEGACY_RUNTIME_DIAGNOSTIC_DATABASE_NAME = "runtime-diagnostics.db"
LEGACY_TRACE_DATABASE_NAME = "traces.db"

_PENDING_RECORDS_MAX = 10_000
# How many Inferences the running Host remembers its latest record of.
_LATEST_INFERENCES_MAX = 4096


def resolve_runtime_diagnostic_file_path(instance_dir: Path) -> Path:
    """Return the active diagnostics file; it sits beside the Host log."""
    return instance_dir / "_instance" / "logs" / RUNTIME_DIAGNOSTIC_FILE_NAME


def _rotated_path(path: Path) -> Path:
    return path.with_name(ROTATED_RUNTIME_DIAGNOSTIC_FILE_NAME)


class RuntimeDiagnosticSink(Protocol):
    """Transparent sink for one already-decided runtime observation."""

    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None: ...


class RuntimeDiagnosticLatest(Protocol):
    """The newest record the running Host made for each Inference."""

    def latest_record(
        self, context_id: ContextId, identity: str
    ) -> RuntimeDiagnosticRecord | None: ...


class RuntimeDiagnosticFileReader:
    """Read the file pair; every read sees the records retained right now."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._cache_lock = Lock()
        self._cache: tuple[object, tuple[RuntimeDiagnosticRecord, ...]] | None = None

    def list_records(
        self,
        *,
        context_id: ContextId | None = None,
        inference_id: InferenceAddress | None = None,
        operation_id: OperationId | None = None,
        limit: int = 500,
    ) -> tuple[RuntimeDiagnosticRecord, ...]:
        """The newest `limit` records that match every given filter."""

        if limit < 1:
            raise ValueError(
                "RuntimeDiagnosticFileReader.list_records: limit must be >= 1; "
                f"actual={limit!r} path={self._path!s}"
            )
        if context_id is None and (
            inference_id is not None or operation_id is not None
        ):
            raise ValueError(
                "Inference and Operation diagnostic filters require their Context"
            )
        matching = (
            record
            for record in self._newest_first()
            if (context_id is None or record.context_id == context_id)
            and (inference_id is None or record.inference_id == inference_id)
            and (operation_id is None or record.operation_id == operation_id)
        )
        return tuple(record for _, record in zip(range(limit), matching, strict=False))

    def list_inference_records(
        self,
        context_id: ContextId,
        inference_ids: tuple[InferenceAddress, ...],
        *,
        limit: int = 500,
    ) -> Mapping[InferenceAddress, tuple[RuntimeDiagnosticRecord, ...]]:
        """Each Inference's newest `limit` records in one pass."""

        return self._grouped(
            context_id,
            frozenset(inference_ids),
            lambda record: record.inference_id,
            limit,
        )

    def list_operation_records(
        self,
        context_id: ContextId,
        operation_ids: tuple[OperationId, ...],
        *,
        limit: int = 500,
    ) -> Mapping[OperationId, tuple[RuntimeDiagnosticRecord, ...]]:
        """Each exact Operation's newest `limit` records in one pass."""

        return self._grouped(
            context_id,
            frozenset(operation_ids),
            lambda record: record.operation_id,
            limit,
        )

    def _grouped[Identity: str](
        self,
        context_id: ContextId,
        identities: frozenset[Identity],
        identity_of: Callable[[RuntimeDiagnosticRecord], Identity | None],
        limit: int,
    ) -> Mapping[Identity, tuple[RuntimeDiagnosticRecord, ...]]:
        if limit < 1:
            raise ValueError("Diagnostic limit must be positive")
        grouped: dict[Identity, list[RuntimeDiagnosticRecord]] = {}
        for record in self._newest_first():
            identity = identity_of(record)
            if (
                identity is None
                or record.context_id != context_id
                or identity not in identities
            ):
                continue
            records = grouped.setdefault(identity, [])
            if len(records) < limit:
                records.append(record)
        return {identity: tuple(records) for identity, records in grouped.items()}

    def _newest_first(self) -> tuple[RuntimeDiagnosticRecord, ...]:
        # The active file is read first: a rotation between the two reads then
        # repeats records instead of hiding the ones that just moved.
        paths = (self._path, _rotated_path(self._path))
        signature = tuple(_signature(path) for path in paths)
        with self._cache_lock:
            if self._cache is not None and self._cache[0] == signature:
                return self._cache[1]
            retained: dict[str, RuntimeDiagnosticRecord] = {}
            for path in paths:
                for record in _read_file(path):
                    retained[record.diagnostic_id] = record
            records = tuple(
                sorted(
                    retained.values(),
                    key=lambda record: (record.occurred_at, record.diagnostic_id),
                    reverse=True,
                )
            )
            self._cache = (signature, records)
            return records


class RuntimeDiagnosticFileStore(RuntimeDiagnosticFileReader):
    """Append diagnostics to the file pair from one writer thread.

    The store never creates the Instance directory: a write after the root was
    removed fails as an observation instead of bringing the root back.

    A Host's store stamps each record with `host_runtime_id`, the Host run's own
    identity, so a reader can tell which Host run recorded it, and remembers the
    newest record of each Inference for as long as it runs.
    """

    def __init__(
        self,
        path: Path,
        *,
        retention_max_records: int,
        storage_guard: Callable[[], None] | None = None,
        host_runtime_id: str | None = None,
    ) -> None:
        if retention_max_records < 2:
            raise ValueError(
                "RuntimeDiagnosticFileStore: retention_max_records must be >= 2; "
                f"actual={retention_max_records!r} path={path!s}"
            )
        super().__init__(path)
        self.host_runtime_id = host_runtime_id
        self._generation_max = retention_max_records // 2
        self._storage_guard = storage_guard
        self._lock = Lock()
        self._pending: Queue[str | None] = Queue(maxsize=_PENDING_RECORDS_MAX)
        self._writer: Thread | None = None
        self._closed = False
        self._latest: OrderedDict[tuple[ContextId, str], RuntimeDiagnosticRecord] = (
            OrderedDict()
        )
        # Records in the active file, counted by the writer when it first writes.
        self._active_records: int | None = None

    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None:
        """Best-effort observation boundary; storage failure never changes runtime."""

        record = RuntimeDiagnosticRecord(
            **diagnostic.model_dump(),
            diagnostic_id=uuid4().hex,
            host_runtime_id=self.host_runtime_id,
        )
        with self._lock:
            if self._closed:
                self._report(record, "the store is closed")
                return
            self._remember(record)
            if self._writer is None:
                self._writer = Thread(
                    target=self._write_pending,
                    name="runtime-diagnostics-writer",
                    daemon=True,
                )
                self._writer.start()
            try:
                self._pending.put_nowait(record.model_dump_json() + "\n")
            except Full:
                self._report(record, "the writer is too far behind")

    def latest_record(
        self, context_id: ContextId, identity: str
    ) -> RuntimeDiagnosticRecord | None:
        """The newest record of one Inference or Operation in this Host run."""

        with self._lock:
            return self._latest.get((context_id, identity))

    def flush(self) -> None:
        """Return once every published record was written or given up on."""

        self._pending.join()

    def close(self) -> None:
        """Write what is pending and stop the writer; no further record is stored."""

        with self._lock:
            if self._closed:
                return
            self._closed = True
            writer = self._writer
        if writer is not None:
            self._pending.put(None)
            writer.join()

    def _newest_first(self) -> tuple[RuntimeDiagnosticRecord, ...]:
        self.flush()
        return super()._newest_first()

    def _remember(self, record: RuntimeDiagnosticRecord) -> None:
        if record.context_id is None:
            return
        for identity in {record.inference_id, record.operation_id} - {None}:
            key = (record.context_id, str(identity))
            self._latest[key] = record
            self._latest.move_to_end(key)
        while len(self._latest) > _LATEST_INFERENCES_MAX:
            self._latest.popitem(last=False)

    def _write_pending(self) -> None:
        while True:
            line = self._pending.get()
            try:
                if line is None:
                    return
                self._append(line)
            except Exception as error:
                logger.error(
                    "Runtime diagnostic persistence failed | location={} reason={}",
                    "RuntimeDiagnosticFileStore._append",
                    f"{type(error).__name__}: {error}",
                )
            finally:
                self._pending.task_done()

    def _append(self, line: str) -> None:
        if self._storage_guard is not None:
            self._storage_guard()
        # `parent.parent` must already exist: a removed Instance stays removed.
        self._path.parent.mkdir(exist_ok=True)
        if self._active_records is None:
            self._active_records = _complete_last_line(self._path)
        if self._active_records >= self._generation_max:
            self._path.replace(_rotated_path(self._path))
            self._active_records = 0
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(line)
        self._active_records += 1

    def _report(self, record: RuntimeDiagnosticRecord, reason: str) -> None:
        logger.error(
            "Runtime diagnostic persistence failed | location={} reason={} "
            "context=code:{} context_id:{} inference_id:{}",
            "RuntimeDiagnosticFileStore.publish",
            reason,
            record.code.value,
            record.context_id,
            record.inference_id,
        )


class BindableRuntimeDiagnosticSink(RuntimeDiagnosticSink):
    """Buffer startup diagnostics until instance config resolves the real store.

    Listeners hear each diagnostic once the store holds it; reads answer
    nothing until a store that can be read is bound.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._target: RuntimeDiagnosticSink | None = None
        self._latest: RuntimeDiagnosticLatest | None = None
        self._pending: tuple[RuntimeDiagnosticDraft, ...] = ()
        self._listeners: tuple[Callable[[RuntimeDiagnosticDraft], None], ...] = ()

    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None:
        with self._lock:
            target = self._target
            if target is None:
                self._pending = (*self._pending, diagnostic)
                return
            listeners = self._listeners
        target.publish(diagnostic)
        for listener in listeners:
            listener(diagnostic)

    def listen(self, listener: Callable[[RuntimeDiagnosticDraft], None]) -> None:
        """Hear every diagnostic published after the store is bound."""

        with self._lock:
            self._listeners = (*self._listeners, listener)

    def bind(
        self,
        target: RuntimeDiagnosticSink,
        *,
        latest: RuntimeDiagnosticLatest | None = None,
    ) -> None:
        with self._lock:
            if self._target is not None:
                raise ValueError(
                    "BindableRuntimeDiagnosticSink.bind: target is already bound"
                )
            pending = self._pending
            self._pending = ()
            self._target = target
            self._latest = latest
        for diagnostic in pending:
            target.publish(diagnostic)

    def latest_inference_record(
        self, context_id: ContextId, run_id: RunId
    ) -> RuntimeDiagnosticRecord | None:
        """The newest record this Host run made for one historical Run, if any."""

        latest = self._latest
        return None if latest is None else latest.latest_record(context_id, run_id)

    def latest_native_inference_record(
        self, context_id: ContextId, inference_id: OperationId
    ) -> RuntimeDiagnosticRecord | None:
        """The newest record this Host run made for one native Inference."""

        latest = self._latest
        return (
            None if latest is None else latest.latest_record(context_id, inference_id)
        )


def _signature(path: Path) -> tuple[int, int, int] | None:
    try:
        status = path.stat()
    except FileNotFoundError:
        return None
    return status.st_ino, status.st_size, status.st_mtime_ns


def _complete_last_line(path: Path) -> int:
    """Count the records of an existing file, ending a torn last line first."""
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return 0
    if content and not content.endswith(b"\n"):
        with path.open("ab") as handle:
            handle.write(b"\n")
        return content.count(b"\n") + 1
    return content.count(b"\n")


def _read_file(path: Path) -> tuple[RuntimeDiagnosticRecord, ...]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ()
    records: list[RuntimeDiagnosticRecord] = []
    for line in text.splitlines():
        try:
            records.append(RuntimeDiagnosticRecord.model_validate_json(line))
        except ValidationError:
            # A torn line from an interrupted write is not a record.
            continue
    return tuple(records)


__all__ = [
    "LEGACY_RUNTIME_DIAGNOSTIC_DATABASE_NAME",
    "LEGACY_TRACE_DATABASE_NAME",
    "ROTATED_RUNTIME_DIAGNOSTIC_FILE_NAME",
    "RUNTIME_DIAGNOSTIC_FILE_NAME",
    "BindableRuntimeDiagnosticSink",
    "RuntimeDiagnosticFileReader",
    "RuntimeDiagnosticFileStore",
    "RuntimeDiagnosticSink",
    "resolve_runtime_diagnostic_file_path",
]
