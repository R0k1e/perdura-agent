"""One account-usage failure as a result a Dashboard can show.

A provider's usage endpoint is shared with the person's own client, so a
refusal is expected, not exceptional. The raw HTTP error stays in the log; the
result carries a stable code and, for a rate limit, the provider's own wait.
"""

from __future__ import annotations

import email.utils
from datetime import UTC, datetime

import httpx
from loguru import logger
from perdura.abi.plugin.provider import AccountUsageErrorCode, AccountUsageFetchResult

_RATE_LIMITED_MESSAGE = "Account usage is rate limited by the provider."
_UNAVAILABLE_MESSAGE = "Account usage is temporarily unavailable."


def _retry_after_seconds(response: httpx.Response) -> float | None:
    raw = response.headers.get("retry-after")
    if raw is None:
        return None
    text = raw.strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        moment = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - datetime.now(UTC)).total_seconds())


def account_usage_failure(provider: str, exc: Exception) -> AccountUsageFetchResult:
    """Map a failed usage read to a short result; keep the detail in the log."""
    # A RuntimeError here is a message this package wrote for the person
    # (for example, that a login is needed), so it is shown as written.
    if isinstance(exc, RuntimeError):
        return AccountUsageFetchResult(error=str(exc))
    logger.warning(
        "[account-usage] provider={} read failed: {}: {}",
        provider,
        type(exc).__name__,
        exc,
    )
    if (
        isinstance(exc, httpx.HTTPStatusError)
        and exc.response.status_code == httpx.codes.TOO_MANY_REQUESTS
    ):
        return AccountUsageFetchResult(
            error=_RATE_LIMITED_MESSAGE,
            error_code=AccountUsageErrorCode.RATE_LIMITED,
            retry_after_seconds=_retry_after_seconds(exc.response),
        )
    return AccountUsageFetchResult(
        error=_UNAVAILABLE_MESSAGE, error_code=AccountUsageErrorCode.UNAVAILABLE
    )
