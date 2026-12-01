"""Host-owned signed candidate authority for ephemeral external Plugin discovery.

Mirrors `perdura.infra.plugin.asset_grants.SignedPluginAssetGrantAuthority`: a
process-local HMAC secret signs an opaque bounded-lived token instead of the
Host persisting any candidate state. The `candidate_id` a caller holds IS the
token; nothing about a search result survives in memory between one search
and a later resolve.

The signed payload carries only facts that are already safe to hand back to
whichever caller searched for them: source, kind, name, version, an opaque
`revision` fingerprint, and the canonical content digest when the package
was read at search. It never carries a
Host path, vendor cache root, or credential.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass

from perdura.abi.plugin.external import (
    PluginExternalCandidateId,
    PluginExternalCandidateKind,
    PluginExternalSource,
)
from perdura.primitive.identities import PluginContentDigest, PluginName, PluginVersion

DEFAULT_CANDIDATE_TTL_SECONDS = 300.0


@dataclass(frozen=True)
class SignedExternalPluginCandidateIdentity:
    """The exact fact a signed candidate token asserts about one source item."""

    source: PluginExternalSource
    kind: PluginExternalCandidateKind
    name: PluginName
    version: PluginVersion | None
    revision: str
    content_digest: PluginContentDigest | None


@dataclass(frozen=True)
class SignedExternalPluginCandidateAuthority:
    """Issues and verifies signed, bounded-lived external Plugin candidate ids."""

    secret: bytes
    ttl_seconds: float = DEFAULT_CANDIDATE_TTL_SECONDS

    @classmethod
    def create(
        cls,
        *,
        ttl_seconds: float = DEFAULT_CANDIDATE_TTL_SECONDS,
    ) -> SignedExternalPluginCandidateAuthority:
        return cls(secret=secrets.token_bytes(32), ttl_seconds=ttl_seconds)

    def issue(
        self,
        identity: SignedExternalPluginCandidateIdentity,
        *,
        now: float | None = None,
    ) -> PluginExternalCandidateId:
        issued_at = time.time() if now is None else now
        payload = _encode_payload(identity, expires_at=issued_at + self.ttl_seconds)
        return PluginExternalCandidateId(_pack(payload, self._sign(payload)))

    def verify(
        self,
        candidate_id: PluginExternalCandidateId,
        *,
        now: float | None = None,
    ) -> SignedExternalPluginCandidateIdentity | None:
        parsed = _unpack(str(candidate_id))
        if parsed is None:
            return None
        payload, signature = parsed
        if not hmac.compare_digest(self._sign(payload), signature):
            return None
        decoded = _decode_payload(payload)
        if decoded is None:
            return None
        identity, expires_at = decoded
        checked_at = time.time() if now is None else now
        if expires_at < checked_at:
            return None
        return identity

    def _sign(self, payload: bytes) -> bytes:
        return hmac.new(self.secret, payload, hashlib.sha256).digest()


def _encode_payload(
    identity: SignedExternalPluginCandidateIdentity,
    *,
    expires_at: float,
) -> bytes:
    return json.dumps(
        {
            "source": identity.source.value,
            "kind": identity.kind.value,
            "name": str(identity.name),
            "version": None if identity.version is None else str(identity.version),
            "revision": identity.revision,
            "digest": (
                None
                if identity.content_digest is None
                else str(identity.content_digest)
            ),
            "exp": expires_at,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _decode_payload(
    payload: bytes,
) -> tuple[SignedExternalPluginCandidateIdentity, float] | None:
    try:
        raw = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    try:
        identity = SignedExternalPluginCandidateIdentity(
            source=PluginExternalSource(raw["source"]),
            kind=PluginExternalCandidateKind(raw["kind"]),
            name=PluginName(raw["name"]),
            version=(None if raw["version"] is None else PluginVersion(raw["version"])),
            revision=str(raw["revision"]),
            content_digest=(
                None if raw["digest"] is None else PluginContentDigest(raw["digest"])
            ),
        )
        expires_at = float(raw["exp"])
    except (KeyError, TypeError, ValueError):
        return None
    return identity, expires_at


def _pack(payload: bytes, signature: bytes) -> str:
    return f"{_b64(payload)}.{_b64(signature)}"


def _unpack(token: str) -> tuple[bytes, bytes] | None:
    payload_part, separator, signature_part = token.partition(".")
    if not separator or not payload_part or not signature_part:
        return None
    try:
        return _unb64(payload_part), _unb64(signature_part)
    except ValueError:
        return None


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _unb64(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


__all__ = [
    "DEFAULT_CANDIDATE_TTL_SECONDS",
    "SignedExternalPluginCandidateAuthority",
    "SignedExternalPluginCandidateIdentity",
]
