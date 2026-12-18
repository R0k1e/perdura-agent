"""Short prefixed object identifiers: a kind prefix plus 12 base32 characters."""

from __future__ import annotations

import base64
import re
import secrets
from collections.abc import Callable
from enum import StrEnum

_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"  # pragma: allowlist secret
_BODY_LENGTH = 12
_SHORT_PATTERN = re.compile(r"^[macwosfer]_[a-z2-7]{12,52}$")
_LEGACY_PATTERN = re.compile(r"^\S+$")


class ObjectKind(StrEnum):
    """Object kinds and the one-letter prefix each carries."""

    MESSAGE = "m"
    WORK_ITEM = "w"
    AGENT = "a"
    CHANNEL = "c"
    OPERATION = "o"
    FILE = "f"
    SUBSCRIPTION = "s"
    CONTEXT_ENTRY = "e"
    CODE_RUN = "r"


def new_object_id(kind: ObjectKind) -> str:
    """Return a fresh random identifier such as ``w_3k9xqa7m2pdt``."""

    body = "".join(secrets.choice(_ALPHABET) for _ in range(_BODY_LENGTH))
    return f"{kind.value}_{body}"


def short_id_from_digest(
    kind: ObjectKind, digest: str, length: int = _BODY_LENGTH
) -> str:
    """Return the kind prefix plus the first ``length`` base32 characters of ``digest``.

    ``digest`` is the object's existing derivation digest (64 lowercase hex
    characters). The same digest always yields the same identifier.
    """

    if length < _BODY_LENGTH:
        raise ValueError(
            f"short_id_from_digest: length must be at least {_BODY_LENGTH}; "
            f"actual={length}"
        )
    try:
        raw = bytes.fromhex(digest)
    except ValueError as error:
        raise ValueError(
            "short_id_from_digest: digest must be hexadecimal text"
        ) from error
    body = base64.b32encode(raw).decode("ascii").rstrip("=").lower()
    if length > len(body):
        raise ValueError(
            "short_id_from_digest: digest is too short for the requested length; "
            f"length={length} available={len(body)}"
        )
    return f"{kind.value}_{body[:length]}"


def resolve_digest_identity(
    kind: ObjectKind,
    digest: str,
    *,
    existing: str | None,
    held_by_other: Callable[[str], bool],
) -> str:
    """Return the identifier the single writer assigns to the intent ``digest``.

    ``existing`` is the identifier already stored for this same intent, found
    by its full digest or operation identity: a retry, including one whose
    object was minted in the long form before the upgrade, resolves to it and
    nothing is minted. Otherwise ``held_by_other`` reports whether a candidate
    identifier is stored for a different intent; such a real collision extends
    deterministically by one more character of the same digest until free.
    """

    if existing is not None:
        return existing
    length = _BODY_LENGTH
    while True:
        candidate = short_id_from_digest(kind, digest, length)
        if not held_by_other(candidate):
            return candidate
        length += 1


def is_short_object_id(value: object, kind: ObjectKind | None = None) -> bool:
    """Return whether ``value`` is a short identifier, of ``kind`` when given."""

    if not isinstance(value, str) or not _SHORT_PATTERN.fullmatch(value):
        return False
    return kind is None or value[0] == kind.value


def is_valid_object_id(value: object) -> bool:
    """Accept both the short form and any identifier stored in the long form."""

    return isinstance(value, str) and bool(_LEGACY_PATTERN.fullmatch(value))


__all__ = [
    "ObjectKind",
    "is_short_object_id",
    "is_valid_object_id",
    "new_object_id",
    "resolve_digest_identity",
    "short_id_from_digest",
]
