"""Provider-declared media capability contracts.

Media capability is a two-axis transform declaration: what input media types a
provider/model accepts and what output media types it produces. Operations
such as understand/generate/transcribe are derived from the (accepts,
produces) pair, not declared. `MediaPresentationKind` lives here, in the sdk
contract layer, because it is part of what a provider declares
(`input_presentations`) and the kernel media planner consumes it downstream —
dependency direction is kernel -> sdk, never the reverse.
"""

from __future__ import annotations

from enum import StrEnum

from perdura.abi.notice.message_transform import AgentContentBlockKind
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

_MODEL_WILDCARD = "*"
_TEXT_FAMILY = "text/"


class MediaPresentationKind(StrEnum):
    """Provider-independent ways a media input can be presented to a model."""

    DIRECT_IMAGE = "direct_image"
    DIRECT_AUDIO = "direct_audio"
    DIRECT_DOCUMENT = "direct_document"
    PDF_RENDERED_PAGES = "pdf_rendered_pages"
    PDF_EXTRACTED_MARKDOWN = "pdf_extracted_markdown"
    DIRECT_VIDEO = "direct_video"
    UNSUPPORTED = "unsupported"


# The media-type families each declarable presentation can be fed from. A
# family ending in "/" matches any subtype (prefix match); a concrete type
# matches exactly. UNSUPPORTED is a planner-internal outcome, never a
# declarable presentation, so it is absent here.
_PRESENTATION_FAMILIES: dict[MediaPresentationKind, tuple[str, ...]] = {
    MediaPresentationKind.DIRECT_IMAGE: ("image/",),
    MediaPresentationKind.DIRECT_AUDIO: ("audio/",),
    MediaPresentationKind.DIRECT_DOCUMENT: ("application/pdf",),
    MediaPresentationKind.PDF_EXTRACTED_MARKDOWN: ("application/pdf",),
    MediaPresentationKind.PDF_RENDERED_PAGES: ("application/pdf",),
    MediaPresentationKind.DIRECT_VIDEO: ("video/",),
}


def _is_text_media_type(media_type: str) -> bool:
    return _strip_wildcard(media_type).startswith(_TEXT_FAMILY)


def _strip_wildcard(media_type: str) -> str:
    return media_type.removesuffix("*")


def _accept_matches_family(accept: str, family: str) -> bool:
    if family.endswith("/"):
        return _strip_wildcard(accept).startswith(family)
    return accept == family


def _accept_supported_by(accept: str, presentation: MediaPresentationKind) -> bool:
    families = _PRESENTATION_FAMILIES[presentation]
    return any(_accept_matches_family(accept, family) for family in families)


class ProviderMediaCapability(BaseModel):
    """One provider/model media transform declaration.

    A capability maps accepted input media types to produced output media
    types. `input_presentations` names how each non-text input is fed to the
    model; it is meaningless (and forbidden) for a text-only `accepts`.
    """

    model_config = ConfigDict(frozen=True)

    model: str = _MODEL_WILDCARD
    accepts: tuple[str, ...]
    input_presentations: tuple[MediaPresentationKind, ...] = ()
    produces: tuple[str, ...]
    max_items: int | None = None
    max_bytes: int | None = None

    @field_validator("model", "accepts", "produces", mode="before")
    @classmethod
    def _normalize_strings(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, tuple | list):
            return tuple(str(item).strip() for item in value)
        return value

    @model_validator(mode="after")
    def _validate(self) -> ProviderMediaCapability:
        if not self.model:
            raise ValueError("ProviderMediaCapability.model must be non-empty")
        if not self.accepts or any(not item for item in self.accepts):
            raise ValueError(
                "ProviderMediaCapability.accepts must be a non-empty tuple of "
                f"non-empty media types; got accepts={self.accepts!r} "
                f"model={self.model!r}"
            )
        if not self.produces or any(not item for item in self.produces):
            raise ValueError(
                "ProviderMediaCapability.produces must be a non-empty tuple of "
                f"non-empty media types; got produces={self.produces!r} "
                f"model={self.model!r}"
            )
        if MediaPresentationKind.UNSUPPORTED in self.input_presentations:
            raise ValueError(
                "ProviderMediaCapability.input_presentations must not declare "
                f"UNSUPPORTED; model={self.model!r} accepts={self.accepts!r}"
            )
        non_text_accepts = tuple(
            accept for accept in self.accepts if not _is_text_media_type(accept)
        )
        if not non_text_accepts:
            if self.input_presentations:
                raise ValueError(
                    "ProviderMediaCapability.input_presentations must be empty "
                    "for a text-only accepts; "
                    f"got input_presentations={self.input_presentations!r} "
                    f"accepts={self.accepts!r} model={self.model!r}"
                )
            return self
        if not self.input_presentations:
            raise ValueError(
                "ProviderMediaCapability.input_presentations is required when "
                f"accepts contains non-text media types; accepts={self.accepts!r} "
                f"model={self.model!r}"
            )
        for presentation in self.input_presentations:
            if not any(
                _accept_supported_by(accept, presentation)
                for accept in non_text_accepts
            ):
                raise ValueError(
                    "ProviderMediaCapability.input_presentations declares "
                    f"{presentation.value!r}, which no accepted media type "
                    f"supports; accepts={self.accepts!r} model={self.model!r}"
                )
        for accept in non_text_accepts:
            if not any(
                _accept_supported_by(accept, presentation)
                for presentation in self.input_presentations
            ):
                raise ValueError(
                    "ProviderMediaCapability.accepts declares "
                    f"{accept!r}, which no input presentation feeds; "
                    f"input_presentations={self.input_presentations!r} "
                    f"model={self.model!r}"
                )
        return self


class MediaProviderDiagnostic(BaseModel):
    """Structured diagnostic raised when a provider cannot assemble media input.

    The media-boundary error contract every provider input assembler conforms
    to, so all providers fail the same structured way.
    """

    model_config = ConfigDict(frozen=True)

    location: str
    reason: str
    path: str
    expected_media_type: str
    actual_media_type: str
    plan_kind: MediaPresentationKind

    @property
    def message(self) -> str:
        return (
            f"{self.location}: {self.reason} "
            f"path={self.path!r} expected_media_type={self.expected_media_type!r} "
            f"actual_media_type={self.actual_media_type!r} "
            f"plan_kind={self.plan_kind.value!r}"
        )


class MediaBoundaryError(ValueError):
    """Raised when a planned media artifact cannot be assembled for a provider."""

    def __init__(self, diagnostic: MediaProviderDiagnostic) -> None:
        self.diagnostic = diagnostic
        super().__init__(diagnostic.message)


def reject_unhandled_media_ref_blocks(content: object, *, location: str) -> None:
    """Fail loudly when a Provider adapter has not been extended for media.

    A `media_ref` content block (`perdura.abi.notice.message_transform.MediaRefBlock`)
    is the one neutral shape every Provider message content list may carry. An
    adapter that has not been extended to consume it must refuse the request
    through this exact `MediaBoundaryError` path rather than flattening the
    block to opaque text or forwarding it
    unrecognized to a provider SDK. Plain text
    content and every other already-supported block type (e.g. `text`,
    `image_url`) pass through untouched; only `media_ref` is rejected here.
    """

    if not isinstance(content, list | tuple):
        return
    for block in content:
        if (
            not isinstance(block, dict)
            or block.get("type") != AgentContentBlockKind.MEDIA_REF
        ):
            continue
        path = block.get("path")
        media_type = block.get("media_type")
        raise MediaBoundaryError(
            MediaProviderDiagnostic(
                location=location,
                reason=(
                    "provider adapter has not been extended to consume "
                    "media_ref content blocks"
                ),
                path=path if isinstance(path, str) else "",
                expected_media_type=(media_type if isinstance(media_type, str) else ""),
                actual_media_type=(media_type if isinstance(media_type, str) else ""),
                plan_kind=MediaPresentationKind.UNSUPPORTED,
            )
        )


__all__ = [
    "MediaBoundaryError",
    "MediaPresentationKind",
    "MediaProviderDiagnostic",
    "ProviderMediaCapability",
    "reject_unhandled_media_ref_blocks",
]
