"""A cut connection is back at once; its Contexts hear of it ever more rarely."""

from dataclasses import dataclass, field

import pytest
from perdura.infra.runtime.context_observer_supervisor import OBSERVER_RESTART_POLICY
from perdura.infra.runtime.source_retries import (
    SOURCE_NOTICE_BACKOFF,
    WORKED_SECONDS,
    SourceRetries,
)
from perdura.infra.temporal import render_utc_iso_timestamp
from perdura.primitive.backoff import SOURCE_RETRY_BACKOFF

pytestmark = pytest.mark.contract_family("runtime.events")

FIRST = SOURCE_RETRY_BACKOFF.first_delay_seconds
LONGEST_RETRY = SOURCE_RETRY_BACKOFF.max_delay_seconds
LONGEST_NOTICE = SOURCE_NOTICE_BACKOFF.max_delay_seconds
HOUR, DAY = 3600.0, 86400.0


class _Clock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 1000.0
        monkeypatch.setattr(
            "perdura.infra.runtime.source_retries.anyio.current_time", lambda: self.now
        )
        monkeypatch.setattr(
            "perdura.infra.runtime.source_retries.time.time", lambda: self.now
        )


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    return _Clock(monkeypatch)


@dataclass
class _Lived:
    pauses: list[float] = field(default_factory=list)
    unavailable: list[str] = field(default_factory=list)
    restored: list[str] = field(default_factory=list)
    kept_back: list[int] = field(default_factory=list)


def _cut_again_and_again(clock: _Clock, *, up_for: float, within: float) -> _Lived:
    """Live `within` seconds of a source that goes away after every `up_for`."""

    retries, lived = SourceRetries(), _Lived()
    end = clock.now + within
    while clock.now < end:
        pause = retries.failed()
        if (episode := retries.episode_to_tell()) is not None:
            lived.unavailable.append(episode.episode_id)
            lived.kept_back.append(episode.kept_back)
        lived.pauses.append(pause)
        clock.now += pause
        if (episode := retries.started()) is not None:
            lived.restored.append(episode)
            retries.told_restored()
        clock.now += up_for
    return lived


@pytest.mark.parametrize("up_for", [60.0, 120.0, 240.0])
def test_a_connection_cut_every_few_minutes_is_back_at_once_and_told_rarely(
    clock: _Clock, up_for: float
) -> None:
    lived = _cut_again_and_again(clock, up_for=up_for, within=DAY)

    assert set(lived.pauses) == {FIRST}
    assert len(lived.unavailable) <= DAY / LONGEST_NOTICE + 10
    assert len(lived.unavailable) < len(lived.pauses)
    # Every outage is told, or counted in a later notice.
    assert 0 <= len(lived.pauses) - len(lived.unavailable) - sum(lived.kept_back)
    assert len(lived.pauses) - len(lived.unavailable) - sum(lived.kept_back) < (
        LONGEST_NOTICE / up_for + 1
    )
    # Whoever was told that it went away is told that it is back.
    assert lived.restored == lived.unavailable


@pytest.mark.parametrize("within", [HOUR, DAY])
def test_a_source_that_fails_every_second_is_told_by_the_delay_not_the_cycles(
    clock: _Clock, within: float
) -> None:
    lived = _cut_again_and_again(clock, up_for=1.0, within=within)

    assert max(lived.pauses) == LONGEST_RETRY
    assert len(lived.unavailable) <= within / LONGEST_NOTICE + 10
    assert lived.restored == lived.unavailable


def test_a_source_that_stayed_up_is_told_at_once_again(clock: _Clock) -> None:
    lived = _cut_again_and_again(
        clock, up_for=OBSERVER_RESTART_POLICY.stable_seconds, within=DAY
    )

    assert set(lived.pauses) == {FIRST}
    assert len(lived.unavailable) == len(lived.pauses)


def test_an_outage_that_lasts_is_told_although_the_last_notice_was_recent(
    clock: _Clock,
) -> None:
    retries = SourceRetries()
    told = 0
    while True:
        # Cut until a cut is kept back.
        clock.now += retries.failed()
        if retries.episode_to_tell() is None:
            break
        told += 1
        retries.started()
        retries.told_restored()
        clock.now += WORKED_SECONDS
    assert told > 1

    kept_back_at = clock.now
    while (episode := retries.episode_to_tell()) is None:
        clock.now += retries.failed()
    assert clock.now - kept_back_at <= 2 * LONGEST_NOTICE
    assert retries.episode_to_tell() is None
    assert retries.started() == episode.episode_id


def test_a_source_that_goes_before_anybody_heard_it_is_back_is_in_the_same_episode(
    clock: _Clock,
) -> None:
    retries = SourceRetries()
    retries.failed()
    episode = retries.episode_to_tell()

    assert episode is not None
    assert retries.started() == episode.episode_id
    # The notice was cut off by the next failure.
    clock.now += LONGEST_NOTICE + retries.failed()
    assert retries.episode_to_tell() is None
    assert retries.started() == episode.episode_id


def test_the_wait_for_a_retry_is_not_time_the_source_was_up(clock: _Clock) -> None:
    retries = SourceRetries()

    assert [retries.failed() for _ in range(3)] == [FIRST, 2 * FIRST, 4 * FIRST]
    clock.now += OBSERVER_RESTART_POLICY.stable_seconds
    assert retries.failed() == 8 * FIRST
    retries.started()
    clock.now += WORKED_SECONDS - 1
    assert retries.failed() == 16 * FIRST


def test_the_next_notice_says_how_many_outages_were_kept_back_and_since_when(
    clock: _Clock,
) -> None:
    retries = SourceRetries()
    began: list[float] = []
    while True:
        began.append(clock.now)
        pause = retries.failed()
        episode = retries.episode_to_tell()
        if episode is not None and episode.kept_back > 1:
            break
        if episode is not None:
            began.clear()
        # A second failed attempt is the same outage.
        clock.now += pause
        clock.now += retries.failed()
        retries.started()
        retries.told_restored()
        clock.now += WORKED_SECONDS

    earlier = began[:-1]
    assert episode.kept_back == len(earlier)
    assert episode.kept_back_since == earlier[0]
    since = render_utc_iso_timestamp(earlier[0])
    assert episode.reason("closed") == (
        f"{len(earlier)} outages since {since} went unreported; now: closed"
    )

    # Told once: the notice after it counts from there.
    retries.started()
    retries.told_restored()
    clock.now += OBSERVER_RESTART_POLICY.stable_seconds
    retries.failed()
    following = retries.episode_to_tell()
    assert following is not None
    assert following.reason("closed") == "closed"
