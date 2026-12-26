"""A value graph is a skeleton of parts plus their out-of-band buffers.

The one namespace pickler keeps every contiguous buffer of at least one page
out of the stream, encodes names that share an object as one part, omits the
top-level names that reach a buffer over the object limit or cannot be
pickled, and a load given those buffers gives back what was dumped.
"""

from __future__ import annotations

import mmap
from collections import defaultdict
from hashlib import sha256

import numpy as np
import pandas as pd
import pytest
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationCancelled,
    OperationFailed,
    OperationFailure,
    OperationOutcomeUnknown,
    OperationTimedOut,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.notice.data_plane_observation import (
    AgentDataPlaneBufferOverLimitOmission,
    AgentDataPlaneUnserializableOmission,
    CheckpointOmissionKind,
)
from perdura.kernel.execution.namespace_value_graph import (
    ValueGraphDump,
    ValueGraphEncoding,
    complete_value_graph,
    encode_names,
    load_value_graph,
)


class _Unpicklable:
    def __reduce__(self) -> tuple[object, ...]:
        raise TypeError("this value refuses to be pickled")


_NAMESPACE = object()


def _encoding() -> ValueGraphEncoding:
    return ValueGraphEncoding(current_namespace=_NAMESPACE, nested_handle_paths={})


def dump_value_graph(
    items: dict[str, object],
    encoding: ValueGraphEncoding,
    *,
    object_limit_bytes: int | None = None,
) -> ValueGraphDump:
    return complete_value_graph(
        items,
        encode_names(
            items,
            current_namespace=encoding.current_namespace,
            object_limit_bytes=object_limit_bytes,
            record_sharing=True,
        ),
        encoding,
        object_limit_bytes=object_limit_bytes,
    )


def _load(dumped: ValueGraphDump) -> dict[str, object]:
    return load_value_graph(
        dumped.skeleton,
        buffers=[bytearray(buffer.view) for buffer in dumped.buffers],
        current_namespace=_NAMESPACE,
        restored_handles={},
    ).items


def test_buffers_of_a_page_or_more_leave_the_stream_and_come_back() -> None:
    frames = [np.full((256, 256), float(index)) for index in range(4)]
    tiny = np.arange(2, dtype=np.int8)
    read_only = np.arange(4096.0)
    read_only.flags.writeable = False
    cycle: list[object] = [frames]
    cycle.append(cycle)
    series = pd.Series(np.arange(4096.0))
    items: dict[str, object] = {
        "frames": frames,
        "first": frames[0],
        "tiny": tiny,
        "read_only": read_only,
        "cycle": cycle,
        "series": series,
        "by_key": defaultdict(list, {"k": [frames[1]]}),
    }

    dumped = dump_value_graph(items, _encoding())

    assert all(buffer.view.nbytes >= mmap.PAGESIZE for buffer in dumped.buffers)
    assert tiny.nbytes < mmap.PAGESIZE
    assert {buffer.public_path for buffer in dumped.buffers} <= set(items)
    assert sum(buffer.view.nbytes for buffer in dumped.buffers) >= sum(
        frame.nbytes for frame in frames
    )
    assert dumped.omitted == {}

    restored = _load(dumped)
    restored_frames = restored["frames"]
    assert isinstance(restored_frames, list)
    assert restored["first"] is restored_frames[0]
    restored_cycle = restored["cycle"]
    assert isinstance(restored_cycle, list)
    assert restored_cycle[1] is restored_cycle
    assert restored_cycle[0] is restored_frames
    restored_by_key = restored["by_key"]
    assert type(restored_by_key) is defaultdict
    assert restored_by_key["k"][0] is restored_frames[1]
    for original, copy in zip(frames, restored_frames, strict=True):
        assert np.array_equal(original, copy)
    restored_read_only = restored["read_only"]
    assert isinstance(restored_read_only, np.ndarray)
    assert not restored_read_only.flags.writeable
    first = restored_frames[0]
    assert isinstance(first, np.ndarray)
    assert first.flags.writeable
    first[0, 0] = -1.0
    assert restored_frames[1][0, 0] == 1.0
    restored_series = restored["series"]
    assert isinstance(restored_series, pd.Series)
    assert restored_series.equals(series)
    restored_tiny = restored["tiny"]
    assert isinstance(restored_tiny, np.ndarray)
    assert np.array_equal(restored_tiny, tiny)


def test_a_buffer_over_the_limit_omits_every_name_that_reaches_it() -> None:
    big = np.zeros(1024 * 1024)
    limit = big.nbytes // 2
    items: dict[str, object] = {
        "big": big,
        "alias": [big],
        "holder": {"inner": big},
        "small": np.ones(4096),
        "text": "kept",
    }

    dumped = dump_value_graph(items, _encoding(), object_limit_bytes=limit)

    omission = AgentDataPlaneBufferOverLimitOmission(
        kind=CheckpointOmissionKind.BUFFER_OVER_OBJECT_LIMIT,
        buffer_bytes=big.nbytes,
        limit_bytes=limit,
    )
    assert dumped.omitted == {"big": omission, "alias": omission, "holder": omission}
    restored = _load(dumped)
    assert set(restored) == {"small", "text"}
    assert all(buffer.view.nbytes <= limit for buffer in dumped.buffers)


def test_a_value_that_cannot_be_pickled_omits_only_the_names_that_reach_it() -> None:
    unpicklable = _Unpicklable()
    items: dict[str, object] = {
        "fine": [1, 2],
        "broken": {"x": unpicklable},
        "shared": [unpicklable],
        "after": "kept",
    }

    dumped = dump_value_graph(items, _encoding())

    assert set(dumped.omitted) == {"broken", "shared"}
    assert all(
        isinstance(omission, AgentDataPlaneUnserializableOmission)
        for omission in dumped.omitted.values()
    )
    assert _load(dumped) == {"fine": [1, 2], "after": "kept"}


def test_only_a_part_inside_the_skeleton_has_a_share_of_it() -> None:
    large = 2 * 1024 * 1024
    items: dict[str, object] = {
        "blob": bytearray(large),
        "array": np.zeros(large // 8),
        "word": "short",
    }

    dumped = dump_value_graph(items, _encoding())

    assert "blob" not in dumped.in_band_shares
    assert dumped.in_band_shares["array"] < large // 8
    assert len(dumped.skeleton) >= sum(dumped.in_band_shares.values())
    assert {buffer.public_path for buffer in dumped.buffers} == {"blob", "array"}
    assert _load(dumped)["blob"] == bytearray(large)


def test_a_value_whose_own_encoding_is_over_the_limit_omits_only_its_names() -> None:
    blob = bytearray(1024 * 1024)
    limit = len(blob) // 2
    items: dict[str, object] = {"blob": blob, "alias": [blob], "text": "kept"}

    dumped = dump_value_graph(items, _encoding(), object_limit_bytes=limit)

    assert set(dumped.omitted) == {"blob", "alias"}
    for omission in dumped.omitted.values():
        assert isinstance(omission, AgentDataPlaneBufferOverLimitOmission)
        assert omission.buffer_bytes > limit
        assert omission.limit_bytes == limit
    assert _load(dumped) == {"text": "kept"}


def test_names_sharing_an_object_restore_as_one_and_others_apart() -> None:
    shared = [1, 2]
    cycle: list[object] = []
    cycle.append(cycle)
    items: dict[str, object] = {
        "a": {"x": shared},
        "b": [shared],
        "namespace": _NAMESPACE,
        "cycle": cycle,
        "apart": [1, 2],
    }

    restored = _load(dump_value_graph(items, _encoding()))

    restored_a = restored["a"]
    restored_b = restored["b"]
    assert isinstance(restored_a, dict) and isinstance(restored_b, list)
    assert restored_a["x"] is restored_b[0]
    assert restored["apart"] == [1, 2] and restored["apart"] is not restored_b[0]
    assert restored["namespace"] is _NAMESPACE
    restored_cycle = restored["cycle"]
    assert isinstance(restored_cycle, list) and restored_cycle[0] is restored_cycle


def test_an_unchanged_value_encodes_to_the_same_buffer_and_a_mutated_one_does_not() -> (
    None
):
    rows = [[index] for index in range(4096)]
    items: dict[str, object] = {"rows": rows, "blob": bytes(range(256)) * 64}

    def digests() -> set[str]:
        dumped = dump_value_graph(items, _encoding())
        return {sha256(buffer.view).hexdigest() for buffer in dumped.buffers}

    before = digests()
    assert digests() == before
    rows[-1].append(-1)
    after = digests()
    assert len(after - before) == 1
    assert len(before & after) == 1


def test_an_empty_namespace_dumps_and_loads_empty() -> None:
    dumped = dump_value_graph({}, _encoding(), object_limit_bytes=1)

    assert dumped.buffers == ()
    assert dumped.in_band_shares == {}
    assert _load(dumped) == {}


@pytest.mark.parametrize(
    "failure_type",
    (OperationFailed, OperationCancelled, OperationTimedOut, OperationOutcomeUnknown),
)
def test_an_operation_failure_retains_its_typed_error_across_namespace_restore(
    failure_type: type[OperationFailure],
) -> None:
    error = SyscallError(
        category=SyscallErrorCategory.POLICY,
        code=SyscallErrorCode("object_permission_denied"),
        developer=DeveloperDiagnostic(summary="The requested effect was refused"),
        agent_sentence="The requested effect was refused",
        details={"connect_id": "registered-server", "requirements": ["current-object"]},
    )
    failure = failure_type(error)
    dumped = dump_value_graph({"failure": failure, "same_error": error}, _encoding())
    restored = _load(dumped)
    restored_failure = restored["failure"]
    assert isinstance(restored_failure, failure_type)
    assert restored_failure.error == error
    assert restored_failure.error is restored["same_error"]
    assert restored_failure.args == failure.args
