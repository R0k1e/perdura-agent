"""A saved value graph with a part that cannot be read keeps its other names."""

from __future__ import annotations

import pickle
from dataclasses import replace
from fractions import Fraction
from uuid import UUID

import pytest
from perdura.abi.plugin.permission import PermissionLevel
from perdura.kernel.execution.namespace_generation import dump_namespace
from perdura.kernel.execution.namespace_value_graph import (
    LoadedValueGraph,
    NameEncodings,
    ValueGraphEncoding,
    complete_value_graph,
    encode_names,
    load_value_graph,
)
from pydantic import BaseModel


def test_load_value_graph_omits_unreadable_part_and_keeps_other_variables() -> None:
    """Failing parts are reported together by observed name without dropping others."""

    items: dict[str, object] = {
        "keep_int": 42,
        "keep_str": "still-here",
        "gone_var": Fraction(1, 2),
        "gone_other": UUID(int=1),
    }
    encodings = encode_names(
        items, current_namespace={}, object_limit_bytes=None, record_sharing=True
    )
    broken_first = encodings.encoded["gone_var"].stream.replace(
        b"Fraction",
        b"GoneFrac",
    )
    broken_second = encodings.encoded["gone_other"].stream.replace(
        b"UUID",
        b"GONE",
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
    assert set(loaded.losses.unreadable) == {"gone_var", "gone_other"}
    for name in ("gone_var", "gone_other"):
        reason = loaded.losses.unreadable[name]
        assert "GoneFrac" in reason
        assert "GONE" in reason
        assert "/Users/" not in reason

    # If a part fails and no expected name is missing, the failure still raises.
    with pytest.raises(AttributeError, match=r"GONE|GoneFrac"):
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
    assert set(loaded.losses.unreadable) == {"bad_obj"}
    assert "broken state for 7" in loaded.losses.unreadable["bad_obj"]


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


class _Note(BaseModel):
    text: str
    level: PermissionLevel


def _without_permission_level(stream: bytes) -> bytes:
    assert b"PermissionLevel" in stream
    return stream.replace(b"PermissionLevel", b"GoneLegacyClass")


def test_an_object_of_a_gone_class_keeps_its_place_and_is_told_once() -> None:
    """What holds it goes on, and it is itself again once its class is back."""

    stream = _without_permission_level(
        dump_namespace({"note": _Note(text="Pay", level=PermissionLevel.READ)})
    )

    def loaded(data: bytes) -> LoadedValueGraph:
        return load_value_graph(data, current_namespace={}, restored_handles={})

    first = loaded(stream)
    note = first.items["note"]
    assert isinstance(note, _Note)
    assert note.text == "Pay"
    assert repr(note.level) == "<GoneLegacyClass, not available now>"
    with pytest.raises(AttributeError, match="GoneLegacyClass is not available now"):
        _ = note.level.value
    assert set(first.losses.missing_parts) == {"GoneLegacyClass"}
    assert first.losses.unreadable == {}

    saved = dump_namespace(dict(first.items))
    second = loaded(saved)
    assert "GoneLegacyClass" in repr(second.items["note"])
    assert second.losses.missing_parts == {}

    back = loaded(saved.replace(b"GoneLegacyClass", b"PermissionLevel"))
    assert back.items["note"] == _Note(text="Pay", level=PermissionLevel.READ)
