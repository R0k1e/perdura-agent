"""Dashboard multiplex subscription and disposable transport frames."""

from __future__ import annotations

from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator


class DashboardEventSubscription(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    url: str = Field(min_length=1)
    after_cursor: str = ""

    @model_validator(mode="after")
    def relative_resource(self) -> DashboardEventSubscription:
        resource = urlsplit(self.url)
        if (
            resource.scheme
            or resource.netloc
            or resource.fragment
            or not resource.path.startswith("/ui-api/v1/")
        ):
            raise ValueError(
                "An event subscription must address a Dashboard resource on this Host"
            )
        return self


class DashboardEventSubscriptions(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    subscriptions: tuple[DashboardEventSubscription, ...] = Field(min_length=1)


class DashboardEventTransportFrame(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    url: str
    frame: str | None = None
    status: int = 200
    ended: bool = False
