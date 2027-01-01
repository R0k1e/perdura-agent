"""Variable memory accounting for the live task-session execution namespace.

Memory estimates are best-effort diagnostics for the hard-limit failed Step.
They run inside the sandbox process against live Python objects; the
kernel never estimates variable sizes from repr/projection metadata.
"""

from __future__ import annotations

import inspect
import sys
import types
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from perdura.abi.execution.namespace import VariableMemoryItem

# Unit 2d externalize nudge (thin-session doctrine): a single resident
# variable at or above this size gets an inline "[Variables]" guidance nudge
# steering the agent to externalize it (write to workdir / a data-plane sink,
# hold a handle/path via 2f) instead of keeping the bulk data resident. This
# is independent of the hard total-namespace VariableMemoryReport guard
# above — it fires per-variable, on the live observation render, regardless of
# total namespace pressure.
OVERSIZED_RESIDENT_VARIABLE_BYTES = 1_000_000


def is_oversized_resident_variable(estimated_bytes: int) -> bool:
    """Whether one variable is large enough to earn the externalize nudge.

    Stated once so the Agent's own render, the sandbox's accounting reason and
    the Dashboard's Job-scope mark cannot disagree about where the line is.
    """
    return estimated_bytes >= OVERSIZED_RESIDENT_VARIABLE_BYTES


# Bounded best-effort scan applied on every observation render (unlike the
# dirty-tracked full VariableMemoryReport accounting): small enough that a
# per-step scan of the whole namespace stays cheap, and specialized fast
# paths (`_specialized_size`) resolve bulk-shaped values (ndarray/DataFrame)
# in O(1) without recursing into their contents.
_OVERSIZED_SCAN_MAX_DEPTH = 4
_OVERSIZED_SCAN_MAX_NODES = 50_000


@runtime_checkable
class _MemorySizeMethod(Protocol):
    def __call__(self) -> object: ...


@runtime_checkable
class _MemoryUsageMethod(Protocol):
    def __call__(self, *, deep: bool = False) -> object: ...


def estimate_render_bytes(value: object) -> int:
    """Best-effort size estimate for the `[Variables]` observation render.

    Reuses `estimate_object_size` with bounds tuned for a per-step full-scan
    (see module docstring) rather than the dirty-tracked accounting used by
    `flush_memory_accounting`.
    """
    size, _reason = estimate_object_size(
        value,
        max_depth=_OVERSIZED_SCAN_MAX_DEPTH,
        max_nodes=_OVERSIZED_SCAN_MAX_NODES,
    )
    return size


@dataclass(frozen=True)
class VariableMemoryReport:
    total_bytes: int
    top_items: tuple[VariableMemoryItem, ...]
    hard_exceeded: bool
    message: str


def is_mutable_like(value: object) -> bool:
    """Return True when reads may be followed by in-place mutation."""
    return (
        isinstance(value, dict | list | set | bytearray)
        or _memory_attribute(value, "__setitem__") is not None
    )


def estimate_object_size(
    value: object,
    *,
    max_depth: int,
    max_nodes: int,
) -> tuple[int, str]:
    """Estimate object memory with bounded recursion and object-id deduplication."""
    visited: set[int] = set()
    remaining_nodes = max(max_nodes, 1)

    def _estimate(obj: object, depth: int) -> int:
        nonlocal remaining_nodes
        if remaining_nodes <= 0:
            return 0
        obj_id = id(obj)
        if obj_id in visited:
            return 0
        visited.add(obj_id)
        remaining_nodes -= 1

        specialized = _specialized_size(obj)
        if specialized is not None:
            return specialized

        total = _safe_getsizeof(obj)

        if depth <= 0:
            return total
        if isinstance(obj, Mapping):
            try:
                entries = tuple(obj.items())
            except Exception:
                return total
            for key, item in entries:
                total += _estimate(key, depth - 1)
                total += _estimate(item, depth - 1)
            return total
        if isinstance(obj, list | tuple | set | frozenset):
            try:
                members = tuple(obj)
            except Exception:
                return total
            for item in members:
                total += _estimate(item, depth - 1)
            return total
        return total

    total_bytes = _estimate(value, max_depth)
    reason = "specialized_or_bounded_getsizeof"
    if remaining_nodes <= 0:
        reason = f"{reason};truncated_at_{max_nodes}_nodes"
    return total_bytes, reason


def _specialized_size(value: object) -> int | None:
    if isinstance(value, bytes | bytearray | memoryview):
        return len(value)

    nbytes = _memory_attribute(value, "nbytes")
    if isinstance(nbytes, int):
        return max(nbytes, _safe_getsizeof(value))

    total_buffer_size = _memory_attribute(value, "get_total_buffer_size")
    if isinstance(total_buffer_size, _MemorySizeMethod):
        try:
            size = total_buffer_size()
        except Exception:
            size = None
        if isinstance(size, int):
            return max(size, _safe_getsizeof(value))

    memory_usage = _memory_attribute(value, "memory_usage")
    if isinstance(memory_usage, _MemoryUsageMethod):
        try:
            usage = memory_usage(deep=True)
        except TypeError:
            try:
                usage = memory_usage()
            except Exception:
                usage = None
        except Exception:
            usage = None
        summed = _sum_memory_usage(usage)
        if summed is not None:
            return max(summed, _safe_getsizeof(value))

    return None


def _sum_memory_usage(value: object) -> int | None:
    if isinstance(value, int):
        return value
    sum_method = _memory_attribute(value, "sum")
    if isinstance(sum_method, _MemorySizeMethod):
        try:
            summed = sum_method()
        except Exception:
            return None
        if isinstance(summed, int):
            return summed
        item = _memory_attribute(summed, "item")
        if isinstance(item, _MemorySizeMethod):
            try:
                scalar = item()
            except Exception:
                return None
            if isinstance(scalar, int):
                return scalar
    return None


def _safe_getsizeof(value: object) -> int:
    # sys.getsizeof invokes an Agent-defined __sizeof__ implementation.
    try:
        return sys.getsizeof(value)
    except Exception:
        return object.__sizeof__(value)


def _memory_attribute(value: object, name: str) -> object | None:
    # Attribute access may run an Agent-defined property or __getattr__.
    try:
        return getattr(value, name, None)
    except Exception:
        return None


def should_skip_memory_deep_scan(name: str, value: object) -> bool:
    del name
    if inspect.isfunction(value) or inspect.isclass(value) or inspect.ismodule(value):
        return True
    if isinstance(value, types.ModuleType):
        return True
    return (
        _memory_attribute(value, "_is_handle") is True
        or _memory_attribute(value, "__perdura_module__") is True
    )


def build_memory_report(
    items: Mapping[str, VariableMemoryItem],
    *,
    hard_limit_bytes: int,
    top_n: int,
) -> VariableMemoryReport:
    total = sum(item.bytes_estimate for item in items.values())
    ordered = tuple(
        sorted(items.values(), key=lambda item: (-item.bytes_estimate, item.name))[
            :top_n
        ]
    )
    hard_exceeded = hard_limit_bytes > 0 and total > hard_limit_bytes
    message = _format_memory_message(total, ordered, hard_limit_bytes)
    return VariableMemoryReport(
        total_bytes=total,
        top_items=ordered,
        hard_exceeded=hard_exceeded,
        message=message,
    )


def _format_memory_message(
    total: int,
    top_items: tuple[VariableMemoryItem, ...],
    hard_limit: int,
) -> str:
    lines = [
        "Variable memory guard:",
        f"total={_format_bytes(total)} hard_limit={_format_bytes(hard_limit)}.",
    ]
    if top_items:
        lines.append("Largest variables:")
        lines.extend(
            f"- {item.name} {item.type_name} ~= {_format_bytes(item.bytes_estimate)}"
            for item in top_items
        )
    lines.append(
        "Delete unused variables explicitly with `del name` before continuing."
    )
    return "\n".join(lines)


def _format_bytes(value: int) -> str:
    if value <= 0:
        return "disabled"
    units = ("B", "KB", "MB", "GB", "TB")
    amount = float(value)
    unit = units[0]
    for unit in units:
        if amount < 1024.0 or unit == units[-1]:
            break
        amount /= 1024.0
    if unit == "B":
        return f"{int(amount)}B"
    return f"{amount:.1f}{unit}"
