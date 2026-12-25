"""The one receive loop of an IM adapter that polls its provider."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing

import httpx
from perdura.abi.plugin.delivery import ProviderDeliveryError
from perdura.abi.plugin.gateway import IMEvent
from perdura.plugins.gateway.common.poll_failures import (
    PollFailureStreak,
    is_permanent_poll_failure,
)
from perdura.primitive.backoff import SOURCE_RETRY_BACKOFF


class PollResponseError(ValueError):
    """A provider's poll response is not the document its protocol states."""


_RETRIED = (
    ProviderDeliveryError,
    httpx.HTTPError,
    json.JSONDecodeError,
    UnicodeDecodeError,
    PollResponseError,
)


class AcceptedPoll:
    """Hand out each polled event and wait until the Host accepted it.

    `poll` makes one request and yields its events. It resumes only once the
    event it yielded was acknowledged, so the cursor it advances afterwards
    never passes work the Host has not accepted. A failed poll is repeated with
    the backoff every source waits by, or after the longer wait the provider's
    rate limit states. A permanent failure ends the stream when
    `raise_permanent` is set, and the Host then reconnects.
    """

    def __init__(self, platform: str, *, secret: str, raise_permanent: bool) -> None:
        self._platform = platform
        self._secret = secret
        self._raise_permanent = raise_permanent
        self._pending: IMEvent | None = None
        self._stopped = False

    def stop(self) -> None:
        """End the stream at its next poll."""

        self._stopped = True

    def acknowledge(self, event: IMEvent) -> None:
        if self._pending is not event:
            raise ValueError(f"{self._platform} acknowledgement names no pending event")
        self._pending = None

    async def events(
        self, poll: Callable[[], AsyncGenerator[IMEvent]]
    ) -> AsyncIterator[IMEvent]:
        streak = PollFailureStreak(self._platform, secret=self._secret)
        failures = 0
        while not self._stopped:
            try:
                async with aclosing(poll()) as batch:
                    async for event in batch:
                        self._pending = event
                        yield event
                        if self._pending is not None:
                            raise RuntimeError(
                                f"{self._platform} event resumed before its "
                                "acknowledgement"
                            )
            except _RETRIED as error:
                failures += 1
                permanent = is_permanent_poll_failure(error)
                ends = permanent and self._raise_permanent
                delay = SOURCE_RETRY_BACKOFF.delay(failures)
                if isinstance(error, ProviderDeliveryError):
                    delay = max(delay, error.failure.retry_after_seconds or 0)
                streak.failed(
                    error, retry_in=None if ends else delay, permanent=permanent
                )
                if ends:
                    raise
                await asyncio.sleep(delay)
            else:
                streak.recovered()
                failures = 0
