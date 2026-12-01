"""Provider-independent media presentation planner."""

from __future__ import annotations

from perdura.abi.plugin.media import MediaPresentationKind
from perdura.abi.plugin.media_capabilities import MediaCapabilityRegistry
from perdura.abi.plugin.media_models import (
    MediaInputRef,
    MediaPlanningContext,
    MediaPresentationPlan,
)

# Any image subtype stands for "reads images": declarations are keyed `image/*`.
_IMAGE_PROBE_MEDIA_TYPE = "image/png"


class MediaPresentationPlanner:
    """Select a presentation plan without rendering or provider payload assembly."""

    def __init__(self, capabilities: MediaCapabilityRegistry) -> None:
        self._capabilities = capabilities

    def plan(
        self, source: MediaInputRef, context: MediaPlanningContext
    ) -> MediaPresentationPlan:
        capabilities = self._capabilities.lookup(
            provider=context.provider,
            model=context.model,
            media_type=source.media_type,
        )
        refused = context.refused_presentations
        supported = tuple(
            presentation
            for capability in capabilities
            for presentation in capability.supported_presentations
            if presentation not in refused
        )
        if source.media_type.startswith("image/"):
            return _direct_or_unsupported(
                source,
                supported=supported,
                direct_kind=MediaPresentationKind.DIRECT_IMAGE,
                unsupported_reason="provider does not support direct image input",
            )
        if source.media_type.startswith("audio/"):
            return _direct_or_unsupported(
                source,
                supported=supported,
                direct_kind=MediaPresentationKind.DIRECT_AUDIO,
                unsupported_reason="provider does not support direct audio input",
            )
        if source.media_type == "application/pdf":
            return _plan_pdf(
                source,
                supported=supported,
                reads_images=(
                    MediaPresentationKind.PDF_RENDERED_PAGES not in refused
                    and self._reads_images(context)
                ),
                context=context,
            )
        if source.media_type.startswith("video/"):
            return _plan_video(source, supported=supported)
        return _direct_or_unsupported(
            source,
            supported=supported,
            direct_kind=MediaPresentationKind.DIRECT_DOCUMENT,
            unsupported_reason=f"provider does not support media_type={source.media_type!r}",
        )

    def _reads_images(self, context: MediaPlanningContext) -> bool:
        """Whether the provider and model read an image presented directly."""
        return any(
            MediaPresentationKind.DIRECT_IMAGE in capability.supported_presentations
            for capability in self._capabilities.lookup(
                provider=context.provider,
                model=context.model,
                media_type=_IMAGE_PROBE_MEDIA_TYPE,
            )
        )


def _direct_or_unsupported(
    source: MediaInputRef,
    *,
    supported: tuple[MediaPresentationKind, ...],
    direct_kind: MediaPresentationKind,
    unsupported_reason: str,
) -> MediaPresentationPlan:
    if direct_kind in supported:
        return MediaPresentationPlan(
            kind=direct_kind,
            source=source,
            paths=(source.path,),
            output_media_type=source.media_type,
        )
    return MediaPresentationPlan(
        kind=MediaPresentationKind.UNSUPPORTED,
        source=source,
        reason=unsupported_reason,
    )


def _plan_video(
    source: MediaInputRef,
    *,
    supported: tuple[MediaPresentationKind, ...],
) -> MediaPresentationPlan:
    """Select the provider's declared native video presentation."""
    if MediaPresentationKind.DIRECT_VIDEO in supported:
        return MediaPresentationPlan(
            kind=MediaPresentationKind.DIRECT_VIDEO,
            source=source,
            paths=(source.path,),
            output_media_type=source.media_type,
        )
    return MediaPresentationPlan(
        kind=MediaPresentationKind.UNSUPPORTED,
        source=source,
        reason="provider does not support direct video input",
    )


def _plan_pdf(
    source: MediaInputRef,
    *,
    supported: tuple[MediaPresentationKind, ...],
    reads_images: bool,
    context: MediaPlanningContext,
) -> MediaPresentationPlan:
    """Select a PDF presentation the provider can read; it is never unsupported.

    A presentation the provider declares for PDF is chosen first, in the
    declared order (`DIRECT_DOCUMENT`, `PDF_EXTRACTED_MARKDOWN`,
    `PDF_RENDERED_PAGES`); each carries exactly the selected pages, so a
    requested page is what reaches the model. Otherwise the PDF degrades to what the provider
    reads, without a declaration per PDF: the selected pages rendered as
    images when the provider reads images, else their extracted text, which
    every provider reads. A provider adapter that realizes these through the
    shared renderer is what makes the derived presentations safe to plan.
    """
    if MediaPresentationKind.DIRECT_DOCUMENT in supported:
        return MediaPresentationPlan(
            kind=MediaPresentationKind.DIRECT_DOCUMENT,
            source=source,
            paths=(source.path,),
            pages=_selected_pdf_pages(source, context),
            output_media_type=source.media_type,
        )
    if MediaPresentationKind.PDF_EXTRACTED_MARKDOWN in supported:
        return MediaPresentationPlan(
            kind=MediaPresentationKind.PDF_EXTRACTED_MARKDOWN,
            source=source,
            paths=(source.path,),
            pages=_selected_pdf_pages(source, context),
            output_media_type="text/markdown",
        )
    if MediaPresentationKind.PDF_RENDERED_PAGES in supported or reads_images:
        return MediaPresentationPlan(
            kind=MediaPresentationKind.PDF_RENDERED_PAGES,
            source=source,
            pages=_selected_pdf_pages(source, context),
            output_media_type="image/png",
        )
    return MediaPresentationPlan(
        kind=MediaPresentationKind.PDF_EXTRACTED_MARKDOWN,
        source=source,
        paths=(source.path,),
        pages=_selected_pdf_pages(source, context),
        output_media_type="text/markdown",
    )


def _selected_pdf_pages(
    source: MediaInputRef, context: MediaPlanningContext
) -> tuple[int, ...]:
    """The pages a plan carries: the requested page, else a bounded leading run.

    A reference without a page takes `show`'s documented default, page 1,
    unless the context states a media item budget, which then bounds the run.
    A whole PDF is never an implicit selection.
    """
    if source.page is not None:
        return (source.page,)
    page_count = source.page_count or 1
    max_items = context.max_media_items or 1
    page_limit = max(1, min(page_count, max_items))
    return tuple(range(1, page_limit + 1))


__all__ = ["MediaPresentationPlanner"]
