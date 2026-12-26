"""A saved value graph with a part that cannot be read keeps its other names."""

from __future__ import annotations

import pickle
from dataclasses import replace

import pytest
from perdura.abi.plugin.permission import PermissionLevel
from perdura.abi.tool.handle_ready import HandleIdentityKind
from perdura.kernel.execution.namespace_value_graph import (
    NameEncodings,
    ValueGraphEncoding,
    complete_value_graph,
    encode_names,
    load_value_graph,
)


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
