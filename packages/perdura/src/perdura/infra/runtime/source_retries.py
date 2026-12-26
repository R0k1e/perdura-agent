"""When one failed source is tried again, and when its Contexts are told.

The file watch of a Context, an IM connection and an email connection all use
this. The two questions have different answers. A connection that a provider
cuts every few minutes worked in between, so it is tried again at once: nobody
should wait for a message. Its cuts are still not worth an Agent's attention
each time, so its notices come ever more rarely until it stays up. The next one
that is told states what was kept back. That count lives in memory: after a
restart it starts afresh. What each Context was told does not.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import NamedTuple
from uuid import uuid4

import anyio
from loguru import logger
from perdura.app.source_supervision import SupervisedSource, tell_unavailable
from perdura.infra.runtime.context_observer_supervisor import OBSERVER_RESTART_POLICY
from perdura.infra.temporal import render_utc_iso_timestamp
from perdura.kernel.instance.context_provisioning import ContextGoneError
from perdura.primitive.backoff import SOURCE_RETRY_BACKOFF, SourceBackoff
from perdura.primitive.identities import ContextId

WORKED_SECONDS = 60.0
"""A source that was up this long worked; its next retry starts at the first delay."""

SOURCE_NOTICE_BACKOFF = SourceBackoff(
    first_delay_seconds=SOURCE_RETRY_BACKOFF.first_delay_seconds,
    max_delay_seconds=OBSERVER_RESTART_POLICY.stable_seconds,
)
"""The spacing between repeated outage notices until the source stays up."""


class SourceEpisode(NamedTuple):
    """One outage to tell, and the outages kept back since the last told one."""

    episode_id: str
    kept_back: int
    kept_back_since: float | None

    def reason(self, reason: str) -> str:
        """What the notice says; what was kept back stands first, so no cut loses it."""

        if self.kept_back_since is None:
            return reason
        outages = "1 outage" if self.kept_back == 1 else f"{self.kept_back} outages"
        since = render_utc_iso_timestamp(self.kept_back_since)
        return f"{outages} since {since} went unreported; now: {reason}"


@dataclass
class SourceRetries:
    """The retries and the told episodes of one source."""

    failures: int = field(default=0, init=False)
    _up_since: float | None = field(default=None, init=False)
    # The episode the Contexts were told about and that has not ended.
    _episode: str | None = field(default=None, init=False)
    # The episodes told since the source last stayed up for the stable time.
    _told: int = field(default=0, init=False)
    _told_at: float = field(default=0.0, init=False)
    # When the outage that lasts now began, and whether it was kept back so far.
    _out_since: float | None = field(default=None, init=False)
    _untold: bool = field(default=False, init=False)
    # The ended outages nobody was told of, and when the first of them began.
    _kept_back: int = field(default=0, init=False)
    _kept_back_since: float | None = field(default=None, init=False)

    def failed(self) -> float:
        """Count a failure and return the wait before the next attempt."""

        if self._up_since is not None:
            up_for = anyio.current_time() - self._up_since
            self._up_since = None
            if up_for >= WORKED_SECONDS:
                self.failures = 0
            if up_for >= OBSERVER_RESTART_POLICY.stable_seconds:
                self._told = 0
        if self._out_since is None:
            self._out_since = time.time()
        self.failures += 1
        return SOURCE_RETRY_BACKOFF.delay(self.failures)

    def episode_to_tell(self) -> SourceEpisode | None:
        """The episode to tell as unavailable now, or `None`.

        Ask after every failure. A failure too soon after the last told one is
        kept back; if the source stays away, a later failure tells it.
        """

        if self._episode is not None:
            return None
        now = anyio.current_time()
        if self._told and now - self._told_at < SOURCE_NOTICE_BACKOFF.delay(self._told):
            self._untold = True
            return None
        self._told += 1
        self._told_at = now
        self._episode = uuid4().hex
        episode = SourceEpisode(self._episode, self._kept_back, self._kept_back_since)
        self._untold, self._kept_back, self._kept_back_since = False, 0, None
        return episode

    def started(self) -> str | None:
        """The source is up; return the episode to tell as restored, if any.

        It stays open until `told_restored`: a source that goes away before its
        Contexts heard that it is back is still in the episode they know.
        """

        if self._up_since is None:
            self._up_since = anyio.current_time()
        if self._untold:
            self._kept_back += 1
            if self._kept_back_since is None:
                self._kept_back_since = self._out_since
            self._untold = False
        self._out_since = None
        return self._episode

    def told_restored(self) -> None:
        """The Contexts were told that the source is back."""

        self._episode = None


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
        # The outage to tell: its occurrence and its reason.
        self._outage: tuple[str, str] | None = None

    def start_afresh(self) -> None:
        """A person took the source in hand: its retries and notices begin anew."""

        self.retries = SourceRetries()
        self._outage = None

    async def failed(self, reason: str) -> float:
        """Tell who has not heard yet; return the wait before the next attempt."""

        delay = self.retries.failed()
        episode = self.retries.episode_to_tell()
        if episode is not None:
            self._outage = episode.episode_id, episode.reason(reason)
        if self._outage is not None and self._source is not None:
            occurrence, told_reason = self._outage
            for context_id in await self._source.routed():
                await self._told(
                    context_id,
                    tell_unavailable(
                        self._source.runtime,
                        context_id,
                        self._source.identity,
                        occurrence=occurrence,
                        reason=told_reason,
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
                    if not await self._told(
                        context_id,
                        self._tell_end(context_id),
                        # One that stays unreadable is not worth a warning a minute.
                        level="DEBUG" if attempts else "WARNING",
                    )
                ]
            )
            if left:
                attempts += 1
                await anyio.sleep(SOURCE_RETRY_BACKOFF.delay(attempts))
        self._end_outage()

    async def _tell_end(self, context_id: ContextId) -> None:
        if self._source is not None and await self._source.tell_restored(context_id):
            self._end_outage()

    def _end_outage(self) -> None:
        self.retries.told_restored()
        self._outage = None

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


__all__ = [
    "SOURCE_NOTICE_BACKOFF",
    "WORKED_SECONDS",
    "SourceEpisode",
    "SourceNotices",
    "SourceRetries",
]
