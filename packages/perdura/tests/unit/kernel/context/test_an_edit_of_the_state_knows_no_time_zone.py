"""An edit of the current state holds for the fact, in whatever zone it is read.

A timer that fired waits in the Inbox and fires again later: both entries state
a time. Code reads them in its user's zone and hides or rewrites them.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.plugin.events import (
    FIRE_EVENT_TIMER,
    REGISTER_EVENT_SUBSCRIPTION,
    EventSubscription,
    EventSubscriptionOrigin,
    FireEventTimer,
    RegisterEventSubscription,
    SubscriptionId,
    TimerEverySource,
)
from perdura.infra.runtime.sandbox.code_run_context import CodeRunContext
from perdura.kernel.context.context_sections import ContextEdit
from perdura.kernel.context.context_view_rows import context_view
from perdura.kernel.context.rows import CODE_RUN_SETTLEMENT, SUBSCRIPTION
from perdura.kernel.context.section_rows import read_sections
from perdura.kernel.execution.current_state_rows import (
    StateReading,
    current_state_entries,
    overridden,
)
from perdura.primitive.identities import MessageId, OccurredAt

pytestmark = pytest.mark.anyio

_HERE, _THERE = "Asia/Shanghai", "America/New_York"
_TIMER = "event:timer"
_ENTRIES = ("inbox:fired-1", f"sub:{_TIMER}")


async def _fires(context: LivedContext, ordinal: int) -> None:
    held = await context.read(lambda rows: rows.get(SUBSCRIPTION, _TIMER))
    assert held is not None and held.waits_until is not None
    await context.happens(
        FIRE_EVENT_TIMER,
        FireEventTimer(
            schedule_id=held.schedule_id,
            fired_at=OccurredAt(float(held.waits_until)),
            event_message_id=MessageId(f"fired-{ordinal}"),
        ),
    )


@asynccontextmanager
async def _with_a_waiting_firing(tmp_path: Path) -> AsyncIterator[LivedContext]:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        await context.happens(
            REGISTER_EVENT_SUBSCRIPTION,
            RegisterEventSubscription(
                subscription=EventSubscription(
                    subscription_id=SubscriptionId(_TIMER),
                    owner_context_id=context.store.context_id,
                    source=TimerEverySource(seconds=3600.0),
                    filesystem_source=None,
                    origin=EventSubscriptionOrigin.AGENT,
                ),
                event_message_id=MessageId("registered"),
                schedule_message_id=MessageId("scheduled"),
                occurred_at=OccurredAt(100.0),
            ),
        )
        await _fires(context, 1)
        yield context
    finally:
        await context.close()


async def _prompt_shows(context: LivedContext, zone: str | None) -> dict[str, str]:
    """The entries that state a time, as the next prompt shows them."""

    entries = await context.read(
        lambda rows: overridden(
            current_state_entries(StateReading(rows, timezone_name=zone)),
            read_sections(rows).head.state_overrides,
        )
    )
    return {entry.id: entry.text for entry in entries if entry.id in _ENTRIES}


async def _code_reads(context: LivedContext, zone: str) -> CodeRunContext:
    view = await context.read(lambda rows: context_view(rows, timezone_name=zone))
    return CodeRunContext(view.reading())


async def _settles(
    context: LivedContext, name: str, held: CodeRunContext
) -> tuple[str, ...]:
    """The code ends with its edit; what it is told of the edit."""

    claim = await context.runs(name)
    await context.ends(claim, edit=ContextEdit.model_validate(held.edit()))
    settled = await context.read(lambda rows: rows.get(CODE_RUN_SETTLEMENT, name))
    assert settled is not None
    return settled.context_notes


async def test_code_reads_the_times_the_prompt_shows(tmp_path: Path) -> None:
    async with _with_a_waiting_firing(tmp_path) as context:
        for zone, offset in ((_HERE, "+08:00"), (_THERE, "-05:00")):
            shown = await _prompt_shows(context, zone)
            read = (await _code_reads(context, zone)).state
            assert {
                entry["id"]: entry["text"] for entry in read if entry["id"] in _ENTRIES
            } == shown
            assert shown.keys() == set(_ENTRIES)
            assert all(offset in text for text in shown.values()), shown


@pytest.mark.parametrize("written", [None, "Seen."], ids=["hidden", "rewritten"])
async def test_an_edit_holds_in_every_zone_until_the_fact_changes(
    tmp_path: Path, written: str | None
) -> None:
    async with _with_a_waiting_firing(tmp_path) as context:
        held = await _code_reads(context, _HERE)
        held.state = [
            entry if written is None else {**entry, "text": written}
            for entry in held.state
            if written is not None or entry["id"] not in _ENTRIES
        ]
        assert await _settles(context, "tidies", held) == ()

        kept = {} if written is None else dict.fromkeys(_ENTRIES, written)
        for zone in (_HERE, _THERE, None):
            assert await _prompt_shows(context, zone) == kept

        await _fires(context, 2)
        shown = await _prompt_shows(context, _HERE)
        assert "+08:00" in shown[f"sub:{_TIMER}"]


async def test_an_edit_of_a_fact_that_changed_after_the_read_is_refused(
    tmp_path: Path,
) -> None:
    async with _with_a_waiting_firing(tmp_path) as context:
        held = await _code_reads(context, _HERE)
        held.state = [entry for entry in held.state if entry["id"] not in _ENTRIES]
        await _fires(context, 2)

        (note,) = await _settles(context, "tidies", held)

        assert f"sub:{_TIMER}" in note
        assert (await _prompt_shows(context, _HERE)).keys() == {f"sub:{_TIMER}"}
