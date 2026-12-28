"""The rows of a Context retain accepted callback occurrences through hold and reopening."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.context_store import SOURCE
from helpers.event_rows import waiting_callbacks, whole_subscription
from helpers.file_watch_authority import prepared_host_watch_source
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    RECORD_EXTERNAL_EVENT_FIRE,
    REGISTER_EVENT_SUBSCRIPTION,
    RESUME_EVENT_SUBSCRIPTION,
    UPDATE_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    EventFunctionAction,
    EventSubscription,
    EventSubscriptionOrigin,
    FileChangeKind,
    FileEventSource,
    FileEventValue,
    RecordExternalEventFire,
    RegisterEventSubscription,
    ResumeEventSubscription,
    SubscriptionHoldReason,
    SubscriptionId,
    UpdateEventSubscription,
    event_task_argument,
)
from perdura.infra.persistence.message_log import CURRENT_MESSAGE_LOG_GENERATION
from perdura.infra.persistence.message_log.schema import read_store_generation
from perdura.kernel.context.code_run_definitions import (
    SETTLE_CODE_RUN,
    SettleCodeRun,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunOutcome,
    CodeRunSettlement,
)
from perdura.kernel.context.events.firing_rows import (
    startable_firings,
    subscription_row,
)
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    event_action_id,
)
from perdura.kernel.context.events.occurrences import (
    EventFiringDispatchRefused,
    EventOccurrence,
)
from perdura.kernel.context.rows import CODE_RUN_RECORD
from perdura.kernel.execution.namespace_generation import dump_namespace
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.execution.python_value import PythonValueGraph
from perdura.primitive.identities import MessageId, OccurredAt

_ACTION = EventFunctionAction(
    name="handle", code="async def handle(event):\n    return 42"
)
_SOURCE_VALUE = FileEventValue(
    path="report.txt", change=FileChangeKind.MODIFIED, occurred_at=OccurredAt(1)
)


async def _register(context: LivedContext, directory: Path, label: str) -> None:
    await context.happens(
        REGISTER_EVENT_SUBSCRIPTION,
        RegisterEventSubscription(
            subscription=EventSubscription(
                subscription_id=SubscriptionId(label),
                owner_context_id=context.store.context_id,
                origin=EventSubscriptionOrigin.AGENT,
                source=FileEventSource(paths=("*.txt",)),
                filesystem_source=prepared_host_watch_source(directory),
                action=_ACTION,
            ),
            code_goal_revision=0,
            event_message_id=MessageId(f"registered-{label}"),
            occurred_at=OccurredAt(context.time),
        ),
    )


async def _pending(context: LivedContext) -> tuple[EventOccurrence, ...]:
    return await context.store.read(waiting_callbacks)


async def _fire(
    context: LivedContext, subscription: str, label: str
) -> EventOccurrence:
    identity = MessageId(label)
    await context.happens(
        RECORD_EXTERNAL_EVENT_FIRE,
        RecordExternalEventFire(
            subscription_id=SubscriptionId(subscription),
            source=_SOURCE_VALUE,
            event_message_id=identity,
            occurred_at=OccurredAt(context.time),
        ),
    )
    (pending,) = (
        item for item in await _pending(context) if item.message_id == identity
    )
    assert pending.source == _SOURCE_VALUE
    assert pending.action == event_action_id(_ACTION)
    return pending


async def _submit(context: LivedContext, firing: EventOccurrence) -> CodeRunClaim:
    """The code of a firing is submitted, and starts to run."""

    return await context.runs(
        str(firing.code_run_id),
        code=None,
        event_action=firing.action,
        subscription_id=firing.subscription_id,
        inputs=CodeRuntimePreparation(
            args=PythonValueGraph(
                payload=dump_namespace({"event": event_task_argument(firing.source)})
            )
        ),
    )


async def _settle(
    context: LivedContext, claim: CodeRunClaim, outcome: CodeRunOutcome
) -> None:
    await context.happens(
        SETTLE_CODE_RUN,
        SettleCodeRun(
            message_id=MessageId(f"settle-{claim.code_run_id}"),
            occurred_at=OccurredAt(context.time),
            source=SOURCE,
            settlement=CodeRunSettlement(claim=claim, outcome=outcome),
            progress_limit=1,
        ),
    )


async def _dispatchable(context: LivedContext) -> tuple[EventOccurrence, ...]:
    waiting = await context.store.read(lambda rows: startable_firings(rows, limit=9))
    return tuple(
        one.firing for one in waiting if isinstance(one.firing, EventOccurrence)
    )


async def _subscribed(context: LivedContext, label: str) -> EventSubscriptionRecord:
    return await context.store.read(
        lambda rows: subscription_row(rows, SubscriptionId(label))
    )


async def _code_runs(context: LivedContext) -> int:
    return len(await context.store.read(lambda rows: rows.all(CODE_RUN_RECORD)))


def _raw_history(database: Path) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(database)) as connection:
        return connection.execute("SELECT * FROM message_log ORDER BY seq").fetchall()


@pytest.mark.anyio
async def test_held_firing_waits_while_another_subscription_dispatches(
    tmp_path: Path,
) -> None:
    database = tmp_path / "domain.db"
    context = await open_lived_context(database)
    try:
        await _register(context, tmp_path, "held")
        await _register(context, tmp_path, "active")
        await _register(context, tmp_path, "replaced")
        first = await _fire(context, "held", "first")
        await _settle(context, await _submit(context, first), CodeRunOutcome.SUCCEEDED)
        for label in ("failure-one", "failure-two"):
            failure = await _fire(context, "held", label)
            await _settle(
                context, await _submit(context, failure), CodeRunOutcome.FAILED
            )
        second = await _fire(context, "held", "second")
        running = await _submit(context, second)
        held = await _fire(context, "held", "third")
        await _settle(context, running, CodeRunOutcome.FAILED)
        assert (
            await _subscribed(context, "held")
        ).hold is SubscriptionHoldReason.CONSECUTIVE_FAILURES
        active = await _fire(context, "active", "fourth")
        assert await _pending(context) == (held, active)
        assert await _dispatchable(context) == (active,)
        running = await _submit(context, active)
        later = await _fire(context, "active", "fifth")
        assert await _pending(context) == (held, later)
        await _settle(context, running, CodeRunOutcome.SUCCEEDED)
        obsolete = await _fire(context, "replaced", "obsolete")
        original = await context.store.read(
            lambda rows: whole_subscription(rows, SubscriptionId("replaced"))
        )
        for index, action in enumerate(
            (
                EventFunctionAction(
                    name="handle", code="async def handle(event):\n    return 99"
                ),
                _ACTION,
            )
        ):
            await context.happens(
                UPDATE_EVENT_SUBSCRIPTION,
                UpdateEventSubscription(
                    subscription=original.model_copy(update={"action": action}),
                    event_message_id=MessageId(f"replacement-{index}"),
                    occurred_at=OccurredAt(context.time),
                ),
            )
        assert obsolete not in await _pending(context)
        assert await _pending(context) == (held, later)

        history = _raw_history(database)
        context = await context.reopened(database)

        assert read_store_generation(database) == CURRENT_MESSAGE_LOG_GENERATION
        assert _raw_history(database) == history
        assert await _pending(context) == (held, later)
        assert await _dispatchable(context) == (later,)
        with pytest.raises(EventFiringDispatchRefused):
            await _submit(context, held)
        await _submit(context, later)
        assert await _pending(context) == (held,)
        await context.happens(
            RESUME_EVENT_SUBSCRIPTION,
            ResumeEventSubscription(
                subscription_id=SubscriptionId("held"),
                event_message_id=MessageId("resumed-held"),
                occurred_at=OccurredAt(context.time),
            ),
        )
        assert await _dispatchable(context) == (held,)
        await _submit(context, held)
        assert not await _pending(context)
        assert (await _subscribed(context, "held")).fire_count == 5
        assert (await _subscribed(context, "active")).fire_count == 2
        assert await _code_runs(context) == 7
        discarded = await _fire(context, "active", "discarded")
        await context.happens(
            CANCEL_EVENT_SUBSCRIPTION,
            CancelEventSubscription(
                subscription_id=SubscriptionId("active"),
                event_message_id=MessageId("cancelled-active"),
                occurred_at=OccurredAt(context.time),
            ),
        )
        assert discarded not in await _pending(context)
        assert await _code_runs(context) == 7
    finally:
        await context.close()
