"""A subscription, its firings and their CodeRuns name one function."""

import json
from pathlib import Path

from helpers.context_store import open_context_store
from helpers.event_rows import EVENT_COMMANDS, register, whole_subscription
from helpers.lived_context import LivedContext
from perdura.abi.plugin.events import (
    RECORD_EXTERNAL_EVENT_FIRE,
    UPDATE_EVENT_SUBSCRIPTION,
    EventFunctionAction,
    RecordExternalEventFire,
    SubscriptionId,
    UpdateEventSubscription,
    WebhookEventSource,
    WebhookEventValue,
)
from perdura.kernel.context.code_run_state import (
    CodeRunId,
)
from perdura.kernel.context.events.firing_rows import startable_firings
from perdura.kernel.context.rows import CONTEXT_KINDS
from perdura.kernel.context.submitted_code import code_of
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import MessageId, OccurredAt

_FIRST = EventFunctionAction(
    name="look", code="async def look(event):\n    return 'the first text'\n"
)
_SECOND = EventFunctionAction(
    name="look", code="async def look(event):\n    return 'the second text'\n"
)


async def _runs(context: LivedContext, watch: SubscriptionId, name: str) -> CodeRunId:
    """The subscription fires, and the code of the firing is submitted."""

    store = context.store
    await store.run(
        EVENT_COMMANDS,
        RECORD_EXTERNAL_EVENT_FIRE,
        RecordExternalEventFire(
            subscription_id=watch,
            source=WebhookEventValue(
                endpoint_id="hook",
                event_name="push",
                headers=(),
                payload={},
                occurred_at=OccurredAt(20.0),
            ),
            event_message_id=MessageId(name),
            occurred_at=OccurredAt(20.0),
        ),
        command_id=name,
    )
    ((firing, _record),) = await store.read(
        lambda rows: startable_firings(rows, limit=9)
    )
    claim = await context.runs(
        str(firing.code_run_id),
        code=None,
        event_action=firing.action,
        subscription_id=watch,
    )
    await context.ends(claim, awaited=False)
    return firing.code_run_id


def _rows_with(text: str, rows: RowReader) -> list[str]:
    """The kind of every stored row that holds this text."""

    return [
        name
        for name, kind in CONTEXT_KINDS.by_name.items()
        for row in rows.all(kind)
        if text in json.dumps(row.model_dump(mode="json"))
    ]


async def test_one_row_holds_the_code_and_a_firing_keeps_its_own(
    tmp_path: Path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    watch = await register(
        store, "watch", WebhookEventSource(endpoint_id="hook"), action=_FIRST
    )
    context = LivedContext(store)
    before = [await _runs(context, watch, f"before-{number}") for number in range(3)]
    whole = await store.read(lambda rows: whole_subscription(rows, watch))
    await store.run(
        EVENT_COMMANDS,
        UPDATE_EVENT_SUBSCRIPTION,
        UpdateEventSubscription(
            subscription=whole.model_copy(update={"action": _SECOND}),
            event_message_id=MessageId("updated"),
            occurred_at=OccurredAt(30.0),
        ),
        command_id="update",
    )
    after = await _runs(context, watch, "after")

    for text in ("the first text", "the second text"):
        held = await store.read(lambda rows, text=text: _rows_with(text, rows))
        assert held == ["event_action"]
    # History shows the program that ran, also after another one replaced it.
    # Its words around the function are read for every past firing, so they stay.
    for run in before:
        assert await store.read(lambda rows, run=run: code_of(rows, run)) == (
            "async def _perdura_action():\n"
            "    async def look(event):\n"
            "        return 'the first text'\n"
            "    return await look(args['event'])\n"
            "await globals().pop('_perdura_action')()\n"
        )
    ran = await store.read(lambda rows: code_of(rows, after))
    assert "the second text" in ran and "the first text" not in ran
    await store.log.close()
