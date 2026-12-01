"""Projection of provider-declared media capabilities into the lookup registry."""

from __future__ import annotations

from perdura.abi.plugin.media import (
    MediaPresentationKind,
    ProviderMediaCapability,
)
from perdura.abi.plugin.media_capabilities import MediaCapabilityRegistry


def _registry_with_media(
    provider_name: str,
    media: tuple[ProviderMediaCapability, ...],
) -> MediaCapabilityRegistry:
    return MediaCapabilityRegistry.from_capabilities(provider_name, media)


def test_projection_exposes_declared_input_presentations() -> None:
    registry = _registry_with_media(
        "openai-codex",
        (
            ProviderMediaCapability(
                accepts=("image/*",),
                input_presentations=(MediaPresentationKind.DIRECT_IMAGE,),
                produces=("text/plain",),
            ),
            ProviderMediaCapability(
                accepts=("application/pdf",),
                input_presentations=(
                    MediaPresentationKind.PDF_EXTRACTED_MARKDOWN,
                    MediaPresentationKind.PDF_RENDERED_PAGES,
                ),
                produces=("text/plain",),
            ),
        ),
    )

    image_matches = registry.lookup(
        provider="openai-codex", model="gpt-5", media_type="image/png"
    )
    pdf_matches = registry.lookup(
        provider="openai-codex", model="gpt-5", media_type="application/pdf"
    )

    assert any(
        MediaPresentationKind.DIRECT_IMAGE in match.supported_presentations
        for match in image_matches
    )
    assert any(
        MediaPresentationKind.PDF_RENDERED_PAGES in match.supported_presentations
        for match in pdf_matches
    )


def test_projection_uses_canonical_provider_name() -> None:
    registry = _registry_with_media(
        "openai-codex",
        (
            ProviderMediaCapability(
                accepts=("image/*",),
                input_presentations=(MediaPresentationKind.DIRECT_IMAGE,),
                produces=("text/plain",),
            ),
        ),
    )

    assert (
        registry.lookup(
            provider="codex-responses", model="gpt-5", media_type="image/png"
        )
        == ()
    )
    assert (
        registry.lookup(provider="openai-codex", model="gpt-5", media_type="image/png")
        != ()
    )


def test_generation_only_capability_is_not_projected_as_input() -> None:
    registry = _registry_with_media(
        "image-gen",
        (
            ProviderMediaCapability(
                accepts=("text/plain",),
                produces=("image/png",),
            ),
        ),
    )

    assert (
        registry.lookup(provider="image-gen", model="*", media_type="text/plain") == ()
    )
