"""Plugin package ABI validation."""

from __future__ import annotations

from perdura.abi import __abi__ as ABI_VERSION
from perdura.abi.plugin.manifest import PluginManifest

_MIN_SUPPORTED_ABI = 1


class PluginAbiError(ValueError):
    """Raised when a package declares an unsupported runtime ABI."""


def enforce_abi_compatibility(manifest: PluginManifest, *, origin: str) -> None:
    """Refuse a plugin whose declared ABI is outside the supported range.

    Enforced before any package code registers.
    """
    if manifest.abi < _MIN_SUPPORTED_ABI or manifest.abi > ABI_VERSION:
        raise PluginAbiError(
            "enforce_abi_compatibility: plugin "
            f"{manifest.name!r} declares abi={manifest.abi} outside the supported "
            f"range [{_MIN_SUPPORTED_ABI}, {ABI_VERSION}] (abi.__abi__={ABI_VERSION}); "
            f"origin={origin!r}"
        )


__all__ = [
    "PluginAbiError",
    "enforce_abi_compatibility",
]
