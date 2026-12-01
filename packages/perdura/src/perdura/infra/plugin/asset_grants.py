"""Process-local signed capability authority for system Plugin assets."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass

from perdura.primitive.identities import CapabilityToken


@dataclass(frozen=True)
class SignedPluginAssetGrantAuthority:
    secret: bytes

    @classmethod
    def create(cls) -> SignedPluginAssetGrantAuthority:
        return cls(secret=secrets.token_bytes(32))

    def issue(self, *, plugin_name: str) -> CapabilityToken:
        digest = hmac.new(
            self.secret,
            _grant_payload(plugin_name),
            hashlib.sha256,
        ).digest()
        signature = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        return CapabilityToken(f"{plugin_name}.{signature}")

    def verify(
        self,
        *,
        plugin_name: str,
        token: CapabilityToken,
    ) -> bool:
        expected = self.issue(plugin_name=plugin_name)
        return hmac.compare_digest(expected, token)

    def resolve(self, token: CapabilityToken) -> str | None:
        plugin_name, separator, _signature = str(token).rpartition(".")
        if not separator or not plugin_name:
            return None
        if not self.verify(plugin_name=plugin_name, token=token):
            return None
        return plugin_name


def _grant_payload(plugin_name: str) -> bytes:
    return plugin_name.encode("utf-8")


__all__ = ["SignedPluginAssetGrantAuthority"]
