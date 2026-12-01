from __future__ import annotations

from perdura.primitive.identities import CapabilityToken
from pydantic import BaseModel, ConfigDict


class DashboardBridgeSpecView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    bridge_version: str
    context_port: str
    ports: tuple[str, ...]
    token: CapabilityToken
    own_page: bool = False


__all__ = [
    "DashboardBridgeSpecView",
]
