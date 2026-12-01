"""Declared handle-class registry adapter for the Handle contract read port."""

from __future__ import annotations

from perdura.abi.tool.specification import HandleSpec
from perdura.kernel.execution.handle_registry import (
    HandleClassRegistry,
    handle_spec_for_class,
)


class DeclaredHandleContracts:
    """Resolve observations against their frozen configuration's Handle classes."""

    def __init__(self, handle_classes: HandleClassRegistry) -> None:
        self._handle_classes = handle_classes

    def declared_handle_contracts(
        self,
        handle_types: frozenset[str],
    ) -> tuple[HandleSpec, ...]:
        return tuple(
            handle_spec_for_class(self._handle_classes.resolve(handle_type))
            for handle_type in sorted(handle_types)
            if self._handle_classes.is_declared(handle_type)
        )


__all__ = ["DeclaredHandleContracts"]
