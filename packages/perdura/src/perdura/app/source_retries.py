"""When one failed source is tried again, and when its Contexts are told.

The file watch of a Context, an IM connection and an email connection all use
this. A source that goes away is tried again at once: nobody should wait for a
message. Its Contexts are told only of an outage that lasts, and of the end of
one they were told of. A cut of seconds is nothing an Agent has to know.
"""

from __future__ import annotations

from collections.abc import Awaitable
from dataclasses import dataclass, field

import anyio
from loguru import logger
from perdura.app.source_supervision import SupervisedSource, tell_unavailable
from perdura.kernel.instance.context_provisioning import ContextGoneError
from perdura.primitive.backoff import SOURCE_RETRY_BACKOFF
from perdura.primitive.identities import ContextId

LASTING_SECONDS = 60.0
"""A source up this long worked, and its next retry starts at the first delay;
one away this long is told as unavailable."""


@dataclass
class SourceRetries:
    """The retries of one source, and how long it is up or away."""

    failures: int = field(default=0, init=False)
    _up_since: float | None = field(default=None, init=False)
    _away_since: float | None = field(default=None, init=False)

    def failed(self) -> float:
        """Count a failure and return the wait before the next attempt."""

        now = anyio.current_time()
        if self._up_since is not None and now - self._up_since >= LASTING_SECONDS:
            self.failures = 0
        self._up_since = None
        if self._away_since is None:
            self._away_since = now
        self.failures += 1
        return SOURCE_RETRY_BACKOFF.delay(self.failures)

    @property
    def lasting(self) -> bool:
        """Whether the source is away long enough to tell; ask after a failure."""

        return (
            self._away_since is not None
            and anyio.current_time() - self._away_since >= LASTING_SECONDS
        )

    def started(self) -> None:
        if self._up_since is None:
            self._up_since = anyio.current_time()
        self._away_since = None


class SourceNotices:
    """The retries of one source, and the notices of it to its Contexts.

    A Context that cannot be told that the source is away is told after a later
    failure. One that was told hears of the end, when it can, even if the source
    went away again before that. None of them keeps another from being told.
    What each was told is read from its own notices, so a restart loses nothing.
    """

    def __init__(self, source: SupervisedSource | None) -> None:
        self.retries = SourceRetries()
        self._source = source

    def start_afresh(self) -> None:
        """A person took the source in hand: its retries begin anew."""

        self.retries = SourceRetries()

    async def failed(self, reason: str) -> float:
        """Tell an outage that lasts; return the wait before the next attempt."""

        delay = self.retries.failed()
        if self.retries.lasting and self._source is not None:
            for context_id in await self._source.routed():
                await self._told(
                    context_id,
                    tell_unavailable(
                        self._source.runtime,
                        context_id,
                        self._source.identity,
                        reason=reason,
                    ),
                )
        return delay

    async def restored(self) -> None:
        """Return once each Context that was told of an outage heard of its end."""

        self.retries.started()
        left = () if self._source is None else self._source.possible()
        attempts = 0
        while left:
            left = tuple(
                [
                    context_id
                    for context_id in left
                    if self._source is not None
                    and not await self._told(
                        context_id,
                        self._source.tell_restored(context_id),
                        # One that stays unreadable is not worth a warning a minute.
                        level="DEBUG" if attempts else "WARNING",
                    )
                ]
            )
            if left:
                attempts += 1
                await anyio.sleep(SOURCE_RETRY_BACKOFF.delay(attempts))

    async def _told(
        self, context_id: ContextId, notice: Awaitable[None], *, level: str = "WARNING"
    ) -> bool:
        """Whether nothing is left to tell this Context."""

        try:
            # A notice begun is ended, or a source that comes and goes tells none.
            with anyio.CancelScope(shield=True):
                await notice
        except ContextGoneError:
            return True
        except Exception as error:
            logger.opt(exception=error).log(
                level, "[source] a Context was not told yet context_id={}", context_id
            )
            return False
        return True


__all__ = ["LASTING_SECONDS", "SourceNotices", "SourceRetries"]
