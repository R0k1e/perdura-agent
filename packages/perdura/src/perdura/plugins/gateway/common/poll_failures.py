"""Diagnostics for one consecutive provider ingress failure streak."""

from __future__ import annotations

import re
from datetime import UTC, datetime

import httpx
from loguru import logger
from perdura.abi.plugin.delivery import DeliveryErrorCategory, ProviderDeliveryError

_URL = re.compile(r"""[a-z][a-z0-9+.-]*://[^\s'"<>]+""", re.IGNORECASE)
_WARNING_THRESHOLD = 3


def is_permanent_poll_failure(error: Exception) -> bool:
    if isinstance(error, ProviderDeliveryError):
        return error.failure.category in {
            DeliveryErrorCategory.AUTHENTICATION,
            DeliveryErrorCategory.POLICY,
            DeliveryErrorCategory.VALIDATION,
            DeliveryErrorCategory.UNSUPPORTED_CAPABILITY,
        }
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        return 400 <= status < 500 and status not in {408, 429}
    return False


class PollFailureStreak:
    def __init__(
        self, platform: str, *, secret: str, source: str | None = None
    ) -> None:
        self._platform = platform
        self._secret = secret
        self._source = source
        self._count = 0
        self._since: str | None = None
        self._warned = False

    def _fields(self) -> dict[str, str | int | None]:
        return {
            "platform": self._platform,
            "source": self._source,
            "failure_count": self._count,
            "failing_since": self._since,
        }

    def failed(
        self, error: Exception, *, retry_in: float | None, permanent: bool = False
    ) -> None:
        self._count += 1
        if self._since is None:
            self._since = datetime.now(UTC).isoformat()
        warn = permanent or self._count >= _WARNING_THRESHOLD
        if self._warned or (self._count > 1 and not warn):
            return
        self._warned = warn
        error_type = type(error).__qualname__
        detail = _URL.sub("<url>", str(error)).strip()
        if self._secret:
            detail = detail.replace(self._secret, "<secret>")
        logger.bind(
            **self._fields(),
            poll_event="failure",
            error_type=error_type,
            error_message=detail,
            retry_in_seconds=retry_in,
            permanent=permanent,
        ).log(
            "WARNING" if warn else "INFO",
            "[{}] polling failed: {}{} (failure count {}, since {})",
            self._platform,
            error_type,
            f": {detail}" if detail else "",
            self._count,
            self._since,
        )

    def recovered(self) -> None:
        if self._since is None:
            return
        logger.bind(**self._fields(), poll_event="recovery").info(
            "[{}] polling recovered after {} failures since {}",
            self._platform,
            self._count,
            self._since,
        )
        self._count = 0
        self._since = None
        self._warned = False
