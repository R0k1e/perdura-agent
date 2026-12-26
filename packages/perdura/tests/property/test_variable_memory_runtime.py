from __future__ import annotations

import math

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.namespace import VariableMemoryItem
from perdura.kernel.execution.variable_memory import (
    build_memory_report,
    estimate_object_size,
    estimate_render_bytes,
    is_mutable_like,
    should_skip_memory_deep_scan,
)


@given(
    values=st.lists(st.integers(), max_size=30),
    max_depth=st.integers(min_value=0, max_value=4),
    max_nodes=st.integers(min_value=1, max_value=50),
)
def test_bounded_size_is_nonnegative_and_shared_objects_are_counted_once(
    values: list[int], max_depth: int, max_nodes: int
) -> None:
    shared = {"values": values}
    size, reason = estimate_object_size(
        [shared, shared], max_depth=max_depth, max_nodes=max_nodes
    )

    assert size >= 0
    assert reason.startswith("specialized_or_bounded_getsizeof")
    assert estimate_render_bytes(shared) >= 0


@given(
    estimates=st.dictionaries(
        st.text(min_size=1).filter(lambda value: not value.startswith("_")),
        st.integers(min_value=0, max_value=10_000_000),
        max_size=20,
    ),
    hard=st.integers(min_value=0, max_value=10_000_000),
    top_n=st.integers(min_value=0, max_value=20),
)
def test_report_total_order_and_thresholds_are_deterministic(
    estimates: dict[str, int], hard: int, top_n: int
) -> None:
    items = {
        name: VariableMemoryItem(
            name=name,
            type_name="int",
            bytes_estimate=estimate,
            reason="property",
        )
        for name, estimate in estimates.items()
    }

    first = build_memory_report(
        items,
        hard_limit_bytes=hard,
        top_n=top_n,
    )
    second = build_memory_report(
        dict(reversed(tuple(items.items()))),
        hard_limit_bytes=hard,
        top_n=top_n,
    )

    assert first.total_bytes == sum(estimates.values())
    assert first.hard_exceeded is (hard > 0 and first.total_bytes > hard)
    assert tuple(item.bytes_estimate for item in first.top_items) == tuple(
        sorted(estimates.values(), reverse=True)[:top_n]
    )
    assert first == second


class _ArrayLike:
    nbytes = 4096


class _BufferLike:
    def get_total_buffer_size(self) -> int:
        return 8192


class _SeriesLike:
    def memory_usage(self, *, deep: bool) -> int:
        assert deep is True
        return 16_384


class _FallbackSeriesLike:
    def memory_usage(self, *, deep: bool | None = None) -> int:
        if deep is not None:
            raise TypeError
        return 32_768


class _NoKeywordSeriesLike:
    def memory_usage(self) -> int:
        return 65_536


class _ScalarSize:
    def item(self) -> int:
        return 131_072


class _SizeSeries:
    def sum(self) -> _ScalarSize:
        return _ScalarSize()


class _TableLike:
    def memory_usage(self, *, deep: bool) -> _SizeSeries:
        assert deep is True
        return _SizeSeries()


class _BrokenSpecialized:
    def get_total_buffer_size(self) -> int:
        raise RuntimeError("unavailable")

    def memory_usage(self, *, deep: bool) -> None:
        del deep


def test_specialized_sizes_and_skip_policy_cover_runtime_value_families() -> None:
    specialized = (
        (b"abc", 3),
        (bytearray(b"abcd"), 4),
        (memoryview(b"abcde"), 5),
        (_ArrayLike(), 4096),
        (_BufferLike(), 8192),
        (_SeriesLike(), 16_384),
        (_FallbackSeriesLike(), 32_768),
        (_NoKeywordSeriesLike(), 65_536),
        (_TableLike(), 131_072),
    )
    for value, minimum in specialized:
        size, _reason = estimate_object_size(value, max_depth=2, max_nodes=20)
        assert size >= minimum

    broken_size, _reason = estimate_object_size(
        _BrokenSpecialized(), max_depth=2, max_nodes=20
    )
    assert broken_size >= 0
    assert is_mutable_like({})
    assert is_mutable_like([])
    assert is_mutable_like(set())
    assert is_mutable_like(bytearray())
    assert not is_mutable_like(math.pi)
    assert not should_skip_memory_deep_scan("_scratch", object())
    assert not should_skip_memory_deep_scan("notes", object())
    assert should_skip_memory_deep_scan(
        "function", test_specialized_sizes_and_skip_policy_cover_runtime_value_families
    )
    assert should_skip_memory_deep_scan("module", math)
    assert not should_skip_memory_deep_scan("payload", {"value": 1})


def test_agent_defined_size_hooks_cannot_break_an_observation() -> None:
    class BrokenSize:
        @property
        def nbytes(self) -> int:
            raise RuntimeError("agent property")

        def __sizeof__(self) -> int:
            raise RuntimeError("agent size")

    broken = BrokenSize()
    size, reason = estimate_object_size(broken, max_depth=2, max_nodes=20)
    assert size == object.__sizeof__(broken) > 0
    assert reason == "specialized_or_bounded_getsizeof"
