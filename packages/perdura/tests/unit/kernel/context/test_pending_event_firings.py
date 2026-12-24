"""The Context actor retains accepted callback occurrences through hold and upgrade."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.aging_context import CONTEXT_ID, SOURCE, AgingContext, open_aging_context
from helpers.file_watch_authority import prepared_host_watch_source
from helpers.first_version_store import remove_pending_event_projection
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
from perdura.infra.persistence.message_log.generation_materialization import (
    plan_message_log_generation,
    publish_message_log_upgrade,
)
from perdura.infra.persistence.message_log.schema import read_store_generation
from perdura.kernel.context.code_run_definitions import (
    CLAIM_CODE_RUN,
    SETTLE_CODE_RUN,
    ClaimCodeRun,
    SettleCodeRun,
    SubmitCodeRun,
)
from perdura.kernel.context.code_run_state import (
    SUBMIT_CODE_RUN,
    CodeRunClaim,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunSubmission,
    event_code_command_id,
)
from perdura.kernel.context.events.pending_firings import (
    EventFiringDispatchRefused,
    PendingEventFiring,
    dispatchable_firings,
)
from perdura.kernel.context.events.registration import action_program
from perdura.kernel.execution.namespace_generation import dump_namespace
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.execution.python_value import PythonValueGraph
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.primitive.identities import CommandId, MessageId, OccurredAt

_ACTION = EventFunctionAction(
    name="handle", code="async def handle(event):\n    return 42"
)
_SOURCE_VALUE = FileEventValue(
    path="report.txt", change=FileChangeKind.MODIFIED, occurred_at=OccurredAt(1)
)


async def _register(context: AgingContext, directory: Path, label: str) -> None:
    await context.ask(
        f"register-{label}",
        REGISTER_EVENT_SUBSCRIPTION,
        RegisterEventSubscription(
            subscription=EventSubscription(
                subscription_id=SubscriptionId(label),
                owner_context_id=CONTEXT_ID,
                origin=EventSubscriptionOrigin.AGENT,
                source=FileEventSource(paths=("*.txt",)),
                filesystem_source=prepared_host_watch_source(directory),
                action=_ACTION,
            ),
            code_goal_revision=0,
            event_message_id=MessageId(f"registered-{label}"),
            schedule_message_id=None,
            occurred_at=context.tick(),
        ),
    )


async def _fire(
    context: AgingContext, subscription: str, label: str
) -> PendingEventFiring:
    identity = MessageId(label)
    await context.ask(
        label,
        RECORD_EXTERNAL_EVENT_FIRE,
        RecordExternalEventFire(
            subscription_id=SubscriptionId(subscription),
            source=_SOURCE_VALUE,
            event_message_id=identity,
            occurred_at=context.tick(),
        ),
    )
    (pending,) = (
        item
        for item in context.state.pending_event_firings
        if item.message_id == identity
    )
    assert pending.source == _SOURCE_VALUE
    assert pending.action == _ACTION
    return pending


async def _submit(
    context: AgingContext, firing: PendingEventFiring, *, legacy: bool = False
) -> CodeRunSubmission:
    command_id = event_code_command_id(firing.message_id)
    modern_id, legacy_id = firing.code_run_ids
    identity = legacy_id if legacy else modern_id
    submission = CodeRunSubmission(
        code_run_id=identity,
        context_id=CONTEXT_ID,
        subscription_id=firing.subscription_id,
        canonical_code=action_program(firing.action),
        inputs=CodeRuntimePreparation(
            args=PythonValueGraph(
                payload=dump_namespace({"event": event_task_argument(firing.source)})
            )
        ),
    )
    await context.ask(
        str(command_id),
        SUBMIT_CODE_RUN,
        SubmitCodeRun(
            message_id=derive_message_id(CommandId(str(identity)), 0),
            occurred_at=context.tick(),
            source=SOURCE,
            submission=submission,
        ),
    )
    return submission


async def _claim(context: AgingContext, submission: CodeRunSubmission) -> CodeRunClaim:
    claim = CodeRunClaim(
        code_run_id=submission.code_run_id,
        context_id=CONTEXT_ID,
        claim_id=MessageId(f"claim-{submission.code_run_id}"),
    )
    await context.ask(
        str(claim.claim_id),
        CLAIM_CODE_RUN,
        ClaimCodeRun(
            message_id=claim.claim_id,
            occurred_at=context.tick(),
            source=SOURCE,
            claim=claim,
        ),
    )
    return claim


async def _settle(
    context: AgingContext,
    claim: CodeRunClaim,
    outcome: CodeRunOutcome = CodeRunOutcome.FAILED,
    *,
    started: bool = True,
    limit: int = 2,
) -> None:
    identity = MessageId(f"settle-{claim.code_run_id}")
    await context.ask(
        str(identity),
        SETTLE_CODE_RUN,
        SettleCodeRun(
            message_id=identity,
            occurred_at=context.tick(),
            source=SOURCE,
            settlement=CodeRunSettlement(
                claim=claim,
                outcome=outcome,
                exception_type="ValueError",
                started=started,
            ),
            progress_limit=limit,
        ),
    )


@pytest.mark.anyio
async def test_only_failed_and_unknown_firings_pause_a_subscription(
    tmp_path: Path,
) -> None:
    """A success resets the count, a pause starts a new one, unknown pauses at once."""

    async with open_aging_context(tmp_path) as context:
        await _register(context, tmp_path, "watch")
        subscription = SubscriptionId("watch")
        rounds = iter(range(100))

        async def ends(outcome: CodeRunOutcome, *, started: bool = True) -> object:
            firing = await _fire(context, "watch", f"round-{next(rounds)}")
            claim = await _claim(context, await _submit(context, firing))
            await _settle(context, claim, outcome, started=started, limit=3)
            return context.state.events.require(subscription).hold

        async def resume() -> None:
            await context.ask(
                f"resume-{next(rounds)}",
                RESUME_EVENT_SUBSCRIPTION,
                ResumeEventSubscription(
                    subscription_id=subscription,
                    event_message_id=MessageId(f"resumed-{next(rounds)}"),
                    schedule_message_id=None,
                    occurred_at=context.tick(),
                ),
            )

        failed, unknown = CodeRunOutcome.FAILED, CodeRunOutcome.INTERRUPTED
        for _ in range(10):
            assert await ends(CodeRunOutcome.SUCCEEDED) is None
        assert [await ends(failed) for _ in range(2)] == [None, None]
        assert await ends(CodeRunOutcome.SUCCEEDED) is None
        assert [await ends(failed) for _ in range(2)] == [None, None]
        # Neither a success nor a failure.
        assert await ends(CodeRunOutcome.CANCELLED) is None
        assert await ends(failed) is SubscriptionHoldReason.CONSECUTIVE_FAILURES
        await resume()
        assert await ends(failed) is None
        # Code that never ran did nothing that could be unknown.
        assert await ends(unknown, started=False) is None
        assert await ends(CodeRunOutcome.SUCCEEDED) is None
        assert await ends(unknown) is SubscriptionHoldReason.OUTCOME_UNKNOWN
        await resume()
        assert await ends(CodeRunOutcome.SUCCEEDED) is None


def _raw_history(database: Path) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(database)) as connection:
        return connection.execute("SELECT * FROM message_log ORDER BY seq").fetchall()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "upgrade_from_v5", (False, True), ids=("current", "upgrade-v5")
)
async def test_held_firing_waits_while_another_subscription_dispatches(
    tmp_path: Path, upgrade_from_v5: bool
) -> None:
    database = tmp_path / "domain.db"
    async with open_aging_context(tmp_path) as context:
        await _register(context, tmp_path, "held")
        await _register(context, tmp_path, "active")
        await _register(context, tmp_path, "replaced")
        first = await _fire(context, "held", "first")
        await _settle(context, await _claim(context, await _submit(context, first)))
        second = await _fire(context, "held", "second")
        # Exercise the retained identity from before CodeRuns acquired short IDs.
        running = await _claim(context, await _submit(context, second, legacy=True))
        held = await _fire(context, "held", "third")
        await _settle(context, running)
        assert (
            context.state.events.require(SubscriptionId("held")).hold
            is SubscriptionHoldReason.CONSECUTIVE_FAILURES
        )
        active = await _fire(context, "active", "fourth")
        assert context.state.pending_event_firings == (held, active)
        assert dispatchable_firings(context.state) == (active,)
        await _submit(context, active)
        later = await _fire(context, "active", "fifth")
        assert context.state.pending_event_firings == (held, later)
        obsolete = await _fire(context, "replaced", "obsolete")
        original = context.state.events.require(SubscriptionId("replaced")).subscription
        for index, action in enumerate(
            (
                EventFunctionAction(
                    name="handle", code="async def handle(event):\n    return 99"
                ),
                _ACTION,
            )
        ):
            await context.ask(
                f"replace-{index}",
                UPDATE_EVENT_SUBSCRIPTION,
                UpdateEventSubscription(
                    subscription=original.model_copy(update={"action": action}),
                    event_message_id=MessageId(f"replacement-{index}"),
                    cancel_schedule_message_id=None,
                    register_schedule_message_id=None,
                    occurred_at=context.tick(),
                ),
            )
        assert obsolete not in context.state.pending_event_firings
        assert context.state.pending_event_firings == (held, later)

    history = _raw_history(database)
    if upgrade_from_v5:
        with closing(sqlite3.connect(database)) as connection, connection:
            remove_pending_event_projection(connection)
            connection.execute("PRAGMA user_version = 5")
        assert read_store_generation(database) == 5
        publish_message_log_upgrade(
            database, plan=plan_message_log_generation(database)
        )

    async with open_aging_context(tmp_path, reopen=True) as context:
        assert read_store_generation(database) == CURRENT_MESSAGE_LOG_GENERATION
        assert _raw_history(database) == history
        assert context.state.pending_event_firings == (held, later)
        assert dispatchable_firings(context.state) == (later,)
        with pytest.raises(EventFiringDispatchRefused):
            await _submit(context, held)
        await _submit(context, later)
        assert context.state.pending_event_firings == (held,)
        await context.ask(
            "resume-held",
            RESUME_EVENT_SUBSCRIPTION,
            ResumeEventSubscription(
                subscription_id=SubscriptionId("held"),
                event_message_id=MessageId("resumed-held"),
                schedule_message_id=None,
                occurred_at=context.tick(),
            ),
        )
        assert dispatchable_firings(context.state) == (held,)
        await _submit(context, held)
        assert not context.state.pending_event_firings
        assert context.state.events.require(SubscriptionId("held")).fire_count == 3
        assert context.state.events.require(SubscriptionId("active")).fire_count == 2
        assert len(context.state.code_runs.records) == 5
        discarded = await _fire(context, "active", "discarded")
        await context.ask(
            "cancel-active",
            CANCEL_EVENT_SUBSCRIPTION,
            CancelEventSubscription(
                subscription_id=SubscriptionId("active"),
                event_message_id=MessageId("cancelled-active"),
                schedule_message_id=None,
                occurred_at=context.tick(),
            ),
        )
        assert discarded not in context.state.pending_event_firings
        assert len(context.state.code_runs.records) == 5
