"""Product surfaces accepted by update application use cases."""

from enum import StrEnum


class ProductSurfaceKind(StrEnum):
    WEB_BROWSER = "web-browser"
    DESKTOP_APP = "desktop-app"
    MOBILE_APP = "mobile-app"
    DEMO_STANDALONE = "demo-standalone"
    CLI = "cli"


class ProductUpdateStatus(StrEnum):
    AVAILABLE = "available"
    UP_TO_DATE = "up-to-date"
    UNPUBLISHED = "unpublished"
    UNKNOWN = "unknown"


__all__ = [
    "ProductSurfaceKind",
    "ProductUpdateStatus",
]
