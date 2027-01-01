"""Failures in a row pause a subscription, and an unknown effect does at once."""

from itertools import count
from pathlib import Path

from helpers.context_store import CONTEXT, SOURCE, open_context_store
from helpers.conversation_rows import code_call
from helpers.event_rows import EVENT_COMMANDS
from helpers.python_values import encoded_python_value
from perdura.abi.execution.code_run_notify import CodeRunNotify
from perdura.abi.execution.handle_work import HandleWorkTimedOut
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationOutcomeCertainty,
    OperationPhase,
    SyscallResult,
)
from perdura.abi.execution.syscall_wait import WAIT_ONLY_SYSCALLS
from perdura.abi.plugin.events import (
    RESUME_EVENT_SUBSCRIPTION,
    EventFunctionAction,
    EventSubscriptionOrigin,
    ResumeEventSubscription,
    SubscriptionHoldReason,
    SubscriptionId,
    TimerEverySource,
)
from perdura.abi.tool.effect import ToolEffect
from perdura.infra.runtime.effects.outcomes import work_timed_out_error
from perdura.kernel.context.code_run_commands import CODE_RUN_COMMANDS
from perdura.kernel.context.code_run_definitions import SETTLE_CODE_RUN, SettleCodeRun
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunId,
    CodeRunOutcome,
    CodeRunRecord,
    CodeRunSettlement,
    CodeRunSubmission,
)
from perdura.kernel.context.events.firing_rows import last_judged_firing
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    HeldSubscription,
    event_action_id,
)
from perdura.kernel.context.rows import INPUT, SUBSCRIPTION
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import MessageId, OccurredAt

_WATCH = SubscriptionId("watch")
_FAILED, _STOPPED = CodeRunOutcome.FAILED, CodeRunOutcome.INTERRUPTED
_SUCCEEDED = CodeRunOutcome.SUCCEEDED


async def test_only_failed_and_unknown_firings_pause_a_subscription(
    tmp_path: Path,
) -> None:
    """A success resets the count, a pause starts a new one, unknown pauses at once."""

    active = EventSubscriptionRecord(
        subscription=HeldSubscription(
            subscription_id=_WATCH,
            owner_context_id=CONTEXT,
            source=TimerEverySource(seconds=1.0),
            filesystem_source=None,
            action=event_action_id(
                EventFunctionAction(
                    name="look", code="async def look(event):\n    pass"
                )
            ),
            origin=EventSubscriptionOrigin.AGENT,
        ),
        registered_message_id=MessageId("registered"),
        registered_at=OccurredAt(1.0),
    )
    store = await open_context_store(tmp_path / "domain.db", active)
    rounds = count(1)
    resumes = count(1)

    async def begins() -> CodeRunClaim:
        number = next(rounds)
        claim = CodeRunClaim(
            code_run_id=CodeRunId(f"round-{number}"),
            context_id=CONTEXT,
            claim_id=MessageId(f"claim-round-{number}"),
        )
        submission = CodeRunSubmission(
            code_run_id=claim.code_run_id,
            context_id=CONTEXT,
            subscription_id=_WATCH,
            canonical_code="await look(event)",
            inputs=CodeRuntimePreparation(args=encoded_python_value({})),
            notify=CodeRunNotify.NEVER,
        )
        record = CodeRunRecord(
            seq=number,
            code_run_id=claim.code_run_id,
            submitted_message_id=MessageId(f"round-{number}-submitted"),
            submitted_at=OccurredAt(1.0),
            origin=submission.origin,
            subscription_id=_WATCH,
        )
        await store.step(lambda tx: tx.put(submission, record, claim))
        return claim

    async def ends(
        outcome: CodeRunOutcome,
        *,
        claim: CodeRunClaim | None = None,
        call: str | None = None,
        effect: ToolEffect | None = None,
        settled: bool = False,
        timed_out: bool = False,
        started: bool = True,
        **reported: object,
    ) -> SubscriptionHoldReason | None:
        claim = claim or await begins()
        name = str(claim.code_run_id)
        before = await store.read(lambda rows: rows.get(SUBSCRIPTION, str(_WATCH)))
        if call is not None:
            made = code_call(name, call, {})
            fields = {
                **dict(made),
                "request": made.request.model_copy(update={"tool_effect": effect}),
            }
            if settled:
                fields |= {
                    "phase": OperationPhase.SETTLED,
                    "outcome": OperationOutcome.SUCCEEDED,
                    "terminal_message_id": MessageId(f"{name}:ended"),
                    "terminal_at": OccurredAt(2.0),
                    "result": SyscallResult(value=None),
                }
            if timed_out:
                fields |= {
                    "phase": OperationPhase.SETTLED,
                    "started_at": OccurredAt(1.5) if started else None,
                    "outcome": OperationOutcome.TIMED_OUT,
                    "terminal_message_id": MessageId(f"{name}:ended"),
                    "terminal_at": OccurredAt(2.0),
                    "error": work_timed_out_error(
                        HandleWorkTimedOut(
                            None,
                            None,
                            certainty=OperationOutcomeCertainty.MAY_HAVE_RUN
                            if started
                            else OperationOutcomeCertainty.NOT_STARTED,
                        ),
                        operation_id=made.operation_id,
                    ),
                }
            operation = NativeOperationRecord.model_validate(fields)
            await store.step(lambda tx: tx.put(operation))
        message_id = MessageId(f"{name}-settled")
        await store.run(
            CODE_RUN_COMMANDS,
            SETTLE_CODE_RUN,
            SettleCodeRun(
                settlement=CodeRunSettlement.model_validate(
                    {"claim": claim, "outcome": outcome, **reported}
                ),
                progress_limit=3,
                message_id=message_id,
                occurred_at=OccurredAt(3.0),
                source=SOURCE,
            ),
            command_id=f"{name}-settle",
        )
        record, told = await store.read(
            lambda rows: (
                rows.get(SUBSCRIPTION, str(_WATCH)),
                rows.get(INPUT, str(message_id)),
            )
        )
        assert before is not None
        assert record is not None
        # The Agent hears of a pause, whatever the subscription told it before.
        assert (told is not None) is (before.hold is not record.hold)
        return record.hold

    async def resume() -> None:
        number = next(resumes)
        await store.run(
            EVENT_COMMANDS,
            RESUME_EVENT_SUBSCRIPTION,
            ResumeEventSubscription(
                subscription_id=_WATCH,
                event_message_id=MessageId(f"resumed-{number}"),
                schedule_message_id=MessageId(f"resumed-{number}-timer"),
                occurred_at=OccurredAt(3.0),
            ),
            command_id=f"resume-{number}",
        )

    async def judged() -> CodeRunSettlement | None:
        return await store.read(lambda rows: last_judged_firing(rows, _WATCH))

    for _ in range(10):
        assert await ends(_SUCCEEDED) is None
    assert [await ends(_FAILED) for _ in range(2)] == [None, None]
    assert await ends(_SUCCEEDED) is None
    assert [await ends(_FAILED) for _ in range(2)] == [None, None]
    # Neither a success nor a failure, however many come between.
    for _ in range(10):
        assert await ends(CodeRunOutcome.CANCELLED) is None
    beside = [await begins() for _ in range(5)]
    assert await ends(_FAILED) is SubscriptionHoldReason.CONSECUTIVE_FAILURES
    paused_it = await judged()
    assert paused_it is not None and paused_it.progress_limited
    # Firings that ran beside the one that paused end after it. They count for
    # nothing, before the resume and after it: the pause keeps its cause, and
    # the series of the resume holds only firings that began after it.
    for outcome in (_FAILED, _SUCCEEDED):
        assert (
            await ends(outcome, claim=beside.pop())
            is SubscriptionHoldReason.CONSECUTIVE_FAILURES
        )
        assert await judged() == paused_it
    await resume()
    assert await ends(_FAILED, claim=beside.pop()) is None
    assert await ends(_FAILED) is None
    assert await ends(_FAILED, claim=beside.pop()) is None
    assert await ends(_FAILED) is None
    assert await ends(_SUCCEEDED, claim=beside.pop()) is None
    assert await ends(_FAILED) is SubscriptionHoldReason.CONSECUTIVE_FAILURES
    await resume()

    # An unknown effect beside the pause is the graver reason and replaces it.
    beside = [await begins() for _ in range(2)]
    assert [await ends(_FAILED) for _ in range(2)] == [None, None]
    assert await ends(_FAILED) is SubscriptionHoldReason.CONSECUTIVE_FAILURES
    unknown = SubscriptionHoldReason.OUTCOME_UNKNOWN
    lost = beside.pop()
    assert await ends(_STOPPED, claim=lost, call="mail.send") is unknown
    assert await ends(_FAILED, claim=beside.pop()) is unknown
    kept = await judged()
    assert kept is not None and kept.claim == lost
    await resume()
    assert await ends(_SUCCEEDED) is None

    # Interrupted code that cannot have left an unknown change failed once.
    assert await ends(_STOPPED) is None
    assert await ends(_STOPPED) is None
    assert await ends(_SUCCEEDED) is None
    assert await ends(_STOPPED, call="mail.list", effect=ToolEffect.OBSERVE) is None
    assert await ends(_STOPPED, call=min(WAIT_ONLY_SYSCALLS)) is None
    assert await ends(_SUCCEEDED) is None
    assert (
        await ends(_STOPPED, call="mail.send", effect=ToolEffect.MUTATE, settled=True)
        is None
    )
    assert await ends(_FAILED) is None
    assert await ends(_STOPPED) is SubscriptionHoldReason.CONSECUTIVE_FAILURES
    await resume()

    # An orderly stop ended the firing and its call: no failure, no reset.
    assert [await ends(_FAILED) for _ in range(2)] == [None, None]
    assert (
        await ends(
            _STOPPED, call="mail.send", effect=ToolEffect.MUTATE, stopped_by_host=True
        )
        is None
    )
    assert await ends(_FAILED) is SubscriptionHoldReason.CONSECUTIVE_FAILURES
    await resume()

    # A started call without a known end pauses at once, declared or not.
    for effect in (ToolEffect.MUTATE, None):
        assert await ends(_FAILED) is None
        assert await ends(_FAILED) is None
        assert (
            await ends(_STOPPED, call="mail.send", effect=effect)
            is SubscriptionHoldReason.OUTCOME_UNKNOWN
        )
        await resume()

    # So does one its own limit ended while it ran, not one it kept from running.
    assert await ends(_STOPPED, call="shell.spawn", timed_out=True) is unknown
    await resume()
    assert (
        await ends(_STOPPED, call="shell.spawn", timed_out=True, started=False) is None
    )
    await store.log.close()
