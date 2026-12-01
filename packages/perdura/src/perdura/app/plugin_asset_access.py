"""Application capability port for Bridge-owned Plugin assets."""

from pathlib import Path
from typing import Protocol

from perdura.app.application_boundary import BoundaryError
from perdura.contracts.dashboard.plugins import PluginAssetContent
from perdura.primitive.identities import CapabilityToken
from returns.result import Result


class PluginAssetGrantAuthority(Protocol):
    def issue(self, *, plugin_name: str) -> CapabilityToken: ...

    def verify(
        self,
        *,
        plugin_name: str,
        token: CapabilityToken,
    ) -> bool: ...

    def resolve(self, token: CapabilityToken) -> str | None: ...


class PluginAssetReader(Protocol):
    def __call__(
        self, root: Path, file_path: str
    ) -> Result[PluginAssetContent, BoundaryError]: ...


__all__ = ["PluginAssetGrantAuthority", "PluginAssetReader"]
