"""The one statement of a concept's status markers.

The Memory Index row and the recalled-hit line both place what this function
returns, so the words, their order and the staleness rule are asserted here once
rather than restated per surface.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from perdura.abi.plugin.memory_records import (
    MemoryActorEvent,
    MemoryRecord,
    MemoryStatus,
    memory_record_markers,
)

_NOW = datetime(2026, 9, 20, 12, tzinfo=UTC)


def _record(**fields: object) -> MemoryRecord:
    return MemoryRecord.model_validate(
        {"path": "notes/a", "type": "insight", "content": "body", **fields}
    )


def test_a_concept_with_nothing_to_say_has_no_marker() -> None:
    assert memory_record_markers(_record(), now=_NOW) == ()


def test_each_status_names_itself_except_the_default() -> None:
    assert memory_record_markers(_record(status=MemoryStatus.DRAFT), now=_NOW) == (
        "draft",
    )
    assert memory_record_markers(_record(status=MemoryStatus.DEPRECATED), now=_NOW) == (
        "deprecated",
    )
    assert memory_record_markers(_record(status=MemoryStatus.STABLE), now=_NOW) == ()


def test_a_concept_is_stale_from_its_instant_on() -> None:
    at = datetime(2026, 9, 20, 10, 30, tzinfo=UTC)
    concept = _record(stale_after=at)

    assert memory_record_markers(concept, now=at - timedelta(seconds=1)) == ()
    assert memory_record_markers(concept, now=at) == (
        "stale since 2026-09-20T10:30:00Z",
    )
    assert memory_record_markers(concept, now=at + timedelta(days=1)) == (
        "stale since 2026-09-20T10:30:00Z",
    )


def test_a_bare_calendar_date_is_stale_from_the_utc_start_of_its_day() -> None:
    concept = _record(stale_after="2026-09-21")

    assert (
        memory_record_markers(
            concept, now=datetime(2026, 9, 20, 23, 59, 59, tzinfo=UTC)
        )
        == ()
    )
    assert memory_record_markers(concept, now=datetime(2026, 9, 21, tzinfo=UTC)) == (
        "stale since 2026-09-21T00:00:00Z",
    )


def test_a_verification_names_the_trust_tier_it_earns() -> None:
    machine = _record(
        verified=(MemoryActorEvent(by="agent:task-1", at="2026-06-25T09:00:00Z"),)
    )
    human = _record(
        verified=(
            MemoryActorEvent(by="agent:task-1", at="2026-06-25T09:00:00Z"),
            MemoryActorEvent(by="human:why", at="2026-06-26T09:00:00Z"),
        )
    )

    assert memory_record_markers(machine, now=_NOW) == ("machine-confirmed",)
    assert memory_record_markers(human, now=_NOW) == ("human-reviewed",)


def test_markers_come_in_the_order_status_staleness_trust() -> None:
    marked = _record(
        status=MemoryStatus.DEPRECATED,
        stale_after=datetime(2020, 1, 1, tzinfo=UTC),
        verified=(MemoryActorEvent(by="human:why", at="2026-06-25T09:00:00Z"),),
    )

    assert memory_record_markers(marked, now=_NOW) == (
        "deprecated",
        "stale since 2020-01-01T00:00:00Z",
        "human-reviewed",
    )
