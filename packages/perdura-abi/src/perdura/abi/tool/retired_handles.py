"""Retired Handle type aliases decoded into their current Handle classes."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from perdura.abi.json import JsonValue

RETIRED_CHANNEL_HANDLE_TYPES: Mapping[str, Mapping[str, JsonValue]] = MappingProxyType(
    {
        "ChannelReplyHandle": MappingProxyType({}),
        "UserChannelHandle": MappingProxyType({"person_present": True}),
        "UserChannelReplyHandle": MappingProxyType({"person_present": True}),
    }
)
"""Earlier channel Handle type names stored data may still carry.

Each decodes as a ``ChannelHandle`` with the capability flags its old type
stood for; the reply anchor was already part of the stored identity.
"""

__all__ = ["RETIRED_CHANNEL_HANDLE_TYPES"]
