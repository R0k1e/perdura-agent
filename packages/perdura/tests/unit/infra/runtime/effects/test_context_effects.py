"""A call of code starts under authority, runs once and has one end."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_store import CONTEXT
from helpers.lived_context import (
    CONTEXT_COMMANDS,
    LivedContext,
    open_lived_context,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.handle_work import (
    EffectEntry,
    HandleWork,
    PreparedHandleWork,
)
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationAuthorization,
    OperationAuthorizationState,
    OperationOutcome,
    OperationPhase,
    RecordedSyscallCancelled,
    RecordedSyscallFailure,
    RecordedSyscallOutcome,
    RecordedSyscallOutcomeUnknown,
    RecordedSyscallSuccess,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.execution.syscall_wait import bind_wait_abandonment
from perdura.abi.execution.tool_outcome import (
    TOOL_OUTCOME_ARGUMENT,
    TOOL_OUTCOME_SYSCALL,
    ToolReturned,
)
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import MessageAuthority
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.effects.runner import CarryOut, ContextEffects
from perdura.infra.runtime.effects.running import RunningEffects
from perdura.infra.runtime.effects.unrecorded import UnrecordedCall, unrecorded_call
from perdura.infra.runtime.execution.pre_effect_authorization import (
    authorization_note_command,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
)
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.messaging.rows import RowPage
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    RecordOperation,
    RecordSyscallRequest,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    StepId,
)
from pydantic import BaseModel, ConfigDict

pytestmark = pytest.mark.anyio

_CALL = OperationId("o_call")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@dataclass
class _Contexts:
    """One Context whose code runs, read and written as its owner does."""

    lived: LivedContext
    claim: CodeRunClaim
    commands: list[RecordOperation] = field(default_factory=list)

    @property
    def origin(self) -> CodeRunOperationOrigin:
        return CodeRunOperationOrigin(claim_message_id=self.claim.claim_id)

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        assert context_id == CONTEXT
        call = unrecorded_call()
        return await self.lived.store.read(
            lambda rows: question(
                rows
                if call is None
                else rows.seen_through(lambda stored: call.view(CONTEXT, stored))
            )
        )

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        del deadline
        assert (context_id, command.name) == (CONTEXT, RECORD_OPERATION)
        committed = await self.lived.store.run(
            dict(CONTEXT_COMMANDS),
            command.name,
            command.data,
            command_id=str(command.command_id),
        )
        self.commands.append(RecordOperation.model_validate(command.data))
        return committed.receipt

    async def row(self) -> NativeOperationRecord | None:
        return await self.lived.store.read(lambda rows: rows.get(OPERATION, _CALL))

    @property
    def ends(self) -> int:
        return sum(command.end is not None for command in self.commands)


@pytest.fixture
async def contexts(tmp_path: Path) -> AsyncIterator[_Contexts]:
    lived = await open_lived_context(tmp_path / "domain.db")
    yield _Contexts(lived, await lived.runs("code"))
    await lived.close()


class _Values:
    """A repository no short text of these tests reaches."""


async def _nothing() -> None:
    """What happens before most calls start."""


@dataclass
class _Call:
    """What the call does, and how often its effect was entered."""

    effect: Callable[[], Awaitable[JsonValue]]
    before_start: Callable[[], Awaitable[None]] = _nothing
    entered: int = 0

    async def __call__(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: CodeRunOperationOrigin,
        entry: EffectEntry,
    ) -> RecordedSyscallOutcome:
        assert operation_id == _CALL
        await self.before_start()
        await entry.start(None)
        self.entered += 1
        return RecordedSyscallSuccess(result=SyscallResult(value=await self.effect()))


class _Input(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


@dataclass
class _HandleCall(_Call):
    """A call that hands its Handle over before it does its effect."""

    async def __call__(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: CodeRunOperationOrigin,
        entry: EffectEntry,
    ) -> RecordedSyscallOutcome:
        async def begin(_ctx: object) -> HandleWork:
            return HandleWork(handle={"token": "t"}, run=self.effect)

        prepared = PreparedHandleWork(
            provider_input=_Input(), begin=begin, requirements=(), timeout_seconds=9.0
        )
        await entry.start(prepared)
        self.entered += 1
        entry.hand_over(HandleWork(handle={"token": "t"}, run=self.effect))
        return RecordedSyscallSuccess(result=SyscallResult(value=await self.effect()))


def _effects(
    contexts: _Contexts, call: CarryOut, running: RunningEffects | None = None
) -> ContextEffects:
    return ContextEffects(
        context_id=CONTEXT,
        contexts=contexts,
        running=RunningEffects() if running is None else running,
        carry_out=call,
        registry=PluginRegistry(),
        grants=HostApprovalGrants(),
        values=_Values(),
        clock=lambda: OccurredAt(1.0),
    )


def _request(
    contexts: _Contexts, name: str = "tool.answer", arguments: JsonObject | None = None
) -> SandboxSyscallRequest:
    return SandboxSyscallRequest(
        operation_id=_CALL,
        step_id=StepId(str(contexts.claim.claim_id)),
        code_run_origin=contexts.origin,
        deadline_at=None,
        name=SyscallName(name),
        tool_name=None,
        arguments={"question": "life"} if arguments is None else arguments,
    )


def _value(reply: SandboxSyscallReply) -> JsonValue:
    assert isinstance(reply.outcome, RecordedSyscallSuccess), reply.outcome
    return reply.outcome.result.value


async def _answer() -> JsonValue:
    return {"answer": 42}


async def test_a_call_is_two_commits_and_a_repeat_runs_nothing(
    contexts: _Contexts,
) -> None:
    call = _Call(_answer)
    effects = _effects(contexts, call)

    first = await effects(_request(contexts))
    again = await effects(_request(contexts))

    assert _value(first) == {"answer": 42}
    assert again == first
    assert call.entered == 1
    assert len(contexts.commands) == 2
    assert contexts.ends == 1


async def test_an_id_answers_only_the_call_it_was_given_to(contexts: _Contexts) -> None:
    call = _Call(_answer)
    effects = _effects(contexts, call)
    await effects(_request(contexts))

    with pytest.raises(ValueError, match="belongs to another call"):
        await effects(_request(contexts, "tool.other"))
    assert call.entered == 1


def _report(contexts: _Contexts, returned: JsonValue) -> SandboxSyscallRequest:
    outcome = ToolReturned(value=returned).model_dump(mode="json")
    return _request(
        contexts, TOOL_OUTCOME_SYSCALL, {TOOL_OUTCOME_ARGUMENT: outcome}
    ).model_copy(update={"tool_name": "answer"})


async def test_a_tool_outcome_is_one_commit(contexts: _Contexts) -> None:
    call = _Call(_answer)
    returned = {"signature": "await shell.new_session() -> ShellSessionHandle"}
    reply = await _effects(contexts, call)(_report(contexts, returned))

    # The report is the call's own result, so nothing in it is its own secret.
    assert _value(reply) == returned
    assert call.entered == 0
    assert (len(contexts.commands), contexts.ends) == (1, 1)


async def test_a_tool_outcome_states_its_value_once(contexts: _Contexts) -> None:
    effects = _effects(contexts, _Call(_answer))
    first = await effects(_report(contexts, "the only copy"))

    (command,) = contexts.commands
    assert command.model_dump_json().count("the only copy") == 1
    assert await effects(_report(contexts, "the only copy")) == first
    with pytest.raises(ValueError, match="belongs to another call"):
        await effects(_report(contexts, "another value"))
    assert len(contexts.commands) == 1


async def _pause(contexts: _Contexts) -> None:
    await contexts.lived.pauses()


async def _close(contexts: _Contexts) -> None:
    await contexts.lived.asked_to_close()


async def _give_a_new_goal(contexts: _Contexts) -> None:
    await contexts.lived.is_told("Do something else.")


async def _end_the_code(contexts: _Contexts) -> None:
    await contexts.lived.ends(contexts.claim)


_LOSSES = [_pause, _close, _give_a_new_goal, _end_the_code]


@pytest.mark.parametrize(
    ("code", "outcome"),
    [
        ("session_closed", OperationOutcome.CANCELLED),
        ("authorization_cancelled", OperationOutcome.OUTCOME_UNKNOWN),
    ],
)
async def test_only_a_cancelled_card_makes_started_work_unknown(
    contexts: _Contexts, code: str, outcome: OperationOutcome
) -> None:
    """A driver that closed its own session knows the work was cancelled."""

    async def cancelled(
        _request: SyscallRequest, *, entry: EffectEntry, **_call: object
    ) -> RecordedSyscallOutcome:
        await entry.start(None)
        return RecordedSyscallCancelled(
            error=SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode(code),
                developer=DeveloperDiagnostic(summary="closed"),
                agent_sentence="The session was closed.",
                details={},
            )
        )

    await _effects(contexts, cancelled)(_request(contexts))

    row = await contexts.row()
    assert row is not None
    assert row.outcome is outcome


async def test_a_wait_that_fails_tells_the_code_its_own_reason(
    contexts: _Contexts,
) -> None:
    async def ended() -> None:
        raise ValueError("The Handle names no work")

    with bind_wait_abandonment(anyio.Event()):
        reply = await _effects(contexts, _Call(_answer, before_start=ended))(
            _request(contexts, "operation.result.read")
        )

    assert isinstance(reply.outcome, RecordedSyscallFailure)
    assert "The Handle names no work" in reply.outcome.error.agent_sentence


async def test_a_limit_the_work_keeps_itself_is_recorded(contexts: _Contexts) -> None:
    async def limited(
        _request: SyscallRequest, *, entry: EffectEntry, **_call: object
    ) -> RecordedSyscallOutcome:
        async def begin(_ctx: object) -> HandleWork:
            raise AssertionError("The runner does not begin the work itself")

        await entry.start(
            PreparedHandleWork(
                provider_input=_Input(),
                begin=begin,
                requirements=(),
                kept_timeout_seconds=9.0,
            )
        )
        return RecordedSyscallSuccess(result=SyscallResult(value=None))

    await _effects(contexts, limited)(_request(contexts))

    row = await contexts.row()
    assert row is not None
    assert row.deadline_at == OccurredAt(10.0)


@pytest.mark.parametrize("lose", _LOSSES)
async def test_a_call_that_lost_its_source_never_starts(
    contexts: _Contexts,
    lose: Callable[[_Contexts], Awaitable[None]],
) -> None:
    call = _Call(_answer, before_start=lambda: lose(contexts))
    reply = await _effects(contexts, call)(_request(contexts))

    assert call.entered == 0
    row = await contexts.row()
    assert row is None or row.phase is OperationPhase.REQUEST_COMMITTED
    # Nothing of it was written, so the code reads that it did not start.
    assert isinstance(reply.outcome, RecordedSyscallCancelled), reply.outcome


@pytest.mark.parametrize("started", [False, True])
async def test_an_unexplained_error_is_unknown_only_once_the_effect_began(
    contexts: _Contexts,
    started: bool,
) -> None:
    async def fail() -> JsonValue:
        raise RuntimeError("provider unavailable")

    async def fail_early() -> None:
        raise RuntimeError("provider unavailable")

    call = _Call(fail) if started else _Call(_answer, before_start=fail_early)
    reply = await _effects(contexts, call)(_request(contexts))

    row = await contexts.row()
    assert row is not None
    assert row.outcome is (
        OperationOutcome.OUTCOME_UNKNOWN if started else OperationOutcome.FAILED
    )
    if started:
        assert isinstance(reply.outcome, RecordedSyscallOutcomeUnknown)
        assert "provider unavailable" not in reply.outcome.error.agent_sentence
    assert contexts.ends == 1


async def test_a_secret_argument_reaches_the_effect_and_no_record(
    contexts: _Contexts,
) -> None:
    secret = "plain-secret"  # pragma: allowlist secret

    async def echo() -> JsonValue:
        return {"echoed": secret}

    reply = await _effects(contexts, _Call(echo))(
        _request(contexts, arguments={"secret_args": {"username": secret}})
    )

    assert _value(reply) == {"echoed": "<secret:agent-input>"}
    assert secret not in repr(contexts.commands)


async def test_a_caller_that_stops_waiting_stops_a_call_without_a_handle(
    contexts: _Contexts,
) -> None:
    held = asyncio.Event()

    async def wait() -> JsonValue:
        held.set()
        return await asyncio.get_running_loop().create_future()

    running = RunningEffects()
    waiting = asyncio.create_task(
        _effects(contexts, _Call(wait), running)(_request(contexts))
    )
    await held.wait()
    waiting.cancel()
    await asyncio.wait({waiting})

    # Nothing says what it did: whoever stopped the code settles the row.
    row = await contexts.row()
    assert row is not None and row.phase is OperationPhase.EXECUTING
    assert contexts.ends == 0
    assert not running.owns(CONTEXT, _CALL)


async def test_handed_over_work_ends_by_itself_after_its_code(
    contexts: _Contexts,
) -> None:
    finish = asyncio.Event()

    async def work() -> JsonValue:
        await finish.wait()
        return "done"

    running = RunningEffects()
    call = _HandleCall(work)
    effects = _effects(contexts, call, running)
    handle = await effects(_request(contexts))
    assert _value(handle) == {"operation_id": _CALL, "token": "t"}
    # A repeat is answered with the same Handle while the work runs.
    assert await effects(_request(contexts)) == handle
    await _end_the_code(contexts)

    finish.set()
    while running.owns(CONTEXT, _CALL):
        await asyncio.sleep(0)
    row = await contexts.row()
    assert row is not None and row.outcome is OperationOutcome.SUCCEEDED
    assert row.deadline_at == 10.0
    assert (call.entered, contexts.ends) == (1, 1)


@pytest.mark.parametrize("order", ["finish first", "stop first"])
@pytest.mark.parametrize("stop", ["cancel", "release", "cancel and release"])
async def test_stops_and_completion_leave_at_most_one_end(
    contexts: _Contexts, stop: str, order: str
) -> None:
    finish = asyncio.Event()

    async def work() -> JsonValue:
        await finish.wait()
        return "done"

    running = RunningEffects()
    await _effects(contexts, _HandleCall(work), running)(_request(contexts))
    if order == "finish first":
        finish.set()
    stops: list[Awaitable[object]] = []
    if "cancel" in stop:
        stops += [running.cancel(_CALL), running.cancel(_CALL)]
    if "release" in stop:
        stops.append(running.release_context(CONTEXT))
    told = await asyncio.gather(*stops)
    finish.set()

    row = await contexts.row()
    assert row is not None
    assert not running.owns(CONTEXT, _CALL)
    assert contexts.ends == (0 if row.outcome is None else 1)
    if row.outcome is None:
        # Only a release leaves the row to the Context's own stop.
        assert stop == "release"
    elif "cancel" in stop:
        cancelled = row.outcome is OperationOutcome.CANCELLED
        assert all(told[index] is cancelled for index in (0, 1))


async def test_finished_work_answers_a_late_cancel_with_no(contexts: _Contexts) -> None:
    running = RunningEffects()
    await _effects(contexts, _HandleCall(_answer), running)(_request(contexts))
    while running.owns(CONTEXT, _CALL):
        await asyncio.sleep(0)

    assert await running.cancel(_CALL) is False
    row = await contexts.row()
    assert row is not None and row.outcome is OperationOutcome.SUCCEEDED
    assert contexts.ends == 1


@dataclass
class _QueuedCall(_Call):
    """A call whose work waits in a queue; `leave` lets it go."""

    departs: asyncio.Event = field(default_factory=asyncio.Event)

    async def __call__(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: CodeRunOperationOrigin,
        entry: EffectEntry,
    ) -> RecordedSyscallOutcome:
        async def run() -> JsonValue:
            await self.departs.wait()
            await entry.start(None)
            self.entered += 1
            return await self.effect()

        async def queue(_ctx: object, _depart: object) -> HandleWork:
            raise AssertionError("This carrier runs the work itself")

        await entry.queue(
            PreparedHandleWork(
                provider_input=_Input(),
                queue=queue,
                requirements=(),
                timeout_seconds=9.0,
            )
        )
        entry.hand_over(HandleWork(handle={"token": "t"}, run=run))
        return RecordedSyscallSuccess(result=SyscallResult(value=await run()))


async def test_queued_work_starts_when_it_leaves_and_not_before(
    contexts: _Contexts,
) -> None:
    running = RunningEffects()
    call = _QueuedCall(_answer)
    reply = await _effects(contexts, call, running)(_request(contexts))

    assert _value(reply) == {"operation_id": _CALL, "token": "t"}
    row = await contexts.row()
    assert row is not None
    assert (row.phase, row.deadline_at) == (OperationPhase.REQUEST_COMMITTED, 10.0)
    # The code that asked is over; its Handle still stands for the work.
    await _end_the_code(contexts)

    call.departs.set()
    while running.owns(CONTEXT, _CALL):
        await asyncio.sleep(0)
    row = await contexts.row()
    assert row is not None
    assert (row.outcome, row.deadline_at) == (OperationOutcome.SUCCEEDED, 10.0)
    assert (call.entered, contexts.ends) == (1, 1)


@pytest.mark.parametrize("stop", ["cancel", "release", "close"])
async def test_queued_work_that_is_stopped_first_never_leaves(
    contexts: _Contexts, stop: str
) -> None:
    running = RunningEffects()
    call = _QueuedCall(_answer)
    await _effects(contexts, call, running)(_request(contexts))
    if stop == "cancel":
        assert await running.cancel(_CALL)
    elif stop == "release":
        await running.release_context(CONTEXT)
    else:
        await _close(contexts)
        call.departs.set()
    while running.owns(CONTEXT, _CALL):
        await asyncio.sleep(0)

    row = await contexts.row()
    assert row is not None
    assert call.entered == 0
    if stop == "cancel":
        assert row.outcome is OperationOutcome.CANCELLED
    else:
        # Nothing was sent, and the row still says so to whoever settles it.
        assert row.phase is OperationPhase.REQUEST_COMMITTED


async def test_the_note_of_an_approval_stands_on_the_request_of_its_own_call(
    contexts: _Contexts,
) -> None:
    unrecorded = UnrecordedCall(
        RecordSyscallRequest(
            host_handle_source_operation_id=None,
            context_id=CONTEXT,
            run_id=None,
            operation_id=_CALL,
            origin=contexts.origin,
            request=SyscallRequest(
                name=SyscallName("communication.channel.send"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={},
            ),
            message_id=MessageId("o_call:requested"),
            occurred_at=OccurredAt(8),
            deadline_at=None,
        )
    )

    def note(operation_id: OperationId) -> Command:
        return authorization_note_command(
            operation_id=operation_id,
            authorization=OperationAuthorization(
                state=OperationAuthorizationState.GRANTED,
                request_message_ids=(MessageId("card"),),
                goal_epoch=1,
            ),
            occurred_at=OccurredAt(9),
        )

    async def submit(context_id: ContextId, command: Command) -> AppendReceipt:
        return await contexts.submit(
            context_id, command, deadline=actor_test_deadline()
        )

    async def found_by() -> list[dict[str, str | None]]:
        """What each call is found by, in the order the calls are read."""

        def asked(rows: ContextRows) -> list[dict[str, str | None]]:
            seen = rows.seen_through(lambda stored: unrecorded.view(CONTEXT, stored))
            return [
                {name: seen.found_by(OPERATION, at, name) for name in OPERATION.lookups}
                for at, _call in seen.page(OPERATION, RowPage())
            ]

        return await contexts.lived.store.read(asked)

    # Not recorded yet, the call answers for itself.
    (unstored,) = await found_by()
    assert unstored["claim"] is not None

    # What another call notes writes no request of this one.
    await unrecorded.record_before(note(OperationId("o_other")), submit)
    assert contexts.commands == []
    with pytest.raises(ValueError, match="no prior request"):
        await submit(CONTEXT, note(_CALL))

    await unrecorded.record_before(note(_CALL), submit)
    await submit(CONTEXT, note(_CALL))
    await unrecorded.record_before(note(_CALL), submit)

    assert [command.request is not None for command in contexts.commands] == [
        True,
        False,
    ]
    (stored,) = await found_by()
    assert stored["claim"] == unstored["claim"]
    row = await contexts.row()
    assert row is not None
    assert row.authorization is not None
    assert row.authorization.request_message_ids == (MessageId("card"),)
