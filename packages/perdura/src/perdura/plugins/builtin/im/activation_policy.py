"""Canonical verification policy for configured IM profile activation."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

_OUTBOUND_VERIFICATION_UNSUPPORTED: frozenset[str] = frozenset()


class IMVerificationPolicy(BaseModel):
    """Immutable verification policy for one IM provider."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    platform: str = Field(min_length=1)
    outbound_supported: bool


def im_verification_policy(platform: str) -> IMVerificationPolicy:
    """Resolve the single activation verification policy for one platform."""
    normalized_platform = platform.strip()
    if not normalized_platform:
        raise ValueError("im_verification_policy: platform must be non-empty")
    return IMVerificationPolicy(
        platform=normalized_platform,
        outbound_supported=(
            normalized_platform not in _OUTBOUND_VERIFICATION_UNSUPPORTED
        ),
    )


__all__ = [
    "IMVerificationPolicy",
    "im_verification_policy",
]
