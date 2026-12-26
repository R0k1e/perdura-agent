"""Persisted namespaces from v0.1.4 decode classes moved by lightweight splits."""

from __future__ import annotations

import pickle
import struct
from dataclasses import replace

import pytest
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.operation_names import OperationOperation
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.data_plane_observation import (
    AgentDataPlaneBufferOverLimitOmission,
    AgentDataPlaneFunction,
    AgentDataPlaneHandleOperation,
    AgentDataPlaneUnserializableOmission,
    AgentDataPlaneVariable,
    CheckpointOmissionKind,
)
from perdura.abi.plugin.capability import FilesystemObjectExtent, PermissionLevel
from perdura.abi.tool.handle_status import HandleIdentityKind
from perdura.kernel.execution.namespace_generation import (
    dump_namespace,
    load_namespace,
)
from perdura.kernel.execution.namespace_value_graph import (
    NameEncodings,
    ValueGraphEncoding,
    complete_value_graph,
    encode_names,
    load_value_graph,
)
from perdura.primitive.identities import StepId

_NEW_TO_OLD_MODULE = {
    b"perdura.abi.plugin.capability": b"perdura.abi.plugin.permission",
    b"perdura.abi.tool.handle_status": b"perdura.abi.tool.handle_ready",
    b"perdura.abi.execution.context_operation_names": (
        b"perdura.abi.execution.context_operations"
    ),
    b"perdura.abi.execution.operation_names": (
        b"perdura.abi.execution.run_owned_operations"
    ),
    b"perdura.abi.notice.data_plane_observation": b"perdura.abi.notice.agent_context",
}


def _rewrite_pickle_module_names(payload: bytes) -> bytes:
    """Rewrite current module names in protocol-5 pickle bytes to pre-split names."""

    if payload.startswith(b"\x80\x05\x95"):
        header = payload[:3]
        body = payload[11:]
    else:
        header = b""
        body = payload
    rewritten = body
    for current, old in _NEW_TO_OLD_MODULE.items():
        current_frame = bytes([pickle.SHORT_BINUNICODE[0], len(current)]) + current
        old_frame = bytes([pickle.SHORT_BINUNICODE[0], len(old)]) + old
        rewritten = rewritten.replace(current_frame, old_frame)
    if header:
        return header + struct.pack("<Q", len(rewritten)) + rewritten
    return rewritten


def _sample_items() -> dict[str, object]:
    return {
        "perm": PermissionLevel.READ,
        "extent": FilesystemObjectExtent.DIRECTORY,
        "kind": HandleIdentityKind.CODE,
        "ctx_op": ContextHostOperation.HISTORY,
        "op_op": OperationOperation.RESULT_READ,
        "omission_kind": CheckpointOmissionKind.UNSERIALIZABLE,
        "dp_fn": AgentDataPlaneFunction(
            public_path="f",
            signature="def f()",
            documentation_summary="",
            is_coroutine=False,
            created_step_id=StepId("s1"),
            last_modified_step_id=StepId("s1"),
        ),
        "dp_op": AgentDataPlaneHandleOperation(
            outcome=OperationOutcome.SUCCEEDED, elapsed_seconds=1
        ),
        "dp_var": AgentDataPlaneVariable(
            public_path="v",
            value_type="int",
            bounded_value_excerpt="1",
            estimated_bytes=28,
        ),
        "dp_unserializable": AgentDataPlaneUnserializableOmission(
            kind=CheckpointOmissionKind.UNSERIALIZABLE, error="cannot pickle"
        ),
        "dp_over": AgentDataPlaneBufferOverLimitOmission(
            kind=CheckpointOmissionKind.BUFFER_OVER_OBJECT_LIMIT,
            buffer_bytes=10,
            limit_bytes=5,
        ),
    }


def test_load_namespace_and_value_graph_decode_pre_split_class_paths() -> None:
    """Values pickled under pre-split module paths restore to live classes."""

    items = _sample_items()

    # 1. load_namespace with pre-split module references
    raw_old = _rewrite_pickle_module_names(dump_namespace(items))
    for old_mod in _NEW_TO_OLD_MODULE.values():
        assert old_mod in raw_old
    for new_mod in _NEW_TO_OLD_MODULE:
        assert new_mod not in raw_old
    decoded_raw = load_namespace(raw_old)
    assert isinstance(decoded_raw, dict)

    # 2. load_value_graph with pre-split module references inside part streams
    encodings = encode_names(
        items, current_namespace={}, object_limit_bytes=None, record_sharing=True
    )
    rewritten_encodings = NameEncodings(
        encoded={
            name: replace(
                entry, stream=_rewrite_pickle_module_names(entry.stream), memo={}
            )
            for name, entry in encodings.encoded.items()
        },
        reaching_handles=encodings.reaching_handles,
        omitted=encodings.omitted,
    )
    dumped = complete_value_graph(
        items,
        rewritten_encodings,
        ValueGraphEncoding(current_namespace={}, nested_handle_paths={}),
        object_limit_bytes=None,
    )
    combined_graph_bytes = dumped.skeleton + b"".join(
        bytes(buf.view) for buf in dumped.buffers
    )
    for old_mod in _NEW_TO_OLD_MODULE.values():
        assert old_mod in combined_graph_bytes
    for new_mod in _NEW_TO_OLD_MODULE:
        assert new_mod not in combined_graph_bytes
    decoded_graph = load_value_graph(
        dumped.skeleton,
        buffers=[bytearray(buf.view) for buf in dumped.buffers],
        current_namespace={},
        restored_handles={},
    ).items

    for restored in (decoded_raw, decoded_graph):
        assert restored["perm"] is PermissionLevel.READ
        assert restored["extent"] is FilesystemObjectExtent.DIRECTORY
        assert restored["kind"] is HandleIdentityKind.CODE
        assert restored["ctx_op"] is ContextHostOperation.HISTORY
        assert restored["op_op"] is OperationOperation.RESULT_READ
        assert restored["omission_kind"] is CheckpointOmissionKind.UNSERIALIZABLE
        assert isinstance(restored["dp_fn"], AgentDataPlaneFunction)
        assert isinstance(restored["dp_op"], AgentDataPlaneHandleOperation)
        assert isinstance(restored["dp_var"], AgentDataPlaneVariable)
        assert isinstance(
            restored["dp_unserializable"], AgentDataPlaneUnserializableOmission
        )
        assert isinstance(restored["dp_over"], AgentDataPlaneBufferOverLimitOmission)


def test_load_value_graph_omits_unreadable_part_and_keeps_other_variables() -> None:
    """Failing parts are reported together by observed name without dropping others."""

    items: dict[str, object] = {
        "keep_int": 42,
        "keep_str": "still-here",
        "gone_var": PermissionLevel.READ,
        "gone_other": HandleIdentityKind.CODE,
    }
    encodings = encode_names(
        items, current_namespace={}, object_limit_bytes=None, record_sharing=True
    )
    broken_first = encodings.encoded["gone_var"].stream.replace(
        b"PermissionLevel",
        b"GoneLegacyClass",
    )
    broken_second = encodings.encoded["gone_other"].stream.replace(
        b"HandleIdentityKind",
        b"GoneOtherClassName",
    )
    rewritten_encodings = NameEncodings(
        encoded={
            **encodings.encoded,
            "gone_var": replace(
                encodings.encoded["gone_var"], stream=broken_first, memo={}
            ),
            "gone_other": replace(
                encodings.encoded["gone_other"], stream=broken_second, memo={}
            ),
        },
        reaching_handles=encodings.reaching_handles,
        omitted=encodings.omitted,
    )
    dumped = complete_value_graph(
        items,
        rewritten_encodings,
        ValueGraphEncoding(current_namespace={}, nested_handle_paths={}),
        object_limit_bytes=None,
    )

    loaded = load_value_graph(
        dumped.skeleton,
        buffers=[bytearray(buf.view) for buf in dumped.buffers],
        current_namespace={},
        restored_handles={},
        expected_names=frozenset(items),
    )
    assert loaded.items == {"keep_int": 42, "keep_str": "still-here"}
    assert set(loaded.unreadable) == {"gone_var", "gone_other"}
    for name in ("gone_var", "gone_other"):
        reason = loaded.unreadable[name]
        assert "GoneLegacyClass" in reason
        assert "GoneOtherClassName" in reason
        assert "/Users/" not in reason

    # If a part fails and no expected name is missing, the failure still raises.
    with pytest.raises(AttributeError, match="Gone"):
        load_value_graph(
            dumped.skeleton,
            buffers=[bytearray(buf.view) for buf in dumped.buffers],
            current_namespace={},
            restored_handles={},
            expected_names=frozenset({"keep_int", "keep_str"}),
        )


def test_load_value_graph_omits_part_whose_setstate_raises() -> None:
    """A part whose Agent-defined __setstate__ raises is named and skipped."""

    class _ExplodingOnRestore:
        def __init__(self, value: int) -> None:
            self.value = value

        def __getstate__(self) -> dict[str, int]:
            return {"value": self.value}

        def __setstate__(self, state: dict[str, int]) -> None:
            raise RuntimeError(f"broken state for {state['value']}")

    items: dict[str, object] = {
        "keep_int": 99,
        "bad_obj": _ExplodingOnRestore(7),
    }
    encodings = encode_names(
        items, current_namespace={}, object_limit_bytes=None, record_sharing=True
    )
    dumped = complete_value_graph(
        items,
        encodings,
        ValueGraphEncoding(current_namespace={}, nested_handle_paths={}),
        object_limit_bytes=None,
    )

    loaded = load_value_graph(
        dumped.skeleton,
        buffers=[bytearray(buf.view) for buf in dumped.buffers],
        current_namespace={},
        restored_handles={},
        expected_names=frozenset(items),
    )
    assert loaded.items == {"keep_int": 99}
    assert set(loaded.unreadable) == {"bad_obj"}
    assert "broken state for 7" in loaded.unreadable["bad_obj"]


def test_load_value_graph_refuses_truncated_stream() -> None:
    """A truncated skeleton or part stream refuses the whole generation."""

    items: dict[str, object] = {"keep_int": 42, "keep_str": "still-here"}
    encodings = encode_names(
        items, current_namespace={}, object_limit_bytes=None, record_sharing=True
    )
    dumped = complete_value_graph(
        items,
        encodings,
        ValueGraphEncoding(current_namespace={}, nested_handle_paths={}),
        object_limit_bytes=None,
    )

    with pytest.raises((EOFError, pickle.UnpicklingError)):
        load_value_graph(
            dumped.skeleton[: len(dumped.skeleton) // 2],
            buffers=[bytearray(buf.view) for buf in dumped.buffers],
            current_namespace={},
            restored_handles={},
            expected_names=frozenset(items),
        )

    truncated_part = NameEncodings(
        encoded={
            **encodings.encoded,
            "keep_str": replace(
                encodings.encoded["keep_str"],
                stream=encodings.encoded["keep_str"].stream[:-5],
                memo={},
            ),
        },
        reaching_handles=encodings.reaching_handles,
        omitted=encodings.omitted,
    )
    dumped_with_truncated_part = complete_value_graph(
        items,
        truncated_part,
        ValueGraphEncoding(current_namespace={}, nested_handle_paths={}),
        object_limit_bytes=None,
    )
    with pytest.raises((EOFError, pickle.UnpicklingError)):
        load_value_graph(
            dumped_with_truncated_part.skeleton,
            buffers=[bytearray(buf.view) for buf in dumped_with_truncated_part.buffers],
            current_namespace={},
            restored_handles={},
            expected_names=frozenset(items),
        )
