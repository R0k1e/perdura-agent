from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.app.plugin_host.product_assembly import ProductAssemblyKind


@dataclass(frozen=True)
class ProductAssemblyRegistrySources:
    memory_providers: Mapping[str, MemoryRuntime]


@dataclass(frozen=True)
class ProductAssemblyRegistration:
    registry_entries: Callable[
        [ProductAssemblyRegistrySources],
        Mapping[str, MemoryRuntime],
    ]
    surfaces_enabled: Callable[[object], bool]


def _memory_registry_entries(
    sources: ProductAssemblyRegistrySources,
) -> Mapping[str, MemoryRuntime]:
    return sources.memory_providers


def _memory_surfaces_enabled(surfaces: object) -> bool:
    enabled = getattr(surfaces, "memory", False)
    return bool(enabled)


_PRODUCT_ASSEMBLY_REGISTRATIONS: Mapping[
    ProductAssemblyKind,
    ProductAssemblyRegistration,
] = {
    ProductAssemblyKind.MEMORY: ProductAssemblyRegistration(
        registry_entries=_memory_registry_entries,
        surfaces_enabled=_memory_surfaces_enabled,
    ),
}


def _registration(kind: ProductAssemblyKind) -> ProductAssemblyRegistration:
    registration = _PRODUCT_ASSEMBLY_REGISTRATIONS.get(kind)
    if registration is not None:
        return registration
    raise ValueError(
        f"product_assembly_runtime: unsupported product assembly kind={kind.value!r}"
    )


def product_assembly_registry_entries(
    *,
    kind: ProductAssemblyKind,
    memory_providers: Mapping[str, MemoryRuntime],
) -> Mapping[str, MemoryRuntime]:
    return _registration(kind).registry_entries(
        ProductAssemblyRegistrySources(memory_providers=memory_providers)
    )


def product_assembly_surfaces_enabled(
    *,
    kind: ProductAssemblyKind,
    surfaces: object,
) -> bool:
    return _registration(kind).surfaces_enabled(surfaces)


__all__ = [
    "ProductAssemblyRegistration",
    "ProductAssemblyRegistrySources",
    "product_assembly_registry_entries",
    "product_assembly_surfaces_enabled",
]
