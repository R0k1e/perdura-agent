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
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.rows import INPUT, SUBSCRIPTION
from perdura.kernel.inbox.said_rows import what_input_says
from perdura.primitive.identities import MessageId, OccurredAt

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
    said = await store.read(lambda rows: what_input_says(rows, entry))

    # The order of the names is part of what the model reads.
    assert said.name == EVENT_FIRED
    assert json.dumps(said.body) == json.dumps(
        {
            "subscription_id": str(timer),
            "source": {
                "kind": "timer",
                "schedule_id": str(held.schedule_id),
                "fired_at": 61.0,
                "fire_ordinal": 1,
            },
            "action": None,
            "timer_due_at": None if last else 120.0,
            **({"last_firing": True} if last else {}),
        }
    )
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
