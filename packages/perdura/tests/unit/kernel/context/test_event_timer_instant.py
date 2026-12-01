"""The instant a Context Event timer is first due and each instant it re-arms at.

`first_event_timer_due` is what registration commits as a timer's first
schedule, and `next_recurring_due` is what each fire re-arms. A cron
expression is read in its own timezone, and one that names no future instant
is refused at registration rather than committed.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from perdura.abi.plugin.events import (
    TimerAtSource,
    TimerCronSource,
    TimerEverySource,
)
from perdura.kernel.context.events.commands import (
    first_event_timer_due,
    next_recurring_due,
)
from perdura.primitive.identities import OccurredAt


def _instant(*parts: int) -> OccurredAt:
    return OccurredAt(datetime(*parts, tzinfo=UTC).timestamp())


def test_an_absolute_timer_is_due_at_the_instant_it_names() -> None:
    registered_at = _instant(2026, 10, 25, 12, 0, 0)
    fire_at = float(registered_at) + 2.0

    assert first_event_timer_due(TimerAtSource(fire_at=fire_at), registered_at) == (
        OccurredAt(fire_at)
    )


def test_an_interval_is_first_due_one_interval_after_registration() -> None:
    registered_at = _instant(2026, 10, 25, 12, 0, 0)
    source = TimerEverySource(seconds=3600.0, max_fires=2)

    first = first_event_timer_due(source, registered_at)

    assert first == OccurredAt(float(registered_at) + 3600.0)
    assert next_recurring_due(source, first) == OccurredAt(float(first) + 3600.0)


def test_a_utc_every_minute_cron_is_due_at_the_next_named_minute() -> None:
    registered_at = OccurredAt(float(_instant(2026, 10, 25, 12, 0, 0)) + 17.5)
    source = TimerCronSource(cron_expr="* * * * *", timezone_name="UTC", max_fires=1)

    due = first_event_timer_due(source, registered_at)

    assert due == _instant(2026, 10, 25, 12, 1, 0)
    assert float(due) % 60.0 == 0.0


def test_a_cron_is_read_in_its_own_timezone() -> None:
    registered_at = _instant(2026, 10, 25, 12, 0, 0)
    source = TimerCronSource(
        cron_expr="30 4 * * *", timezone_name="Asia/Tokyo", max_fires=1
    )

    due = first_event_timer_due(source, registered_at)

    # 04:30 in Tokyo (UTC+9) is 19:30 UTC of the day before.
    assert due == _instant(2026, 10, 25, 19, 30, 0)
    assert next_recurring_due(source, due) == _instant(2026, 10, 26, 19, 30, 0)


def test_a_cron_without_a_future_instant_is_refused_at_registration() -> None:
    source = TimerCronSource(cron_expr="0 0 30 2 *", timezone_name="UTC", max_fires=1)

    with pytest.raises(ValueError):
        first_event_timer_due(source, _instant(2026, 10, 25, 12, 0, 0))
