"""The media the Codex provider accepts, readable without loading its service.

The single authority for Codex media planning: the provider declaration
attaches it to `ProviderCapability.media_capabilities`, and the media input
assembler plans against it.
"""

from __future__ import annotations

from perdura.abi.plugin.media import MediaPresentationKind, ProviderMediaCapability

CODEX_MEDIA_CAPABILITIES: tuple[ProviderMediaCapability, ...] = (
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
)


__all__ = ["CODEX_MEDIA_CAPABILITIES"]
