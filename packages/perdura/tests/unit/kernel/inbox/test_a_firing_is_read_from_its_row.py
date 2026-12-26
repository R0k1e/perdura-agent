"""An input names its firing; what it says to the model is read from the row."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.context_store import open_context_store
from helpers.event_rows import EVENT_COMMANDS, register
from perdura.abi.plugin.events import (
    FIRE_EVENT_TIMER,
    RECORD_EXTERNAL_EVENT_FIRE,
    FireEventTimer,
    RecordExternalEventFire,
    TimerCronSource,
    TimerEverySource,
    WebhookEventSource,
    WebhookEventValue,
)
from perdura.kernel.context.events.commands import (
    RECORD_MISSED_EVENT_TIMER,
    RecordMissedEventTimer,
)
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.rows import INPUT, SUBSCRIPTION
from perdura.kernel.inbox.said_rows import InputReader, what_input_says
from perdura.primitive.identities import MessageId, OccurredAt

_READER = InputReader(timezone_name="Asia/Shanghai")
_CONTENT = "a delivery that only its row holds"


@pytest.mark.parametrize("last", [True, False])
async def test_a_timer_says_what_v0_1_4_said(tmp_path: Path, last: bool) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    source = (
        TimerEverySource(seconds=5, max_fires=1)
        if last
        else TimerCronSource(cron_expr="* * * * *", timezone_name="UTC")
    )
    timer = await register(store, "timer", source, at=1.0)
    held = await store.read(lambda rows: rows.get(SUBSCRIPTION, str(timer)))
    assert held is not None
    await store.run(
        EVENT_COMMANDS,
        FIRE_EVENT_TIMER,
        FireEventTimer(
            schedule_id=held.schedule_id,
            fired_at=OccurredAt(61.0),
            event_message_id=MessageId("fired"),
        ),
        command_id="fire",
    )

    (entry,) = await store.read(lambda rows: rows.all(INPUT))
    said = await store.read(lambda rows: what_input_says(rows, entry, _READER))

    # The order of the names is part of what the model reads.
    assert said.name == EVENT_FIRED
    assert json.dumps(said.body) == json.dumps(
        {
            "subscription_id": str(timer),
            "event": {
                "kind": "timer",
                "fired_at": "1970-01-01T08:01:01+08:00",
                "fire_ordinal": 1,
            },
            **({"subscription_ended": True} if last else {}),
        }
    )
    await store.log.close()


@pytest.mark.parametrize(
    ("fires", "after"),
    [
        (None, {"next_fire_at": "1970-01-01T08:00:25+08:00"}),
        (1, {"subscription_ended": True}),
    ],
)
async def test_a_missed_timer_says_when_it_fires_next_or_that_it_ended(
    tmp_path: Path, fires: int | None, after: dict[str, object]
) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    timer = await register(store, "timer", TimerEverySource(seconds=5, max_fires=fires))
    held = await store.read(lambda rows: rows.get(SUBSCRIPTION, str(timer)))
    assert held is not None
    await store.run(
        EVENT_COMMANDS,
        RECORD_MISSED_EVENT_TIMER,
        RecordMissedEventTimer(
            schedule_id=held.schedule_id,
            observed_at=OccurredAt(22.0),
            missed_message_id=MessageId("missed"),
        ),
        command_id="miss",
    )

    (entry,) = await store.read(lambda rows: rows.all(INPUT))
    said = await store.read(lambda rows: what_input_says(rows, entry, _READER))

    assert said.body == {
        "subscription_id": str(timer),
        "missed_firings": 1 if fires else 2,
        "first_missed_at": "1970-01-01T08:00:15+08:00",
        "last_missed_at": f"1970-01-01T08:00:{15 if fires else 20}+08:00",
        **after,
    }
    await store.log.close()


async def test_what_arrived_is_in_the_row_alone(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    hook = await register(store, "hook", WebhookEventSource(endpoint_id="hook"))
    done = await store.run(
        EVENT_COMMANDS,
        RECORD_EXTERNAL_EVENT_FIRE,
        RecordExternalEventFire(
            subscription_id=hook,
            source=WebhookEventValue(
                endpoint_id="hook",
                event_name="push",
                headers=(),
                payload={"text": _CONTENT},
                occurred_at=OccurredAt(11.0),
            ),
            event_message_id=MessageId("arrived"),
            occurred_at=OccurredAt(11.0),
        ),
        command_id="arrive",
    )

    (entry,) = await store.read(lambda rows: rows.all(INPUT))
    said = await store.read(lambda rows: what_input_says(rows, entry))

    assert _CONTENT in json.dumps(said.body)
    assert _CONTENT not in entry.model_dump_json()
    assert done.transaction is not None
    assert all(
        _CONTENT not in fact.data.model_dump_json() for fact in done.transaction.facts
    )
    await store.log.close()
