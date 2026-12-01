from __future__ import annotations

from collections.abc import ItemsView, KeysView, ValuesView
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class VariableMemoryItem:
    """Best-effort per-variable memory estimate for the live task namespace."""

    name: str
    type_name: str
    bytes_estimate: int
    reason: str


class ITaskExecutionNamespace(Protocol):
    """Live task-execution namespace contract crossing the sandbox boundary.

    Set on the sandbox context (``ISandboxCtx.namespace_ref``) after the
    bootstrap builds the namespace, so task-visible runtime state can be
    mutated in place.
    """

    _var_step: dict[str, int]
    _var_memory: dict[str, VariableMemoryItem]
    _memory_dirty: set[str]
    _kernel_ns: dict[str, Any]

    def __getitem__(self, key: str) -> object: ...
    def __contains__(self, key: object) -> bool: ...
    def __setitem__(self, key: str, value: object) -> None: ...
    def __delitem__(self, key: str) -> None: ...
    def __iter__(self) -> object: ...
    def keys(self) -> KeysView[str]: ...
    def items(self) -> ItemsView[str, object]: ...
    def values(self) -> ValuesView[object]: ...
    def durable_items(self) -> dict[str, object]: ...
    def reset_from(self) -> None: ...
