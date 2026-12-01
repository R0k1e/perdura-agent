"""Behavior tests for provider-independent media presentation planning."""

from __future__ import annotations

import pytest
from perdura.abi.plugin.media import MediaPresentationKind
from perdura.abi.plugin.media_capabilities import (
    MediaCapability,
    MediaCapabilityRegistry,
)
from perdura.abi.plugin.media_models import (
    MediaInputRef,
    MediaPlanningContext,
)
from perdura.abi.plugin.media_planner import MediaPresentationPlanner


def _source(media_type: str, *, page: int | None = None) -> MediaInputRef:
    return MediaInputRef(
        path="/task/input",
        filename="input",
        media_type=media_type,
        sha256="sha",
        source_path="input",
        page=page,
        page_count=4 if media_type == "application/pdf" else None,
    )


def _planner(*capabilities: MediaCapability) -> MediaPresentationPlanner:
    return MediaPresentationPlanner(MediaCapabilityRegistry(tuple(capabilities)))


def _context() -> MediaPlanningContext:
    return MediaPlanningContext(provider="provider-a", model="model-a")


def test_direct_image_is_selected_when_supported() -> None:
    planner = _planner(
        MediaCapability(
            provider="provider-a",
            model="model-a",
            media_type="image/*",
            supported_presentations=(MediaPresentationKind.DIRECT_IMAGE,),
        )
    )

    plan = planner.plan(_source("image/png"), _context())

    assert plan.kind == MediaPresentationKind.DIRECT_IMAGE
    assert plan.paths == ("/task/input",)
    assert plan.output_media_type == "image/png"


def test_direct_audio_is_selected_when_supported() -> None:
    planner = _planner(
        MediaCapability(
            provider="provider-a",
            model="model-a",
            media_type="audio/*",
            supported_presentations=(MediaPresentationKind.DIRECT_AUDIO,),
        )
    )

    plan = planner.plan(_source("audio/wav"), _context())

    assert plan.kind == MediaPresentationKind.DIRECT_AUDIO
    assert plan.paths == ("/task/input",)


def test_pdf_uses_direct_document_when_provider_supports_it() -> None:
    planner = _planner(
        MediaCapability(
            provider="provider-a",
            model="model-a",
            media_type="application/pdf",
            supported_presentations=(MediaPresentationKind.DIRECT_DOCUMENT,),
        )
    )

    plan = planner.plan(_source("application/pdf"), _context())

    assert plan.kind == MediaPresentationKind.DIRECT_DOCUMENT
    assert plan.paths == ("/task/input",)
    assert plan.pages == (1,)


def test_pdf_falls_back_to_markdown_before_rendered_pages() -> None:
    planner = _planner(
        MediaCapability(
            provider="provider-a",
            model="model-a",
            media_type="application/pdf",
            supported_presentations=(
                MediaPresentationKind.PDF_EXTRACTED_MARKDOWN,
                MediaPresentationKind.PDF_RENDERED_PAGES,
            ),
        )
    )

    plan = planner.plan(_source("application/pdf"), _context())

    assert plan.kind == MediaPresentationKind.PDF_EXTRACTED_MARKDOWN
    assert plan.output_media_type == "text/markdown"


def test_pdf_rendered_pages_respects_selected_page() -> None:
    planner = _planner(
        MediaCapability(
            provider="provider-a",
            model="model-a",
            media_type="application/pdf",
            supported_presentations=(MediaPresentationKind.PDF_RENDERED_PAGES,),
        )
    )

    plan = planner.plan(_source("application/pdf", page=3), _context())

    assert plan.kind == MediaPresentationKind.PDF_RENDERED_PAGES
    assert plan.pages == (3,)
    assert plan.output_media_type == "image/png"


def test_pdf_rendered_pages_respects_budget() -> None:
    planner = _planner(
        MediaCapability(
            provider="provider-a",
            model="model-a",
            media_type="application/pdf",
            supported_presentations=(MediaPresentationKind.PDF_RENDERED_PAGES,),
        )
    )
    context = MediaPlanningContext(
        provider="provider-a",
        model="model-a",
        max_media_items=2,
    )

    plan = planner.plan(_source("application/pdf"), context)

    assert plan.kind == MediaPresentationKind.PDF_RENDERED_PAGES
    assert plan.pages == (1, 2)


def test_video_is_unsupported_when_native_input_is_not_declared() -> None:
    unsupported = _planner()

    unsupported_plan = unsupported.plan(_source("video/mp4"), _context())

    assert unsupported_plan.kind == MediaPresentationKind.UNSUPPORTED


def test_video_uses_direct_video_when_supported() -> None:
    planner = _planner(
        MediaCapability(
            provider="provider-a",
            model="model-a",
            media_type="video/*",
            supported_presentations=(MediaPresentationKind.DIRECT_VIDEO,),
        )
    )

    plan = planner.plan(_source("video/mp4"), _context())

    assert plan.kind == MediaPresentationKind.DIRECT_VIDEO
    assert plan.paths == ("/task/input",)
    assert plan.output_media_type == "video/mp4"


def test_unsupported_media_returns_structured_plan() -> None:
    planner = _planner()

    plan = planner.plan(_source("application/x-custom"), _context())

    assert plan.kind == MediaPresentationKind.UNSUPPORTED
    assert "application/x-custom" in plan.reason


_IMAGE_READING = MediaCapability(
    provider="provider-a",
    model="model-a",
    media_type="image/*",
    supported_presentations=(MediaPresentationKind.DIRECT_IMAGE,),
)


def test_pdf_renders_the_selected_page_when_the_provider_reads_images() -> None:
    planner = _planner(_IMAGE_READING)

    plan = planner.plan(_source("application/pdf", page=3), _context())

    assert plan.kind == MediaPresentationKind.PDF_RENDERED_PAGES
    assert plan.pages == (3,)
    assert plan.output_media_type == "image/png"


def test_pdf_degrades_to_the_selected_pages_text_when_the_provider_reads_no_image() -> (
    None
):
    planner = _planner()

    plan = planner.plan(_source("application/pdf", page=3), _context())

    assert plan.kind == MediaPresentationKind.PDF_EXTRACTED_MARKDOWN
    assert plan.pages == (3,)
    assert plan.output_media_type == "text/markdown"


def test_a_declared_pdf_presentation_wins_over_the_image_derived_one() -> None:
    planner = _planner(
        _IMAGE_READING,
        MediaCapability(
            provider="provider-a",
            model="model-a",
            media_type="application/pdf",
            supported_presentations=(MediaPresentationKind.PDF_EXTRACTED_MARKDOWN,),
        ),
    )

    plan = planner.plan(_source("application/pdf", page=3), _context())

    assert plan.kind == MediaPresentationKind.PDF_EXTRACTED_MARKDOWN
    assert plan.pages == (3,)


def test_direct_document_wins_over_the_image_derived_presentation() -> None:
    planner = _planner(
        _IMAGE_READING,
        MediaCapability(
            provider="provider-a",
            model="model-a",
            media_type="application/pdf",
            supported_presentations=(MediaPresentationKind.DIRECT_DOCUMENT,),
        ),
    )

    plan = planner.plan(_source("application/pdf", page=3), _context())

    assert plan.kind == MediaPresentationKind.DIRECT_DOCUMENT


@pytest.mark.parametrize(
    "kind",
    (
        MediaPresentationKind.DIRECT_DOCUMENT,
        MediaPresentationKind.PDF_EXTRACTED_MARKDOWN,
        MediaPresentationKind.PDF_RENDERED_PAGES,
    ),
)
def test_every_pdf_presentation_carries_exactly_the_requested_page(
    kind: MediaPresentationKind,
) -> None:
    planner = _planner(
        MediaCapability(
            provider="provider-a",
            model="model-a",
            media_type="application/pdf",
            supported_presentations=(kind,),
        )
    )

    plan = planner.plan(_source("application/pdf", page=3), _context())

    assert plan.kind == kind
    assert plan.pages == (3,)


@pytest.mark.parametrize("budget", (None, 2))
def test_an_unpaged_pdf_is_never_the_whole_document(budget: int | None) -> None:
    planner = _planner(
        MediaCapability(
            provider="provider-a",
            model="model-a",
            media_type="application/pdf",
            supported_presentations=(MediaPresentationKind.DIRECT_DOCUMENT,),
        )
    )
    context = MediaPlanningContext(
        provider="provider-a", model="model-a", max_media_items=budget
    )

    plan = planner.plan(_source("application/pdf"), context)

    assert plan.pages == tuple(range(1, (budget or 1) + 1))
