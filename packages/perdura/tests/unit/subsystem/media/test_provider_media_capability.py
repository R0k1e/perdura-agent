"""Contract tests for the two-axis provider media capability declaration."""

from __future__ import annotations

import pytest
from perdura.abi.plugin.media import (
    MediaPresentationKind,
    ProviderMediaCapability,
)


def test_image_input_capability_is_valid() -> None:
    capability = ProviderMediaCapability(
        accepts=("image/*",),
        input_presentations=(MediaPresentationKind.DIRECT_IMAGE,),
        produces=("text/plain",),
    )
    assert capability.model == "*"
    assert capability.accepts == ("image/*",)


def test_pdf_input_capability_accepts_multiple_presentations() -> None:
    capability = ProviderMediaCapability(
        accepts=("application/pdf",),
        input_presentations=(
            MediaPresentationKind.PDF_EXTRACTED_MARKDOWN,
            MediaPresentationKind.PDF_RENDERED_PAGES,
        ),
        produces=("text/plain",),
    )
    assert MediaPresentationKind.PDF_RENDERED_PAGES in capability.input_presentations


def test_generation_capability_has_no_input_presentations() -> None:
    capability = ProviderMediaCapability(
        accepts=("text/plain",),
        produces=("image/png", "image/webp"),
    )
    assert capability.input_presentations == ()
    assert capability.produces == ("image/png", "image/webp")


def test_empty_accepts_is_rejected() -> None:
    with pytest.raises(ValueError, match="accepts must be a non-empty"):
        ProviderMediaCapability(accepts=(), produces=("text/plain",))


def test_empty_produces_is_rejected() -> None:
    with pytest.raises(ValueError, match="produces must be a non-empty"):
        ProviderMediaCapability(
            accepts=("image/*",),
            input_presentations=(MediaPresentationKind.DIRECT_IMAGE,),
            produces=(),
        )


def test_non_text_input_without_presentations_is_rejected() -> None:
    with pytest.raises(ValueError, match="input_presentations is required"):
        ProviderMediaCapability(accepts=("image/*",), produces=("text/plain",))


def test_text_only_accepts_with_presentations_is_rejected() -> None:
    with pytest.raises(ValueError, match="must be empty for a text-only"):
        ProviderMediaCapability(
            accepts=("text/plain",),
            input_presentations=(MediaPresentationKind.DIRECT_IMAGE,),
            produces=("image/png",),
        )


def test_presentation_not_supported_by_accepts_is_rejected() -> None:
    with pytest.raises(ValueError, match="which no accepted media type supports"):
        ProviderMediaCapability(
            accepts=("image/*",),
            input_presentations=(MediaPresentationKind.DIRECT_VIDEO,),
            produces=("text/plain",),
        )


def test_accept_without_feeding_presentation_is_rejected() -> None:
    with pytest.raises(ValueError, match="which no input presentation feeds"):
        ProviderMediaCapability(
            accepts=("image/*", "audio/*"),
            input_presentations=(MediaPresentationKind.DIRECT_IMAGE,),
            produces=("text/plain",),
        )


def test_unsupported_presentation_is_rejected() -> None:
    with pytest.raises(ValueError, match="must not declare"):
        ProviderMediaCapability(
            accepts=("image/*",),
            input_presentations=(MediaPresentationKind.UNSUPPORTED,),
            produces=("text/plain",),
        )
