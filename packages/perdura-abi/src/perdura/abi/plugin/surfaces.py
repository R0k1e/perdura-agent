"""Authoritative public plugin surface model."""

from __future__ import annotations

from enum import StrEnum

from perdura.abi.plugin.manifest import PluginManifest


class PluginSurface(StrEnum):
    """The one Plugin capability vocabulary; its declaration order is reading order.

    A surface list is never sorted by value: `sorted()` over a `StrEnum` yields
    the alphabet, and the alphabet is not this order.
    """

    TOOL = "tool"
    SKILL = "skill"
    MEMORY = "memory"
    DATA_PLANE = "data_plane"
    MESSAGE_GUIDE = "message_guide"
    HOOK = "hook"
    PROVIDER = "provider"
    IM = "im"
    UI = "ui"
    PORT = "port"
    CONFIG = "config"
    FILESYSTEM_PLANE = "filesystem_plane"


type PluginSurfaceSet = frozenset[PluginSurface]

_DECLARATION_INDEX: dict[PluginSurface, int] = {
    surface: index for index, surface in enumerate(PluginSurface)
}


def ordered_plugin_surfaces(surfaces: PluginSurfaceSet) -> tuple[PluginSurface, ...]:
    """Order one surface set by the enum's own declaration order."""

    return tuple(sorted(surfaces, key=_DECLARATION_INDEX.__getitem__))


def plugin_surfaces_from_manifest(
    manifest: PluginManifest,
    registered: PluginSurfaceSet = frozenset(),
) -> PluginSurfaceSet:
    declared = set(registered)
    if manifest.ui is not None:
        declared.add(PluginSurface.UI)
    if manifest.config.required or manifest.config.optional:
        declared.add(PluginSurface.CONFIG)
    if manifest.filesystem:
        declared.add(PluginSurface.FILESYSTEM_PLANE)
    return frozenset(declared)


_RESERVED_SURFACE_CATEGORY_NAMES: tuple[str, ...] = (
    "model",
    "dashboard",
    "strategy",
)

RESERVED_SURFACE_BUCKET_NAMES: frozenset[str] = frozenset(
    {surface.value for surface in PluginSurface} | set(_RESERVED_SURFACE_CATEGORY_NAMES)
)


__all__ = [
    "RESERVED_SURFACE_BUCKET_NAMES",
    "PluginSurface",
    "PluginSurfaceSet",
    "ordered_plugin_surfaces",
    "plugin_surfaces_from_manifest",
]
