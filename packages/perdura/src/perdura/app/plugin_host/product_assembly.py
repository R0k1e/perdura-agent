from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum


class ProductAssemblyKind(StrEnum):
    MEMORY = "memory"


@dataclass(frozen=True)
class ProductAssemblyRegistration:
    registry_entries: Mapping[str, object]
    surfaces_enabled: bool


def product_assembly_registry_entries(
    *,
    kind: ProductAssemblyKind,
    memory_providers: Mapping[str, object],
) -> Mapping[str, object]:
    registration = _product_assembly_registration(
        kind=kind,
        memory_providers=memory_providers,
        surfaces=object(),
    )
    return registration.registry_entries


def product_assembly_surfaces_enabled(
    *,
    kind: ProductAssemblyKind,
    surfaces: object,
) -> bool:
    registration = _product_assembly_registration(
        kind=kind,
        memory_providers={},
        surfaces=surfaces,
    )
    return registration.surfaces_enabled


def _product_assembly_registration(
    *,
    kind: ProductAssemblyKind,
    memory_providers: Mapping[str, object],
    surfaces: object,
) -> ProductAssemblyRegistration:
    registrations: dict[ProductAssemblyKind, ProductAssemblyRegistration] = {
        ProductAssemblyKind.MEMORY: ProductAssemblyRegistration(
            registry_entries=memory_providers,
            surfaces_enabled=bool(getattr(surfaces, "memory", False)),
        )
    }
    registration = registrations.get(kind)
    if registration is not None:
        return registration
    raise ValueError(
        f"product_assembly_runtime: unsupported product assembly kind={kind.value!r}"
    )


__all__ = [
    "ProductAssemblyKind",
    "ProductAssemblyRegistration",
    "product_assembly_registry_entries",
    "product_assembly_surfaces_enabled",
]
