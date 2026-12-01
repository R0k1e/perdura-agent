"""Data plane binder for owner-scoped Plugin registrations."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from perdura.abi.plugin.data_plane_binding import (
    DataPlaneSurfaceBinding,
    OwnedDataPlaneSurfaceBinding,
)

if TYPE_CHECKING:
    from perdura.app.plugin_host.registry import PluginRegistry


@dataclass
class _DataPlaneSurfaceBinder:
    """The sole store of what each owner contributes to the Agent Data Plane.

    Registration order is reading order, across owners and within one owner:
    the host registers its own contributions first, so AGENTS.md and the Memory
    index keep the positions they had when each owned a rendering branch.
    """

    declarations_by_owner: dict[str, list[DataPlaneSurfaceBinding]] = field(
        default_factory=lambda: defaultdict(list)
    )

    def register_data_plane_surface(
        self,
        declaration: DataPlaneSurfaceBinding,
        *,
        owner: str,
    ) -> None:
        if not owner:
            raise ValueError(
                "_DataPlaneSurfaceBinder.register_data_plane_surface: "
                "owner must be non-empty"
            )
        self.declarations_by_owner[owner].append(declaration)

    def declarations(
        self,
        *,
        owners: Collection[str] | None = None,
    ) -> tuple[OwnedDataPlaneSurfaceBinding, ...]:
        owned: list[OwnedDataPlaneSurfaceBinding] = []
        for owner, owner_declarations in self.declarations_by_owner.items():
            if owners is not None and owner not in owners:
                continue
            owned.extend(
                OwnedDataPlaneSurfaceBinding(owner=owner, declaration=declaration)
                for declaration in owner_declarations
            )
        return tuple(owned)

    def count(self) -> int:
        return sum(
            len(declarations) for declarations in self.declarations_by_owner.values()
        )

    def unregister_owner(self, owner: str) -> int:
        owner_declarations = self.declarations_by_owner.pop(owner, ())
        return len(owner_declarations)


def register_data_plane_surface(
    self: PluginRegistry,
    declaration: DataPlaneSurfaceBinding,
    *,
    owner: str,
) -> None:
    if not owner:
        raise ValueError(
            "PluginRegistry.register_data_plane_surface: owner must be non-empty"
        )
    self._data_plane_binder.register_data_plane_surface(
        declaration,
        owner=owner,
    )
    self._data_plane_spec_count += 1


def list_data_plane_surface_declarations(
    self: PluginRegistry,
    owners: Collection[str] | None = None,
) -> tuple[OwnedDataPlaneSurfaceBinding, ...]:
    return self._data_plane_binder.declarations(owners=owners)
