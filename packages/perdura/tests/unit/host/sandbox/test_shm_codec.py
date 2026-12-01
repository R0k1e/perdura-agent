"""Behavior tests for the sandbox shared-memory blob adapter."""

from __future__ import annotations

import errno
import pickle
import string
import sys
from multiprocessing.shared_memory import SharedMemory
from pathlib import Path

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from perdura.infra.runtime.sandbox.blob_store import (
    BlobPurpose,
    SharedBlobStore,
    create_shared_memory,
    decode,
    decode_uid,
    encode,
    encode_uid,
    open_shared_memory,
    read_shm,
    write_raw_shm,
)


@pytest.mark.parametrize("encoding", ["pickle", "cloudpickle", "unknown"])
def test_host_blob_consumption_refuses_executable_encodings(
    tmp_path: Path, encoding: str
) -> None:
    marker = tmp_path / "executed"

    class Reduction:
        def __reduce__(self):
            return (eval, (f"open({str(marker)!r}, 'w').write('executed')",))

    store = SharedBlobStore()
    store.prepare()
    uid = write_raw_shm(pickle.dumps(Reduction()), namespace=store.namespace)
    store.track(uid)
    name, size, _encoding = decode_uid(uid)
    untrusted_uid = encode_uid(name, size, encoding)
    try:
        if encoding == "unknown":
            rejection = "invalid transfer size or encoding"
            with pytest.raises(ValueError, match=rejection):
                store.track(
                    untrusted_uid,
                    runtime_identity="runtime",
                    purpose=BlobPurpose.NAMESPACE_GENERATION,
                )
        else:
            rejection = "Host requires raw"
            store.track(
                untrusted_uid,
                runtime_identity="runtime",
                purpose=BlobPurpose.NAMESPACE_GENERATION,
            )
        with pytest.raises(ValueError, match=rejection):
            store.consume(
                untrusted_uid,
                expected_purpose=BlobPurpose.NAMESPACE_GENERATION,
                runtime_identity="runtime",
            )
        assert marker.exists() is False
    finally:
        store.cleanup()


class TestUidEncoding:
    def test_shm01_encode_uid_format(self):
        """SHM-01: encode_uid produces '<name>:<size>:<encoding>' string."""
        uid = encode_uid("myshm", 128, "pickle")
        assert uid == "myshm:128:pickle"

    @given(
        name=st.text(min_size=1),
        size=st.integers(min_value=0, max_value=10**9),
        encoding=st.text(
            alphabet=string.ascii_lowercase + string.digits + "_",
            min_size=1,
            max_size=20,
        ),
    )
    @example(name="seg1", size=256, encoding="arrow")
    @example(name="name:with:colons", size=64, encoding="pickle")
    def test_decode_uid_round_trips_names_sizes_and_encodings(
        self, name: str, size: int, encoding: str
    ) -> None:
        assert decode_uid(encode_uid(name, size, encoding)) == (name, size, encoding)

    def test_shm03_decode_uid_invalid_raises(self):
        """SHM-03: decode_uid raises ValueError (icontract precondition) on malformed uid."""
        with pytest.raises(ValueError, match="Invalid"):
            decode_uid("bad_uid_no_colons")


class TestEncodeDecodePickle:
    def test_shm05_encode_returns_bytes_and_encoding(self):
        """SHM-05: encode() returns (bytes, encoding_str) tuple."""
        data, enc = encode({"key": "value"})
        assert isinstance(data, bytes)
        assert enc in ("pickle", "arrow")

    def test_shm06_pickle_round_trip(self):
        """SHM-06: encode+decode is a lossless round-trip for arbitrary objects."""
        obj = {"x": [1, 2, 3], "y": "hello", "z": 3.14}
        data, enc = encode(obj)
        result = decode(data, enc)
        assert result == obj

    def test_shm07_encode_primitive_types(self):
        """SHM-07: Primitives (int, str, list) survive encode/decode."""
        for val in [42, "hello", [1, 2, 3], None]:
            data, enc = encode(val)
            assert decode(data, enc) == val

    def test_shm08_pickle_encoding_used_for_dict(self):
        """SHM-08: Dicts without numpy/pandas use pickle encoding."""
        _, enc = encode({"a": 1})
        assert enc == "pickle"

    def test_shm09_decode_explicit_pickle(self):
        """SHM-09: decode with 'pickle' encoding uses pickle.loads."""
        obj = [1, 2, 3]
        data = pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL)
        result = decode(data, "pickle")
        assert result == obj


class TestSharedBlobStore:
    def test_shm10_put_and_get_string_round_trip(self):
        """SHM-10: put/get round-trips a plain string."""
        store = SharedBlobStore()
        try:
            uid = store.put("hello world")
            assert read_shm(uid, namespace=store.namespace) == "hello world"
        finally:
            store.cleanup()

    def test_shm11_put_and_get_dict_round_trip(self):
        """SHM-11: put/get round-trips a dict."""
        store = SharedBlobStore()
        obj = {"a": 1, "b": [2, 3]}
        try:
            uid = store.put(obj)
            assert read_shm(uid, namespace=store.namespace) == obj
        finally:
            store.cleanup()

    def test_shm12_put_and_get_list_round_trip(self):
        """SHM-12: put/get round-trips a list."""
        store = SharedBlobStore()
        try:
            uid = store.put([1, 2, 3])
            assert read_shm(uid, namespace=store.namespace) == [1, 2, 3]
        finally:
            store.cleanup()

    def test_shm13_uid_added_to_live(self):
        """SHM-13: put() creates a blob that becomes unreadable after delete()."""
        store = SharedBlobStore()
        try:
            uid = store.put("tracked")
            assert read_shm(uid, namespace=store.namespace) == "tracked"
            store.delete(uid)
            with pytest.raises(FileNotFoundError):
                read_shm(uid, namespace=store.namespace)
        finally:
            store.cleanup()

    def test_shm17_delete_removes_from_live(self):
        """SHM-17: delete() makes the blob unreadable."""
        store = SharedBlobStore()
        uid = store.put("delete_me")
        store.delete(uid)
        with pytest.raises(FileNotFoundError):
            read_shm(uid, namespace=store.namespace)

    def test_shm19_cleanup_removes_all_segments(self):
        """SHM-19: cleanup() unlinks all blobs created by the store."""
        store = SharedBlobStore()
        first = store.put("a")
        second = store.put("b")
        store.cleanup()
        with pytest.raises(FileNotFoundError):
            read_shm(first, namespace=store.namespace)
        with pytest.raises(FileNotFoundError):
            read_shm(second, namespace=store.namespace)

    def test_shm20_multiple_puts_independent_segments(self):
        """SHM-20: multiple put() calls produce distinct uids."""
        store = SharedBlobStore()
        try:
            uid1 = store.put("first")
            uid2 = store.put("second")
            assert uid1 != uid2
            assert read_shm(uid1, namespace=store.namespace) == "first"
            assert read_shm(uid2, namespace=store.namespace) == "second"
        finally:
            store.cleanup()


def test_read_shm_retries_transient_eagain(monkeypatch: pytest.MonkeyPatch) -> None:
    store = SharedBlobStore()
    uid = store.put({"payload": "ok"})
    attempts = {"count": 0}

    def _flaky_attach(*, name: str, namespace: str) -> object:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
        return open_shared_memory(name=name, namespace=namespace)

    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.blob_store.open_shared_memory",
        _flaky_attach,
    )

    try:
        assert read_shm(uid, namespace=store.namespace) == {"payload": "ok"}
        assert attempts["count"] == 2
    finally:
        store.cleanup()


def test_read_shm_raises_contextual_error_after_retry_budget_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SharedBlobStore()
    uid = store.put({"payload": "fail"})

    def _always_eagain(*, name: str, namespace: str) -> object:
        del name, namespace
        raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")

    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.blob_store.open_shared_memory",
        _always_eagain,
    )

    try:
        with pytest.raises(
            RuntimeError,
        ):
            read_shm(uid, namespace=store.namespace)
    finally:
        store.cleanup()


# Linux backs a segment with a file mapping in the Task's shm directory, which
# has no multiprocessing resource tracker to disable.
_POSIX_SHARED_MEMORY_ONLY = pytest.mark.skipif(
    sys.platform == "linux",
    reason="Linux segments are file mappings without a resource tracker",
)


@_POSIX_SHARED_MEMORY_ONLY
def test_blob_store_put_disables_resource_tracker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_kwargs: list[dict[str, object]] = []
    real_shared_memory = SharedMemory
    store = SharedBlobStore()

    def _capture_shared_memory(
        name: str | None = None,
        create: bool = False,
        size: int = 0,
        *,
        track: bool = True,
    ) -> SharedMemory:
        create_kwargs.append({"create": create, "size": size, "track": track})
        return real_shared_memory(name=name, create=create, size=size, track=track)

    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.blob_store.SharedMemory",
        _capture_shared_memory,
    )

    try:
        uid = store.put({"payload": "ok"})
        assert read_shm(uid, namespace=store.namespace) == {"payload": "ok"}
        assert create_kwargs[0]["create"] is True
        assert create_kwargs[0]["track"] is False
        assert isinstance(create_kwargs[0]["size"], int)
        assert create_kwargs[0]["size"] > 0
    finally:
        store.cleanup()


@_POSIX_SHARED_MEMORY_ONLY
def test_shm_helpers_disable_resource_tracker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_kwargs: list[dict[str, object]] = []
    open_kwargs: list[dict[str, object]] = []
    real_shared_memory = SharedMemory

    def _capture_shared_memory(
        name: str | None = None,
        create: bool = False,
        size: int = 0,
        *,
        track: bool = True,
    ) -> SharedMemory:
        if create:
            create_kwargs.append({"create": create, "size": size, "track": track})
        else:
            open_kwargs.append({"name": name, "create": create, "track": track})
        return real_shared_memory(name=name, create=create, size=size, track=track)

    monkeypatch.setattr(
        "perdura.infra.runtime.sandbox.blob_store.SharedMemory",
        _capture_shared_memory,
    )

    store = SharedBlobStore()
    store.prepare()
    shm = create_shared_memory(size=4, namespace=store.namespace)
    try:
        attached = open_shared_memory(
            name=shm.name, namespace=shm.name.rsplit("_", 1)[0]
        )
        attached.close()
        assert create_kwargs == [{"create": True, "size": 4, "track": False}]
        assert open_kwargs == [{"name": shm.name, "create": False, "track": False}]
    finally:
        shm.close()
        shm.unlink()
        store.cleanup()


@pytest.mark.parametrize(
    ("label", "build", "encoding"),
    [
        (
            "float64-million",
            lambda numpy: numpy.arange(1_000_000, dtype=numpy.float64).reshape(
                1000, 1000
            ),
            "arrow",
        ),
        (
            "int32-fortran",
            lambda numpy: numpy.asfortranarray(
                numpy.arange(12, dtype=numpy.int32).reshape(3, 4)
            ),
            "arrow",
        ),
        ("zero-dimensional", lambda numpy: numpy.array(7.5), "arrow"),
        ("empty", lambda numpy: numpy.zeros((0, 3), dtype=numpy.uint8), "arrow"),
        (
            "boolean",
            lambda numpy: numpy.array([[True, False, True]], dtype=numpy.bool_),
            "arrow",
        ),
        (
            "object",
            lambda numpy: numpy.array([{"a": 1}, "text", None], dtype=object),
            "pickle",
        ),
    ],
)
def test_an_ndarray_round_trips_through_the_blob_store(
    label: str, build, encoding: str
) -> None:
    """OSW-AN-ARRAY-CROSSES-AS-ONE-COLUMN: SharedBlobStore.put of an ndarray
    reads back equal, with its shape and dtype, at any size."""

    numpy = pytest.importorskip("numpy")
    pytest.importorskip("pyarrow")
    value = build(numpy)
    store = SharedBlobStore()
    try:
        uid = store.put(value)
        restored = read_shm(uid, namespace=store.namespace)
    finally:
        store.cleanup()

    assert decode_uid(uid)[2] == encoding, label
    assert restored.shape == value.shape, label
    assert restored.dtype == value.dtype, label
    assert numpy.array_equal(restored, value), label
