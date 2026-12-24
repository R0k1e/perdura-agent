"""Shared-memory blob transport serialization and lifecycle owner."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import importlib
import json
import mmap
import os
import pickle
import posix
import re
import secrets
import stat
import sys
import time
import types
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from multiprocessing.shared_memory import SharedMemory
from pathlib import Path
from threading import Lock
from typing import (
    Any,  # Type-boundary rationale: sandbox blobs contain runtime-defined payloads
    Protocol,
    runtime_checkable,
)
from weakref import WeakValueDictionary

import icontract
from loguru import logger
from perdura.infra.runtime.sandbox.task_namespace_launch import (
    SHARED_MEMORY_DIRECTORY,
    prepare_ordinary_peer_ipc,
)
from perdura.kernel.execution.namespace_generation import dump_namespace, load_namespace
from perdura.kernel.execution.python_value import PythonValueGraph
from perdura.primitive.durable_io import make_directories

# Type-boundary rationale: blob values are supplied with a runtime schema at the sandbox process
# boundary and may be dataframe, ndarray, or another pickleable Python value.
type BlobValue = Any


@runtime_checkable
class _PosixSharedMemoryUnlink(Protocol):
    def shm_unlink(self, name: str, /) -> None: ...


_posix_shared_memory = importlib.import_module("_posixshmem")
if not isinstance(_posix_shared_memory, _PosixSharedMemoryUnlink):
    raise TypeError("The POSIX shared-memory extension has no shm_unlink entrypoint")

# Bound before the sandbox replaces `os.open` for Agent code: the journal is
# the Runtime's own write, never an Operation of the code that displayed a value.
_REAL_OS_OPEN = os.open

_UID_SEPARATOR = ":"
_NAMESPACE_PATTERN = re.compile(r"[A-Za-z0-9_-]{22}")
_SHM_SUFFIX_PATTERN = re.compile(r"[0-9a-f]{6}")
# A segment of exactly the bytes it was given, decoded as those bytes.
_RAW_ENCODING = "raw"
_SHM_OPEN_RETRY_COUNT = 4
_SHM_OPEN_RETRY_DELAY_S = 0.01

# An ndarray crosses as one flat Arrow column with its shape and dtype in the
# schema metadata. Only a native-endian boolean, integer or floating array has
# a buffer Arrow can take as it is; any other array is pickled.
_NDARRAY_COLUMN = "data"
_NDARRAY_SHAPE_KEY = b"perdura.ndarray.shape"
_NDARRAY_DTYPE_KEY = b"perdura.ndarray.dtype"
_ARROW_NDARRAY_KINDS = frozenset("biuf")


class BlobPurpose(StrEnum):
    """Semantic owner intent for one shared-memory blob."""

    SANDBOX_PAYLOAD = "sandbox_payload"
    SPAWN_ARGS = "spawn_args"
    FINISH_PAYLOAD = "finish_payload"
    TASK_INIT_VARS = "task_init_vars"
    RUNTIME_STATE_TRANSFER = "runtime_state_transfer"
    NAMESPACE_GENERATION = "namespace_generation"
    PYTHON_VALUE_TRANSFER = "python_value_transfer"


@dataclass(frozen=True)
class BlobRecord:
    uid: str
    owner_runtime_identity: str | None
    request_id: str | None
    purpose: BlobPurpose
    created_at: float


@dataclass
class _AllocationDomain:
    lock: Lock = field(default_factory=Lock)
    active_producers: int = 0
    retired: bool = False
    retirement_complete: bool = False


_domain_owners: WeakValueDictionary[Path, _AllocationDomain] = WeakValueDictionary()
_domain_owners_lock = Lock()


def _allocation_domain(directory: Path | None) -> _AllocationDomain:
    if directory is None:
        return _AllocationDomain()
    key = directory.resolve()
    with _domain_owners_lock:
        existing = _domain_owners.get(key)
        if existing is not None:
            return existing
        owner = _AllocationDomain()
        _domain_owners[key] = owner
        return owner


def _stop_domain_producers(directory: Path) -> _AllocationDomain | None:
    with _domain_owners_lock:
        owner = _domain_owners.get(directory.resolve())
    if owner is not None:
        with owner.lock:
            owner.retired = True
            if owner.active_producers:
                raise RuntimeError(
                    "Shared-memory allocation domain still has active producers; "
                    f"directory={directory!s} count={owner.active_producers}"
                )
    return owner


def _finish_domain_retirement(directory: Path, owner: _AllocationDomain | None) -> None:
    if owner is not None:
        with owner.lock:
            owner.retirement_complete = True
        with _domain_owners_lock:
            if _domain_owners.get(directory.resolve()) is owner:
                del _domain_owners[directory.resolve()]


def _load_arrow() -> tuple[types.ModuleType, types.ModuleType] | None:
    try:
        arrow = importlib.import_module("pyarrow")
        arrow_ipc = importlib.import_module("pyarrow.ipc")
    except ImportError:
        return None
    return arrow, arrow_ipc


def _load_numpy() -> types.ModuleType | None:
    try:
        return importlib.import_module("numpy")
    except ImportError:
        return None


def encode_uid(shm_name: str, size: int, encoding: str) -> str:
    return f"{shm_name}{_UID_SEPARATOR}{size}{_UID_SEPARATOR}{encoding}"


@icontract.require(
    lambda uid: len(uid.rsplit(_UID_SEPARATOR, 2)) >= 3,
    error=lambda uid: ValueError(f"Invalid SharedBlobStore uid: {uid!r}"),
)
def decode_uid(uid: str) -> tuple[str, int, str]:
    shm_name, size_text, encoding = uid.rsplit(_UID_SEPARATOR, 2)
    return shm_name, int(size_text), encoding


def arrow_serialize(value: BlobValue) -> bytes | None:
    """Encode supported dataframe values as an Arrow IPC stream.

    The value's type is read before pyarrow is imported: a value that is
    neither a pandas DataFrame nor a numpy ndarray never loads either native
    library, and one that is implies its own library is already loaded.
    """
    value_type = type(value)
    type_name = value_type.__name__
    type_module = (
        getattr(value_type, "__module__", "") or ""
    )  # Type-boundary rationale: some third-party extension types do not expose __module__
    is_frame = type_name == "DataFrame" and type_module.startswith("pandas")
    is_array = type_name == "ndarray" and type_module.startswith("numpy")
    if not (is_frame or is_array):
        return None
    loaded_arrow = _load_arrow()
    if loaded_arrow is None:
        return None
    arrow, arrow_ipc = loaded_arrow

    if is_frame:
        table = arrow.Table.from_pandas(value)
    else:
        numpy = _load_numpy()
        if numpy is None:
            return None
        if value.dtype.kind not in _ARROW_NDARRAY_KINDS or not value.dtype.isnative:
            return None
        # One flat column of the array's own buffer, in C order; Arrow wraps a
        # contiguous numeric buffer without converting an element.
        flat = numpy.ascontiguousarray(value).reshape(-1)
        table = arrow.table(
            {_NDARRAY_COLUMN: arrow.array(flat)},
            metadata={
                _NDARRAY_SHAPE_KEY: json.dumps(list(value.shape)),
                _NDARRAY_DTYPE_KEY: value.dtype.str,
            },
        )

    sink = arrow.BufferOutputStream()
    with arrow_ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return bytes(sink.getvalue())


def arrow_deserialize(
    data: bytes | memoryview,
) -> BlobValue:
    """Decode one Arrow IPC stream into its dataframe value."""
    loaded_arrow = _load_arrow()
    if loaded_arrow is None:
        raise ImportError("pyarrow is required for SharedBlobStore deserialization")
    arrow, arrow_ipc = loaded_arrow

    reader = arrow_ipc.open_stream(arrow.BufferReader(data))
    table = reader.read_all()
    metadata = table.schema.metadata or {}
    if _NDARRAY_SHAPE_KEY in metadata:
        numpy = _load_numpy()
        if numpy is None:
            raise ImportError("numpy is required for SharedBlobStore deserialization")
        shape = tuple(json.loads(metadata[_NDARRAY_SHAPE_KEY]))
        dtype = numpy.dtype(metadata[_NDARRAY_DTYPE_KEY].decode("ascii"))
        # Copied out once: the stream may be a view of a shared-memory segment
        # that is closed as soon as this returns.
        flat = numpy.array(table.column(_NDARRAY_COLUMN).to_numpy(), dtype=dtype)
        return flat.reshape(shape)
    return table.to_pandas()


def encode(value: BlobValue) -> tuple[bytes, str]:
    """Serialize one sandbox blob with Arrow or pickle."""
    arrow_data = arrow_serialize(value)
    if arrow_data is not None:
        return arrow_data, "arrow"
    return pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL), "pickle"


def decode(
    data: bytes | memoryview,
    encoding: str,
) -> BlobValue:
    """Reconstruct a blob in the receiving execution subprocess only."""
    if encoding == _RAW_ENCODING:
        return bytes(data)
    if encoding == "arrow":
        return arrow_deserialize(data)
    if encoding in {"pickle", "cloudpickle"}:
        return load_namespace(bytes(data))
    raise ValueError(f"Unsupported shared-memory encoding: {encoding!r}")


def _validate_namespace(namespace: str) -> None:
    if _NAMESPACE_PATTERN.fullmatch(namespace) is None:
        raise ValueError("SharedBlobStore requires a private 128-bit namespace")


def _namespace_directory(namespace: str) -> Path:
    _validate_namespace(namespace)
    return Path(SHARED_MEMORY_DIRECTORY) / namespace


def _validate_uid_namespace(uid: str, namespace: str) -> tuple[str, int, str]:
    _validate_namespace(namespace)
    name, size, encoding = decode_uid(uid)
    prefix = namespace + "_"
    if (
        not name.startswith(prefix)
        or _SHM_SUFFIX_PATTERN.fullmatch(name[len(prefix) :]) is None
    ):
        raise ValueError("SharedBlobStore shared-memory namespace mismatch")
    if size < 0 or encoding not in {"raw", "pickle", "arrow", "cloudpickle"}:
        raise ValueError("SharedBlobStore invalid transfer size or encoding")
    return name, size, encoding


class _FileSharedMemory:
    """Linux Task-local mmap backing under the Task's mounted shm directory.

    The backing is runtime IPC, not a file the Agent opened: it calls the
    ``posix`` entry points directly, which the sandbox's Agent file
    interception (confinement, write grounding and the file ledger) does not
    wrap, so a transfer read inside an Agent Step is neither refused nor
    recorded as an Agent file effect.
    """

    def __init__(self, *, name: str, create: bool, size: int = 0) -> None:
        self.name = name
        namespace = name.rsplit("_", 1)[0]
        path = _namespace_directory(namespace) / name
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        if create:
            flags |= os.O_CREAT | os.O_EXCL
        descriptor = posix.open(os.fspath(path), flags, 0o600)
        try:
            if create:
                os.ftruncate(descriptor, size)
                prepare_ordinary_peer_ipc(path)
            status = os.fstat(descriptor)
            if not stat.S_ISREG(status.st_mode):
                raise ValueError("SharedBlobStore backing must be a regular file")
            self.size = status.st_size
            self._mapping = mmap.mmap(descriptor, self.size)
        finally:
            os.close(descriptor)
        self.buf: memoryview | None = memoryview(self._mapping)
        self._path = path

    def close(self) -> None:
        if self.buf is not None:
            self.buf.release()
            self.buf = None
        self._mapping.close()

    def unlink(self) -> None:
        posix.unlink(os.fspath(self._path))


def _prepare_namespace_directory(namespace: str) -> None:
    if sys.platform != "linux":
        return
    directory = _namespace_directory(namespace)
    directory.mkdir(mode=0o700, exist_ok=True)
    status = directory.lstat()
    if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.geteuid():
        raise ValueError("SharedBlobStore namespace directory is not privately owned")
    prepare_ordinary_peer_ipc(directory)
    if os.geteuid() == 0:
        directory.chmod(0o770)


def create_shared_memory(
    *, size: int, namespace: str, name: str | None = None
) -> SharedMemory | _FileSharedMemory:
    _validate_namespace(namespace)
    if name is not None:
        _validate_uid_namespace(encode_uid(name, 0, _RAW_ENCODING), namespace)
        if sys.platform == "linux":
            return _FileSharedMemory(name=name, create=True, size=size)
        return SharedMemory(name=name, create=True, size=size, track=False)
    for _ in range(16):
        name = namespace + "_" + secrets.token_hex(3)
        try:
            if sys.platform == "linux":
                return _FileSharedMemory(name=name, create=True, size=size)
            return SharedMemory(name=name, create=True, size=size, track=False)
        except FileExistsError:
            continue
    raise FileExistsError("SharedBlobStore could not allocate an unused segment name")


def open_shared_memory(
    *, name: str, namespace: str
) -> SharedMemory | _FileSharedMemory:
    _validate_uid_namespace(encode_uid(name, 0, _RAW_ENCODING), namespace)
    if sys.platform == "linux":
        return _FileSharedMemory(name=name, create=False)
    return SharedMemory(name=name, create=False, track=False)


def unlink_shared_memory(*, name: str) -> None:
    """Release an owned POSIX name even if allocation died before sizing it."""
    namespace = name.rsplit("_", 1)[0]
    _validate_uid_namespace(encode_uid(name, 0, _RAW_ENCODING), namespace)
    if sys.platform == "linux":
        posix.unlink(os.fspath(_namespace_directory(namespace) / name))
    else:
        _posix_shared_memory.shm_unlink(f"/{name}")


def create_shared_blob_journal(root: Path) -> Path:
    """Acquire one allocation domain before either peer can create segments."""
    make_directories(root)
    directory = root / secrets.token_urlsafe(16)
    directory.mkdir()
    prepare_ordinary_peer_ipc(directory)
    if directory.stat().st_mode & 0o020:
        directory.chmod(0o770)
    return directory


def _journal_segment_name(directory: Path, allocation: str) -> str:
    _validate_namespace(directory.name)
    if _SHM_SUFFIX_PATTERN.fullmatch(allocation) is None:
        raise ValueError(f"Invalid shared-memory allocation identity: {allocation!r}")
    return f"{directory.name}_{allocation}"


def _journal_marker(directory: Path, name: str) -> Path:
    allocation = name.removeprefix(f"{directory.name}_")
    if _journal_segment_name(directory, allocation) != name:
        raise ValueError(f"Shared-memory name belongs to another owner: {name!r}")
    return directory / allocation


def _release_shared_blob(uid: str, directory: Path | None) -> bool:
    name, _, _ = decode_uid(uid)
    marker = None if directory is None else _journal_marker(directory, name)
    try:
        try:
            unlink_shared_memory(name=name)
        except FileNotFoundError:
            pass
        if marker is not None:
            marker.unlink(missing_ok=True)
    except OSError as error:
        logger.warning(
            f"[shared_blob_store] retained failed release name={name!r}: {error}"
        )
        return False
    return True


def _reclaim_shared_blob_journal(
    directory: Path, *, retained_names: frozenset[str] = frozenset()
) -> tuple[str, ...]:
    unresolved: list[str] = []
    if not directory.is_dir():
        return ()
    for marker in directory.iterdir():
        name = _journal_segment_name(directory, marker.name)
        if name in retained_names or not _release_shared_blob(
            encode_uid(name, 0, _RAW_ENCODING), directory
        ):
            unresolved.append(name)
    return tuple(unresolved)


def _remove_namespace_directory(namespace: str) -> None:
    if sys.platform == "linux":
        try:
            _namespace_directory(namespace).rmdir()
        except FileNotFoundError:
            pass


def reclaim_shared_blob_journals(root: Path) -> tuple[str, ...]:
    """Reclaim a stopped owner's allocation domains, retaining failed releases."""
    if not root.exists():
        return ()
    unresolved: list[str] = []
    for directory in root.iterdir():
        owner = _stop_domain_producers(directory)
        retained = _reclaim_shared_blob_journal(directory)
        unresolved.extend(retained)
        if not retained:
            _remove_namespace_directory(directory.name)
            directory.rmdir()
            _finish_domain_retirement(directory, owner)
    return tuple(unresolved)


def _write_encoded_shared_blob(
    data: bytes | memoryview,
    encoding: str,
    *,
    namespace: str,
    journal_directory: Path | None = None,
    owner: SharedBlobStore | None = None,
) -> str:
    _validate_namespace(namespace)
    if journal_directory is not None and journal_directory.name != namespace:
        raise ValueError("SharedBlobStore journal namespace mismatch")
    allocation = secrets.token_hex(3)
    name = f"{namespace}_{allocation}"
    uid = encode_uid(name, len(data), encoding)
    marker = None if journal_directory is None else journal_directory / allocation
    if marker is not None:
        os.close(_REAL_OS_OPEN(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666))
    if owner is not None:
        owner.track(uid)
    try:
        shared_memory = create_shared_memory(
            name=name, size=max(len(data), 1), namespace=namespace
        )
    except FileExistsError:
        if marker is not None:
            marker.unlink()
        if owner is not None:
            owner._forget(uid)
        raise
    try:
        buffer = shared_memory.buf
        if buffer is None:
            raise RuntimeError("SharedMemory buffer is None after creation")
        buffer[: len(data)] = data
    except BaseException:
        _release_shared_blob(uid, journal_directory)
        raise
    finally:
        shared_memory.close()
    return uid


def shared_blob_journal_directory(patch: Mapping[str, object]) -> Path | None:
    value = patch.get("shared_blob_journal_directory")
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError("Shared-memory allocation journal must be an absolute path")
    directory = Path(value)
    if not directory.is_absolute():
        raise ValueError("Shared-memory allocation journal must be an absolute path")
    return directory


def write_raw_shm(
    data: bytes | memoryview, *, namespace: str, journal_directory: Path | None = None
) -> str:
    """Copy ``data`` into one segment of exactly its size, read back as bytes."""
    return _write_encoded_shared_blob(
        data, _RAW_ENCODING, namespace=namespace, journal_directory=journal_directory
    )


def write_python_value_shm(
    value: object, *, namespace: str, journal_directory: Path | None = None
) -> str:
    return _write_encoded_shared_blob(
        value.payload if isinstance(value, PythonValueGraph) else dump_namespace(value),
        "cloudpickle",
        namespace=namespace,
        journal_directory=journal_directory,
    )


def _raise_if_on_event_loop_thread(*, context: str) -> None:
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RuntimeError(
        "SharedBlobStore blocking attach retry attempted on event-loop thread; "
        f"context={context!r} running_loop={running_loop!r} "
        "required_execution='anyio.to_thread.run_sync'"
    )


def _open_existing_shared_memory(
    uid: str, *, namespace: str
) -> SharedMemory | _FileSharedMemory:
    shm_name, _, _ = decode_uid(uid)
    last_error: BlockingIOError | None = None
    for attempt in range(1, _SHM_OPEN_RETRY_COUNT + 1):
        try:
            return open_shared_memory(name=shm_name, namespace=namespace)
        except BlockingIOError as exc:
            if exc.errno != errno.EAGAIN:
                raise
            last_error = exc
            if attempt == _SHM_OPEN_RETRY_COUNT:
                break
            _raise_if_on_event_loop_thread(context="shared-memory attach retry")
            time.sleep(_SHM_OPEN_RETRY_DELAY_S)
    raise RuntimeError(
        "SharedBlobStore attach exhausted retries: "
        f"uid={uid!r} attempts={_SHM_OPEN_RETRY_COUNT} errno={errno.EAGAIN}"
    ) from last_error


@contextlib.contextmanager
def shm_view(uid: str, *, namespace: str) -> Iterator[tuple[memoryview, str]]:
    """Keep one attached shared-memory view alive during blob decoding."""
    _, size, encoding = _validate_uid_namespace(uid, namespace)
    shared_memory = _open_existing_shared_memory(uid, namespace=namespace)
    view: memoryview | None = None
    try:
        if shared_memory.buf is None:
            raise RuntimeError(
                f"SharedBlobStore opened a segment without a buffer; uid={uid!r}"
            )
        if size > shared_memory.size:
            raise ValueError(
                "SharedBlobStore transfer exceeds its shared-memory segment"
            )
        view = shared_memory.buf[:size]
        yield view, encoding
    finally:
        if view is not None:
            view.release()
        shared_memory.close()


def read_shm(
    uid: str,
    *,
    namespace: str,
) -> BlobValue:
    """Attach and decode a blob inside the receiving execution subprocess."""
    with shm_view(uid, namespace=namespace) as (view, encoding):
        return decode(view, encoding)


class SharedBlobStore:
    def __init__(
        self, *, namespace: str | None = None, journal_directory: Path | None = None
    ) -> None:
        if journal_directory is not None:
            if namespace is not None and namespace != journal_directory.name:
                raise ValueError("SharedBlobStore journal namespace mismatch")
            namespace = journal_directory.name
        self.namespace = secrets.token_urlsafe(16) if namespace is None else namespace
        _validate_namespace(self.namespace)
        self._records: dict[str, BlobRecord] = {}
        self._prepared = False
        self._journal_directory = journal_directory
        self._domain = _allocation_domain(journal_directory)

    def prepare(self) -> None:
        """Acquire the private Linux directory before its strict mount is built."""
        if not self._prepared:
            _prepare_namespace_directory(self.namespace)
            self._prepared = True

    @property
    def journal_directory(self) -> Path | None:
        return self._journal_directory

    def _forget(self, uid: str) -> None:
        self._records.pop(uid, None)

    @contextlib.contextmanager
    def _producing(self) -> Iterator[None]:
        with self._domain.lock:
            if self._domain.retired:
                raise RuntimeError("SharedBlobStore allocation domain is retired")
            self._domain.active_producers += 1
        try:
            yield
        finally:
            with self._domain.lock:
                self._domain.active_producers -= 1

    def retire(self) -> bool:
        """Stop allocation and remove the idle domain after confirmed release."""
        with self._domain.lock:
            if self._domain.retirement_complete:
                return True
            self._domain.retired = True
            if self._domain.active_producers:
                return False
        if self.cleanup():
            return False
        directory = self._journal_directory
        if directory is not None:
            try:
                directory.rmdir()
            except FileNotFoundError:
                pass
            except OSError as error:
                logger.warning(
                    f"[shared_blob_store] retained allocation domain {directory}: {error}"
                )
                return False
            _finish_domain_retirement(directory, self._domain)
        else:
            with self._domain.lock:
                self._domain.retirement_complete = True
        return True

    def track(
        self,
        uid: str,
        *,
        runtime_identity: str | None = None,
        request_id: str | None = None,
        purpose: BlobPurpose = BlobPurpose.SANDBOX_PAYLOAD,
    ) -> None:
        _validate_uid_namespace(uid, self.namespace)
        if self._journal_directory is not None:
            name, _, _ = decode_uid(uid)
            _journal_marker(self._journal_directory, name)
        self._records[uid] = BlobRecord(
            uid=uid,
            owner_runtime_identity=runtime_identity,
            request_id=request_id,
            purpose=purpose,
            created_at=time.time(),
        )

    def put(self, obj: BlobValue) -> str:
        with self._producing():
            data, encoding = encode(obj)
            return self._put_encoded(data, encoding)

    def put_python_value(self, value: object) -> str:
        with self._producing():
            return self._put_encoded(
                value.payload
                if isinstance(value, PythonValueGraph)
                else dump_namespace(value),
                "cloudpickle",
            )

    def put_bytes(self, data: bytes) -> str:
        """Hand ``data`` over as one segment of exactly its size."""
        with self._producing():
            return self._put_encoded(data, _RAW_ENCODING)

    def _put_encoded(self, data: bytes | memoryview, encoding: str) -> str:
        self.prepare()
        with self._domain.lock:
            if self._domain.retired:
                raise RuntimeError("SharedBlobStore allocation domain is retired")
        return _write_encoded_shared_blob(
            data,
            encoding,
            namespace=self.namespace,
            journal_directory=self._journal_directory,
            owner=self,
        )

    def get(self, uid: str) -> BlobValue:
        """Read raw Host input without reconstructing a subprocess value."""
        with shm_view(uid, namespace=self.namespace) as (view, encoding):
            if encoding == _RAW_ENCODING:
                return bytes(view)
            raise ValueError(
                f"Host requires raw shared-memory data; encoding={encoding!r}"
            )

    def consume(
        self,
        uid: str,
        *,
        expected_purpose: BlobPurpose,
        runtime_identity: str,
    ) -> BlobValue:
        self._require_transfer(uid, expected_purpose, runtime_identity)
        try:
            return self.get(uid)
        finally:
            self.delete(uid, runtime_identity=runtime_identity)

    def consume_python_value(
        self,
        uid: str,
        *,
        expected_purpose: BlobPurpose,
        runtime_identity: str,
    ) -> PythonValueGraph:
        """Consume a Python graph as opaque bytes, without reconstructing it."""
        self._require_transfer(uid, expected_purpose, runtime_identity)
        try:
            with shm_view(uid, namespace=self.namespace) as (view, encoding):
                if encoding != "cloudpickle":
                    raise ValueError(
                        f"Python value transfer requires cloudpickle bytes: {encoding!r}"
                    )
                return PythonValueGraph(payload=bytes(view))
        finally:
            self.delete(uid, runtime_identity=runtime_identity)

    def _require_transfer(
        self, uid: str, expected_purpose: BlobPurpose, runtime_identity: str
    ) -> None:
        _validate_uid_namespace(uid, self.namespace)
        record = self._records.get(uid)
        if record is None:
            raise ValueError(
                "SharedBlobStore.consume: shared-memory transfer is not tracked; "
                f"uid={uid!r} runtime_identity={runtime_identity!r} "
                f"expected_purpose={expected_purpose.value!r}"
            )
        if (
            record.owner_runtime_identity != runtime_identity
            or record.purpose is not expected_purpose
        ):
            raise ValueError(
                "SharedBlobStore.consume: shared-memory transfer ownership or "
                "purpose mismatch; "
                f"uid={uid!r} expected_runtime_identity={runtime_identity!r} "
                f"actual_runtime_identity={record.owner_runtime_identity!r} "
                f"expected_purpose={expected_purpose.value!r} "
                f"actual_purpose={record.purpose.value!r}"
            )

    def delete(self, uid: str, runtime_identity: str | None = None) -> None:
        _validate_uid_namespace(uid, self.namespace)
        record = self._records.get(uid)
        if (
            runtime_identity
            and record is not None
            and record.owner_runtime_identity is not None
            and record.owner_runtime_identity != runtime_identity
        ):
            raise ValueError("SharedBlobStore delete ownership mismatch")
        if _release_shared_blob(uid, self._journal_directory):
            self._forget(uid)

    def cleanup(self) -> tuple[str, ...]:
        with self._domain.lock:
            if self._domain.retirement_complete:
                self._records.clear()
                return ()
        for uid in list(self._records):
            self.delete(uid)
        retained = (
            tuple(decode_uid(uid)[0] for uid in self._records)
            if self._journal_directory is None
            else _reclaim_shared_blob_journal(
                self._journal_directory,
                retained_names=frozenset(decode_uid(uid)[0] for uid in self._records),
            )
        )
        if not retained:
            _remove_namespace_directory(self.namespace)
            self._prepared = False
        return retained

    def delete_by_purpose(self, runtime_identity: str, purpose: BlobPurpose) -> None:
        """Release every segment of one runtime and purpose still tracked."""
        for uid, record in list(self._records.items()):
            if (
                record.owner_runtime_identity == runtime_identity
                and record.purpose is purpose
            ):
                self.delete(uid, runtime_identity=runtime_identity)
