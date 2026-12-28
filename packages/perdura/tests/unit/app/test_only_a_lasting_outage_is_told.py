"""A source is tried again at once, and its Contexts hear only of a lasting outage."""

from collections.abc import Callable

import pytest
from helpers.source_delays import DrivenClock
from helpers.source_notices import NotedContexts
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    IMProfileOwner,
    gateway_profile_id,
)
from perdura.app.source_retries import LASTING_SECONDS, SourceNotices, SourceRetries
from perdura.kernel.context.events.source_failure import SourceHandling
from perdura.primitive.backoff import SOURCE_RETRY_BACKOFF
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

FIRST = SOURCE_RETRY_BACKOFF.first_delay_seconds
HOUR = 3600.0
_AWAY, _BACK = SourceHandling.UNAVAILABLE, SourceHandling.RESTORED
_OWNER = IMProfileOwner.instance()
_PROFILE = GatewayProfile(
    profile_id=gateway_profile_id(_OWNER, "example", "main"),
    owner=_OWNER,
    platform="example",
    connection_name="main",
)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> DrivenClock:
    return DrivenClock(monkeypatch)


@pytest.fixture
def facts() -> NotedContexts:
    return NotedContexts(routed=(ContextId("first"), ContextId("second")))


@pytest.fixture
def a_host(facts: NotedContexts) -> Callable[[], SourceNotices]:
    return lambda: SourceNotices(facts.source(_PROFILE))


async def _is_away(notices: SourceNotices, clock: DrivenClock, seconds: float) -> None:
    """The source is away this long, and the next attempt after that succeeds."""

    back_at = clock.now + seconds
    while clock.now < back_at:
        clock.now += await notices.failed("closed")


async def test_a_source_that_is_back_after_seconds_is_told_to_nobody(
    clock: DrivenClock, facts: NotedContexts, a_host: Callable[[], SourceNotices]
) -> None:
    notices = a_host()
    await _is_away(notices, clock, 5.0)
    await notices.restored()
    assert facts.commands == []


async def test_a_source_that_stays_away_is_told_once_and_its_end_once(
    clock: DrivenClock, facts: NotedContexts, a_host: Callable[[], SourceNotices]
) -> None:
    notices, began = a_host(), clock.now
    while not facts.commands:
        failed_at = clock.now
        clock.now += await notices.failed("closed")
    assert LASTING_SECONDS <= failed_at - began < 2 * LASTING_SECONDS
    await _is_away(notices, clock, HOUR)
    assert facts.handlings() == [_AWAY] * 2
    await notices.restored()
    assert [facts.heard(context) for context in facts.routed] == [[_AWAY, _BACK]] * 2
    # What follows is another outage, with a minute of its own.
    clock.now += LASTING_SECONDS
    await _is_away(notices, clock, 5.0)
    await notices.restored()
    assert len(facts.commands) == 4


@pytest.mark.parametrize("up_for", [30.0, 90.0, 300.0])
async def test_a_source_that_flickers_for_an_hour_is_told_to_nobody(
    clock: DrivenClock,
    facts: NotedContexts,
    a_host: Callable[[], SourceNotices],
    up_for: float,
) -> None:
    notices, end = a_host(), clock.now + HOUR
    while clock.now < end:
        await _is_away(notices, clock, 1.0)
        await notices.restored()
        clock.now += up_for
    assert facts.commands == []


async def test_an_outage_over_a_restart_is_told_once_and_ended_once(
    clock: DrivenClock, facts: NotedContexts, a_host: Callable[[], SourceNotices]
) -> None:
    await _is_away(a_host(), clock, 5 * LASTING_SECONDS)
    await _is_away(a_host(), clock, 5 * LASTING_SECONDS)
    assert facts.handlings() == [_AWAY] * 2
    for _host in range(2):
        await a_host().restored()
    assert [facts.heard(context) for context in facts.routed] == [[_AWAY, _BACK]] * 2


async def test_the_wait_for_a_retry_is_not_time_the_source_was_up(
    clock: DrivenClock,
) -> None:
    retries = SourceRetries()

    assert [retries.failed() for _ in range(3)] == [FIRST, 2 * FIRST, 4 * FIRST]
    clock.now += 5 * LASTING_SECONDS
    assert retries.failed() == 8 * FIRST
    retries.started()
    clock.now += LASTING_SECONDS - 1
    assert retries.failed() == 16 * FIRST
    retries.started()
    clock.now += LASTING_SECONDS
    assert retries.failed() == FIRST


async def test_a_source_that_stays_away_caps_its_retry_delay_at_five_minutes(
    clock: DrivenClock, a_host: Callable[[], SourceNotices]
) -> None:
    notices = a_host()
    waits = []
    end = clock.now + HOUR
    while clock.now < end:
        waits.append(await notices.failed("closed"))
        clock.now += waits[-1]
    assert waits[-3:] == [300.0] * 3
    assert max(waits) == 300.0
