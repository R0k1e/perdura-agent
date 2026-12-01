"""A failed model request, as the Dashboard states it to a person."""

from __future__ import annotations

from typing import Annotated

from perdura.abi.plugin.provider import ProviderErrorCategory, ProviderErrorCode
from perdura.abi.plugin.provider_stream_liveness import ProviderStreamWait
from pydantic import BaseModel, ConfigDict, Field


class DashboardModelFailureView(BaseModel):
    """The typed failure the reason is chosen by, and the upstream's own words.

    `code` decides the sentence a person reads, in their language. `upstream`
    is what the provider answered, masked by its adapter, kept as detail. The
    rest is the technical detail a person can act on or report: the category,
    the exception type and its masked message, the HTTP status, the reply
    shape that was rejected, how long the request ran and how many provider
    calls it made.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: ProviderErrorCode
    attempts: Annotated[int, Field(ge=1)] | None = None
    upstream: str | None = None
    category: ProviderErrorCategory | None = None
    cause_type: str | None = None
    cause: str | None = None
    status: int | None = None
    response_shape: str | None = None
    elapsed_ms: Annotated[float, Field(ge=0)] | None = None
    calls: Annotated[int, Field(ge=1)] | None = None
    # The address a connection test called, masked; a recorded run does not carry it.
    request_url: str | None = None
    # For a connection test that timed out on a streamed reply: which wait
    # expired, the first chunk or a later one, and the limit it was given.
    timeout_wait: ProviderStreamWait | None = None
    timeout_seconds: Annotated[float, Field(ge=0)] | None = None


__all__ = ["DashboardModelFailureView"]
