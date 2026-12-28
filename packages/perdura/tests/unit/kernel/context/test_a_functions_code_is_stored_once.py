"""A subscription, its firings and their CodeRuns name one function."""

import json
from pathlib import Path

from helpers.context_store import CONTEXT, SOURCE, ContextStore, open_context_store
from helpers.event_rows import EVENT_COMMANDS, register, whole_subscription
from helpers.python_values import encoded_python_value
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
from perdura.kernel.context.code_run_commands import CODE_RUN_COMMANDS
from perdura.kernel.context.code_run_definitions import SUBMIT_CODE_RUN, SubmitCodeRun
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    CodeRunSubmission,
    event_code_command_id,
)
from perdura.kernel.context.events.firing_rows import startable_firings
from perdura.kernel.context.rows import CONTEXT_KINDS
from perdura.kernel.context.submitted_code import code_of
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import MessageId, OccurredAt

_FIRST = EventFunctionAction(
    name="look", code="async def look(event):\n    return 'the first text'\n"
)
_SECOND = EventFunctionAction(
    name="look", code="async def look(event):\n    return 'the second text'\n"
)


async def _runs(store: ContextStore, watch: SubscriptionId, name: str) -> CodeRunId:
    """The subscription fires, and the code of the firing is submitted."""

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
    await store.run(
        CODE_RUN_COMMANDS,
        SUBMIT_CODE_RUN,
        SubmitCodeRun(
            message_id=MessageId(f"{name}-submitted"),
            occurred_at=OccurredAt(21.0),
            source=SOURCE,
            submission=CodeRunSubmission(
                code_run_id=firing.code_run_id,
                context_id=CONTEXT,
                event_action=firing.action,
                inputs=CodeRuntimePreparation(args=encoded_python_value({})),
                subscription_id=watch,
            ),
        ),
        command_id=str(event_code_command_id(firing.message_id)),
    )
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
    before = [await _runs(store, watch, f"before-{number}") for number in range(3)]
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
    after = await _runs(store, watch, "after")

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
