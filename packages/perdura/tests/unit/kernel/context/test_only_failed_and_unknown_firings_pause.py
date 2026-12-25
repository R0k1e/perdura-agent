"""Failures in a row pause a subscription, and an unknown effect does at once."""

from itertools import count
from pathlib import Path

from helpers.context_store import CONTEXT, SOURCE, open_context_store
from helpers.conversation_rows import code_call
from helpers.python_values import encoded_python_value
from perdura.abi.execution.code_run_notify import CodeRunNotify
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    SyscallResult,
)
from perdura.abi.execution.syscall_wait import WAIT_ONLY_SYSCALLS
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSubscription,
    EventSubscriptionOrigin,
    SubscriptionHoldReason,
    SubscriptionId,
    TimerEverySource,
)
from perdura.abi.tool.effect import ToolEffect
from perdura.kernel.context.code_run_commands import CODE_RUN_COMMANDS
from perdura.kernel.context.code_run_definitions import SETTLE_CODE_RUN, SettleCodeRun
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunId,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunSubmission,
)
from perdura.kernel.context.events.models import EventSubscriptionRecord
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
        subscription=EventSubscription(
            subscription_id=_WATCH,
            owner_context_id=CONTEXT,
            source=TimerEverySource(seconds=1.0),
            filesystem_source=None,
            action=EventFunctionAction(
                name="look", code="async def look(event):\n    pass"
            ),
            origin=EventSubscriptionOrigin.AGENT,
        ),
        registered_message_id=MessageId("registered"),
    )
    store = await open_context_store(tmp_path / "domain.db", active)
    rounds = count(1)

    async def ends(
        outcome: CodeRunOutcome,
        *,
        call: str | None = None,
        effect: ToolEffect | None = None,
        settled: bool = False,
        **reported: object,
    ) -> SubscriptionHoldReason | None:
        name = f"round-{next(rounds)}"
        claim = CodeRunClaim(
            code_run_id=CodeRunId(name),
            context_id=CONTEXT,
            claim_id=MessageId(f"claim-{name}"),
        )
        submission = CodeRunSubmission(
            code_run_id=claim.code_run_id,
            context_id=CONTEXT,
            subscription_id=_WATCH,
            canonical_code="await look(event)",
            inputs=CodeRuntimePreparation(args=encoded_python_value({})),
            notify=CodeRunNotify.NEVER,
        )
        await store.step(lambda tx: tx.put(submission, claim))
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
        assert record is not None
        # The Agent hears of a pause, whatever the subscription told it before.
        assert (told is not None) is (record.hold is not None)
        return record.hold

    async def resume() -> None:
        await store.step(lambda tx: tx.put(active))

    for _ in range(10):
        assert await ends(_SUCCEEDED) is None
    assert [await ends(_FAILED) for _ in range(2)] == [None, None]
    assert await ends(_SUCCEEDED) is None
    assert [await ends(_FAILED) for _ in range(2)] == [None, None]
    # Neither a success nor a failure, however many come between.
    for _ in range(10):
        assert await ends(CodeRunOutcome.CANCELLED) is None
    assert await ends(_FAILED) is SubscriptionHoldReason.CONSECUTIVE_FAILURES
    await resume()
    assert await ends(_FAILED) is None
    assert await ends(_SUCCEEDED) is None

    # Interrupted code that cannot have left an unknown change failed once.
    assert await ends(_STOPPED, started=False) is None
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
    await store.log.close()
