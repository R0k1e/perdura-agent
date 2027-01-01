"""What the start of a Context does with the calls its last Host left open."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.run_owned_operations import im_setup_lifecycle_id
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.app.recorded_operation import RecordedOperationRecovery
from perdura.kernel.context.code_run_state import CodeRunClaim
from perdura.kernel.context.rows import INPUT
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    RecordOperation,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.primitive.identities import ContextId, MessageId, OccurredAt, OperationId

_REQUESTED = OperationPhase.REQUEST_COMMITTED


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[LivedContext]:
    held = await open_lived_context(tmp_path / "domain.db")
    try:
        yield held
    finally:
        await held.close()


async def test_a_call_that_had_started_ends_with_an_unknown_outcome(
    context: LivedContext,
) -> None:
    call = await context.calls(await context.runs("code"), "web.request", {})

    await _starts_again(context)

    ended = await context.call(call.operation_id)
    assert ended.outcome is OperationOutcome.OUTCOME_UNKNOWN
    assert ended.error is not None
    assert ended.error.code == "terminal_outcome_unavailable"


async def test_the_second_start_finds_nothing_left_to_end(
    context: LivedContext,
) -> None:
    await context.calls(await context.runs("code"), "web.request", {})
    await _starts_again(context)
    sent = len(context.submitted)

    await _starts_again(context)

    assert len(context.submitted) == sent


async def test_a_call_its_live_owner_holds_is_left_alone(
    context: LivedContext,
) -> None:
    call = await context.calls(await context.runs("code"), "web.request", {})

    await RecordedOperationRecovery(
        context, owns_live_operation=lambda held: held == call.operation_id
    ).catch_up(context.store.context_id)

    assert await context.call(call.operation_id) == call


async def test_a_call_that_waits_for_an_approval_goes_on_after_its_code_ended(
    context: LivedContext,
) -> None:
    claim = await context.runs("code")
    call = await context.calls(claim, "web.request", {}, phase=_REQUESTED)
    await context.asks(call, MessageId("card"))
    await context.ends(claim)

    await _starts_again(context)

    held = await context.call(call.operation_id)
    assert held.phase is OperationPhase.REQUEST_COMMITTED
    assert held.authorization is not None


async def test_a_wait_of_a_paused_context_ends_without_running(
    context: LivedContext,
) -> None:
    call = await context.calls(
        await context.runs("code"), "web.request", {}, phase=_REQUESTED
    )
    await context.asks(call, MessageId("card"))
    await context.pauses()

    await _starts_again(context)

    ended = await context.call(call.operation_id)
    assert ended.outcome is OperationOutcome.CANCELLED


@pytest.mark.parametrize(
    ("deadline", "outcome"),
    [
        (None, None),
        (OccurredAt(1_000.0), None),
        (OccurredAt(4.0), OperationOutcome.TIMED_OUT),
    ],
)
async def test_a_call_that_never_started_ends_only_at_its_deadline(
    context: LivedContext, deadline: OccurredAt | None, outcome: OperationOutcome | None
) -> None:
    identity = await _requested(context, await context.runs("code"), deadline)
    context.time = 50.0

    await _starts_again(context)

    assert (await context.call(identity)).outcome is outcome


@pytest.mark.parametrize(
    ("account_exists", "outcome"),
    [(True, OperationOutcome.SUCCEEDED), (False, OperationOutcome.FAILED)],
)
async def test_a_lost_setup_ends_by_whether_its_account_exists(
    context: LivedContext, account_exists: bool, outcome: OperationOutcome
) -> None:
    call = await context.calls(
        await context.runs("code"),
        "im.setup.lifecycle",
        {
            "kind": "im_setup_lifecycle",
            "session_id": "session",
            "platform": "slack",
            "name": "main",
        },
    )

    async def exists(_context: ContextId, _platform: str, _name: str) -> bool:
        return account_exists

    await RecordedOperationRecovery(context, setup_account_exists=exists).catch_up(
        context.store.context_id
    )

    assert (await context.call(call.operation_id)).outcome is outcome


@pytest.mark.parametrize(
    ("account_exists", "outcome"),
    [(True, OperationOutcome.SUCCEEDED), (False, OperationOutcome.FAILED)],
)
async def test_a_lost_round_finds_its_session_on_the_operation_it_opened(
    context: LivedContext, account_exists: bool, outcome: OperationOutcome
) -> None:
    """The code asked for an account; only the session's own row names the login."""

    claim = await context.runs("code")
    call = await context.calls(
        claim,
        "im.setup.begin",
        {"platform": "slack", "name": "main", "scope": "context"},
        phase=_REQUESTED,
    )
    at = OccurredAt(context.time + 1.0)
    await context.happens(
        RECORD_OPERATION,
        RecordOperation(
            operation_id=call.operation_id,
            occurred_at=at,
            started=RecordSyscallExecutionStarted(
                operation_id=call.operation_id,
                message_id=MessageId("round-started"),
                occurred_at=at,
                returned_handle=True,
            ),
        ),
    )
    session = im_setup_lifecycle_id(call.operation_id)
    await context.happens(
        RECORD_OPERATION,
        RecordOperation(
            operation_id=session,
            occurred_at=at,
            request=RecordSyscallRequest(
                operation_id=session,
                context_id=context.store.context_id,
                run_id=None,
                origin=call.origin,
                request=SyscallRequest(
                    name=SyscallName("im.setup.lifecycle"),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={
                        "kind": "im_setup_lifecycle",
                        "session_id": "session",
                        "platform": "slack",
                        "name": "main",
                    },
                ),
                message_id=MessageId("session-requested"),
                occurred_at=at,
                deadline_at=None,
                host_handle_source_operation_id=call.operation_id,
            ),
            started=RecordSyscallExecutionStarted(
                operation_id=session,
                message_id=MessageId("session-started"),
                occurred_at=at,
            ),
        ),
    )

    async def exists(_context: ContextId, platform: str, name: str) -> bool:
        assert (platform, name) == ("slack", "main")
        return account_exists

    await RecordedOperationRecovery(context, setup_account_exists=exists).catch_up(
        context.store.context_id
    )

    ended = await context.call(call.operation_id)
    assert ended.outcome is outcome
    assert (await context.call(session)).outcome is outcome
    if account_exists:
        assert ended.result is not None
        value = ended.result.value
        assert isinstance(value, dict)
        assert (value["session_id"], value["status"]) == ("session", "completed")
    else:
        assert ended.error is not None
        assert ended.error.code == "im_setup_host_restarted"
        assert ended.error.details["session_id"] == "session"


async def test_settling_an_outlived_executing_call_wakes_the_waiting_owner(
    context: LivedContext,
) -> None:
    claim = await context.runs("code")
    call = await context.calls(claim, "web.request", {}, phase=_REQUESTED)
    await context.asks(call, MessageId("card"))
    at = OccurredAt(context.time + 1.0)
    await context.happens(
        RECORD_OPERATION,
        RecordOperation(
            operation_id=call.operation_id,
            occurred_at=at,
            started=RecordSyscallExecutionStarted(
                operation_id=call.operation_id,
                message_id=MessageId("started-after-approval"),
                occurred_at=at,
            ),
        ),
    )
    await context.ends(claim)
    before = await context.read(lambda rows: tuple(rows.all(INPUT)))

    await _starts_again(context)

    ended = await context.call(call.operation_id)
    assert ended.outcome is OperationOutcome.OUTCOME_UNKNOWN
    after = await context.read(lambda rows: tuple(rows.all(INPUT)))
    added = [entry for entry in after if entry not in before]
    assert len(added) == 1
    assert added[0].claimed_by is None


async def _starts_again(context: LivedContext) -> None:
    await RecordedOperationRecovery(context).catch_up(context.store.context_id)


async def _requested(
    context: LivedContext, claim: CodeRunClaim, deadline: OccurredAt | None
) -> OperationId:
    identity, at = OperationId("late"), OccurredAt(context.time + 1.0)
    await context.happens(
        RECORD_OPERATION,
        RecordOperation(
            operation_id=identity,
            occurred_at=at,
            request=RecordSyscallRequest(
                operation_id=identity,
                context_id=context.store.context_id,
                run_id=None,
                origin=CodeRunOperationOrigin(claim_message_id=claim.claim_id),
                request=SyscallRequest(
                    name=SyscallName("web.request"),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={},
                ),
                message_id=MessageId("late:requested"),
                occurred_at=at,
                deadline_at=deadline,
                host_handle_source_operation_id=None,
            ),
        ),
    )
    return identity
