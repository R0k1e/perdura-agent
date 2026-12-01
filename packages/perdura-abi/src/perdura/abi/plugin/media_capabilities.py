"""Provider/model media presentation capability registry."""

from __future__ import annotations

from collections.abc import Iterable

from perdura.abi.plugin.media import (
    MediaPresentationKind,
    ProviderMediaCapability,
)
from pydantic import BaseModel, ConfigDict

_MODEL_WILDCARD = "*"
_TEXT_MEDIA_PREFIX = "text/"


class MediaCapability(BaseModel):
    """One provider/model media presentation capability declaration."""

    model_config = ConfigDict(frozen=True)

    provider: str
    model: str
    media_type: str
    supported_presentations: tuple[MediaPresentationKind, ...]
    max_items: int | None = None
    max_bytes: int | None = None

    def matches(self, *, provider: str, model: str, media_type: str) -> bool:
        if self.provider != provider:
            return False
        if self.model not in {model, _MODEL_WILDCARD}:
            return False
        return _media_type_matches(self.media_type, media_type)


class MediaCapabilityRegistry:
    """Read-only capability lookup for media presentation planning."""

    def __init__(self, capabilities: tuple[MediaCapability, ...]) -> None:
        self._capabilities = capabilities

    @classmethod
    def from_capabilities(
        cls,
        provider_name: str,
        capabilities: Iterable[ProviderMediaCapability],
    ) -> MediaCapabilityRegistry:
        """Project one provider's declared media capabilities into a registry.

        Used by a provider's own input assembler, which only needs its own
        declared capabilities under its canonical provider name.
        """
        return cls(_project_capabilities(provider_name, capabilities))

    def lookup(
        self, *, provider: str, model: str, media_type: str
    ) -> tuple[MediaCapability, ...]:
        exact_matches = tuple(
            capability
            for capability in self._capabilities
            if capability.matches(
                provider=provider,
                model=model,
                media_type=media_type,
            )
            and capability.model == model
        )
        if exact_matches:
            return exact_matches
        return tuple(
            capability
            for capability in self._capabilities
            if capability.matches(
                provider=provider,
                model=model,
                media_type=media_type,
            )
        )


def _media_type_matches(pattern: str, media_type: str) -> bool:
    if pattern == media_type:
        return True
    if not pattern.endswith("/*"):
        return False
    prefix = pattern.removesuffix("*")
    return media_type.startswith(prefix)


def _project_capabilities(
    provider_name: str,
    capabilities: Iterable[ProviderMediaCapability],
) -> tuple[MediaCapability, ...]:
    """Turn declared media capabilities into input-lookup rows.

    Only input-understanding declarations are projected: a declaration is an
    input path when it names `input_presentations`. Generation-only
    declarations (text-only accepts, empty presentations) are skipped — they
    are queried through the generation surface, not the input planner. Each
    accepted non-text media type becomes one row under `provider_name`.
    """
    rows: list[MediaCapability] = []
    for media in capabilities:
        if not media.input_presentations:
            continue
        for accept in media.accepts:
            if accept.startswith(_TEXT_MEDIA_PREFIX):
                continue
            rows.append(
                MediaCapability(
                    provider=provider_name,
                    model=media.model,
                    media_type=accept,
                    supported_presentations=media.input_presentations,
                    max_items=media.max_items,
                    max_bytes=media.max_bytes,
                )
            )
    return tuple(rows)


__all__ = [
    "MediaCapability",
    "MediaCapabilityRegistry",
]
