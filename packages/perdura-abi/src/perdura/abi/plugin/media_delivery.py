"""What a provider request did with its media, and what earlier requests settled.

A provider adapter reports on its completion which media items it sent and
which it had to withhold because the provider rejected the request that
carried them. The report is committed with the Step. Before a later request the
runtime folds the retained reports into one `MediaHistory` and hands it to the
adapter, so an item a provider refused is not offered again and one it accepted
keeps being sent (decision
a-rejected-image-does-not-rewrite-a-stated-capability).
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Self

from perdura.abi.plugin.media import MediaPresentationKind
from pydantic import BaseModel, ConfigDict, Field, model_validator

MEDIA_HISTORY_KEY = "media_history"


class MediaItemPresentation(BaseModel):
    """One media item, by the hash of its bytes, in one presentation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sha256: str = Field(min_length=1)
    kind: MediaPresentationKind


class MediaRejection(BaseModel):
    """A provider's own rejection of a request: its status and its words."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: int | None = None
    # The provider's message, verbatim up to the adapter's stated bound.
    message: str = Field(min_length=1)
    code: str | None = None
    type: str | None = None
    param: str | None = None


class MediaDeliveryReport(BaseModel):
    """What one accepted request sent as media and what it withheld."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # The model the request was made for: a refusal is one model's.
    model: str = Field(min_length=1)
    sent: tuple[MediaItemPresentation, ...] = ()
    # Each item withheld from the accepted request, with the presentation the
    # rejected request had carried it in.
    refused: tuple[MediaItemPresentation, ...] = ()
    rejection: MediaRejection | None = None

    @model_validator(mode="after")
    def _a_refusal_states_its_rejection(self) -> Self:
        if bool(self.refused) != (self.rejection is not None):
            raise ValueError(
                "MediaDeliveryReport: refused items and a rejection are stated "
                f"together; refused={len(self.refused)} "
                f"rejection={self.rejection is not None}"
            )
        return self


class MediaRefusal(BaseModel):
    """One presentation of an item a provider refused, and with what."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: MediaPresentationKind
    rejection: MediaRejection
    # The sha256 of every item the same rejection withdrew, this one included.
    withdrawn_with: tuple[str, ...] = ()


class MediaItemHistory(BaseModel):
    """What earlier requests to one model settled for one item's bytes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sha256: str = Field(min_length=1)
    # How many showings of these bytes, counted from the oldest in the request,
    # this history covers. A showing made after the last report is new.
    showings: int = Field(ge=1)
    proven: tuple[MediaPresentationKind, ...] = ()
    refused: tuple[MediaRefusal, ...] = ()


class MediaHistory(BaseModel):
    """What earlier requests of one Task to one model settled, per item."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    items: tuple[MediaItemHistory, ...] = ()


def take_media_history(
    request_kwargs: MutableMapping[str, object],
) -> MediaHistory | None:
    """Remove one request's media history from its neutral carrier.

    Removing rather than reading keeps the value out of a request body and out
    of a provider SDK's keyword arguments. `None` means the caller named none.
    """

    raw_history = request_kwargs.pop(MEDIA_HISTORY_KEY, None)
    if raw_history is None:
        return None
    if not isinstance(raw_history, MediaHistory):
        raise ValueError(
            f"{MEDIA_HISTORY_KEY} must be a MediaHistory; "
            f"actual={type(raw_history).__name__}"
        )
    return raw_history


__all__ = [
    "MEDIA_HISTORY_KEY",
    "MediaDeliveryReport",
    "MediaHistory",
    "MediaItemHistory",
    "MediaItemPresentation",
    "MediaRefusal",
    "MediaRejection",
    "take_media_history",
]
