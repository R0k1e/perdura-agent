"""A call of code starts under authority, runs once and has one end."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import pytest
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.handle_work import (
    EffectEntry,
    HandleWork,
    PreparedHandleWork,
)
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    RecordedSyscallOutcome,
    RecordedSyscallOutcomeUnknown,
    RecordedSyscallSuccess,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.execution.tool_outcome import (
    TOOL_OUTCOME_ARGUMENT,
    TOOL_OUTCOME_SYSCALL,
    ToolReturned,
)
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.tool.availability import AgentRole
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.effects.runner import CarryOut, ContextEffects
from perdura.infra.runtime.effects.running import RunningEffects
from perdura.infra.runtime.effects.unrecorded import unrecorded_call
from perdura.kernel.context.code_run_state import (
    CodeGoalRevision,
    CodeRunClaim,
    CodeRunId,
    CodeRunState,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    RecordOperation,
    decide_record_operation,
)
from perdura.kernel.syscall.messages import (
    CALL_END_MESSAGE_NAMES,
    reduce_syscall_message,
)
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    StepId,
)
from pydantic import BaseModel, ConfigDict

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.sandbox")]

_CONTEXT = ContextId("a_owner")
_CALL = OperationId("o_call")
_CLAIM = CodeRunClaim(
    code_run_id=CodeRunId("r_code"),
    context_id=_CONTEXT,
    claim_id=MessageId("m_claim"),
    goal_revision=1,
)
_ORIGIN = CodeRunOperationOrigin(claim_message_id=_CLAIM.claim_id)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _running_code() -> ContextState:
    return ContextState(
        record=ContextRecord(
            context_id=_CONTEXT,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Owner",
            instructions="",
            opened_message_id=MessageId("m_opened"),
        ),
        code_runs=CodeRunState(
            running=(_CLAIM,), goal_revision=CodeGoalRevision(value=1)
        ),
    )


@dataclass
class _Contexts:
    """Applies the one Operation command as the Context's owner does."""

    state: ContextState = field(default_factory=_running_code)
    commands: list[RecordOperation] = field(default_factory=list)
    ends: int = 0
    history_dropped: bool = False

    async def load_history(self, context_id: ContextId) -> None:
        assert context_id == _CONTEXT
        self.history_dropped = False

    def resident_state(self, context_id: ContextId) -> ContextState:
        assert context_id == _CONTEXT
        call = unrecorded_call()
        state = self.state.current_view() if self.history_dropped else self.state
        return state if call is None else call.view(state)

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        del deadline
        assert (context_id, command.name) == (_CONTEXT, RECORD_OPERATION)
        payload = RecordOperation.model_validate(command.data)
        # A commit is a point where other work of the Host runs.
        await asyncio.sleep(0)
        messages = decide_record_operation(
            payload, self.state.operations, origin_is_active=True
        )
        operations = self.state.operations
        for message in messages:
            operations = reduce_syscall_message(operations, message)
            self.ends += message.meta.name in CALL_END_MESSAGE_NAMES
        self.state = self.state.model_copy(update={"operations": operations})
        self.commands.append(payload)
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(len(messages)),
            message_ids=tuple(message.meta.id for message in messages),
        )

    def row(self) -> OperationRecord | None:
        return self.state.operations.get(_CALL)


class _Values:
    """A repository no short text of these tests reaches."""


@dataclass
class _Call:
    """What the call does, and how often its effect was entered."""

    effect: Callable[[], Awaitable[JsonValue]]
    before_start: Callable[[], None] = lambda: None
    entered: int = 0

    async def __call__(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: CodeRunOperationOrigin,
        entry: EffectEntry,
    ) -> RecordedSyscallOutcome:
        assert (operation_id, origin) == (_CALL, _ORIGIN)
        await asyncio.sleep(0)
        self.before_start()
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
        context_id=_CONTEXT,
        contexts=contexts,
        running=RunningEffects() if running is None else running,
        carry_out=call,
        registry=PluginRegistry(),
        grants=HostApprovalGrants(),
        values=_Values(),
        clock=lambda: OccurredAt(1.0),
    )


def _request(
    name: str = "tool.answer", arguments: JsonObject | None = None
) -> SandboxSyscallRequest:
    return SandboxSyscallRequest(
        operation_id=_CALL,
        step_id=StepId(str(_CLAIM.claim_id)),
        code_run_origin=_ORIGIN,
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


async def test_a_call_is_two_commits_and_a_repeat_runs_nothing() -> None:
    contexts, call = _Contexts(), _Call(_answer)
    effects = _effects(contexts, call)

    first = await effects(_request())
    again = await effects(_request())

    assert _value(first) == {"answer": 42}
    assert again == first
    assert call.entered == 1
    assert len(contexts.commands) == 2
    assert contexts.ends == 1


async def test_a_repeat_runs_nothing_after_the_history_was_dropped() -> None:
    contexts, call = _Contexts(), _Call(_answer)
    effects = _effects(contexts, call)

    first = await effects(_request())
    contexts.history_dropped = True

    assert await effects(_request()) == first
    assert call.entered == 1


async def test_an_id_answers_only_the_call_it_was_given_to() -> None:
    contexts, call = _Contexts(), _Call(_answer)
    effects = _effects(contexts, call)
    await effects(_request())

    with pytest.raises(ValueError, match="belongs to another call"):
        await effects(_request("tool.other"))
    assert call.entered == 1


async def test_a_tool_outcome_is_one_commit() -> None:
    contexts, call = _Contexts(), _Call(_answer)
    returned = {"signature": "await shell.new_session() -> ShellSessionHandle"}
    reply = await _effects(contexts, call)(
        _request(
            TOOL_OUTCOME_SYSCALL,
            {
                TOOL_OUTCOME_ARGUMENT: ToolReturned(value=returned).model_dump(
                    mode="json"
                )
            },
        ).model_copy(update={"tool_name": "answer"})
    )

    # The report is the call's own result, so nothing in it is its own secret.
    assert _value(reply) == returned
    assert call.entered == 0
    assert (len(contexts.commands), contexts.ends) == (1, 1)


def _pause(state: ContextState) -> ContextState:
    record = state.record.model_copy(update={"paused": True})
    return state.model_copy(update={"record": record})


def _close(state: ContextState) -> ContextState:
    record = state.record.model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
    return state.model_copy(update={"record": record})


def _give_a_new_goal(state: ContextState) -> ContextState:
    runs = state.code_runs.model_copy(
        update={"goal_revision": CodeGoalRevision(value=2)}
    )
    return state.model_copy(update={"code_runs": runs})


def _end_the_code(state: ContextState) -> ContextState:
    return state.model_copy(update={"code_runs": CodeRunState()})


_LOSSES = [_pause, _close, _give_a_new_goal, _end_the_code]


@pytest.mark.parametrize("lose", _LOSSES)
async def test_a_call_that_lost_its_source_never_starts(
    lose: Callable[[ContextState], ContextState],
) -> None:
    contexts = _Contexts()

    def lose_source() -> None:
        contexts.state = lose(contexts.state)

    call = _Call(_answer, before_start=lose_source)
    reply = await _effects(contexts, call)(_request())

    assert not isinstance(reply.outcome, RecordedSyscallSuccess)
    assert call.entered == 0
    row = contexts.row()
    assert row is None or row.phase is OperationPhase.REQUEST_COMMITTED


@pytest.mark.parametrize("started", [False, True])
async def test_an_unexplained_error_is_unknown_only_once_the_effect_began(
    started: bool,
) -> None:
    async def fail() -> JsonValue:
        raise RuntimeError("provider unavailable")

    def fail_early() -> None:
        raise RuntimeError("provider unavailable")

    contexts = _Contexts()
    call = _Call(fail) if started else _Call(_answer, before_start=fail_early)
    reply = await _effects(contexts, call)(_request())

    row = contexts.row()
    assert row is not None
    assert row.outcome is (
        OperationOutcome.OUTCOME_UNKNOWN if started else OperationOutcome.FAILED
    )
    if started:
        assert isinstance(reply.outcome, RecordedSyscallOutcomeUnknown)
        assert "provider unavailable" not in reply.outcome.error.agent_sentence
    assert contexts.ends == 1


async def test_a_secret_argument_reaches_the_effect_and_no_record() -> None:
    contexts = _Contexts()
    secret = "plain-secret"  # pragma: allowlist secret

    async def echo() -> JsonValue:
        return {"echoed": secret}

    reply = await _effects(contexts, _Call(echo))(
        _request(arguments={"secret_args": {"username": secret}})
    )

    assert _value(reply) == {"echoed": "<secret:agent-input>"}
    assert secret not in repr(contexts.commands)


async def test_a_caller_that_stops_waiting_stops_a_call_without_a_handle() -> None:
    held = asyncio.Event()

    async def wait() -> JsonValue:
        held.set()
        return await asyncio.get_running_loop().create_future()

    contexts, running = _Contexts(), RunningEffects()
    waiting = asyncio.create_task(_effects(contexts, _Call(wait), running)(_request()))
    await held.wait()
    waiting.cancel()
    await asyncio.wait({waiting})

    # Nothing says what it did: whoever stopped the code settles the row.
    row = contexts.row()
    assert row is not None and row.phase is OperationPhase.EXECUTING
    assert contexts.ends == 0
    assert not running.owns(_CONTEXT, _CALL)


async def test_handed_over_work_ends_by_itself_after_its_code() -> None:
    finish = asyncio.Event()

    async def work() -> JsonValue:
        await finish.wait()
        return "done"

    contexts, running = _Contexts(), RunningEffects()
    call = _HandleCall(work)
    effects = _effects(contexts, call, running)
    handle = await effects(_request())
    assert _value(handle) == {"operation_id": _CALL, "token": "t"}
    # A repeat is answered with the same Handle while the work runs.
    assert await effects(_request()) == handle
    contexts.state = _end_the_code(contexts.state)

    finish.set()
    while running.owns(_CONTEXT, _CALL):
        await asyncio.sleep(0)
    row = contexts.row()
    assert row is not None and row.outcome is OperationOutcome.SUCCEEDED
    assert row.deadline_at == 10.0
    assert (call.entered, contexts.ends) == (1, 1)


@pytest.mark.parametrize("order", ["finish first", "stop first"])
@pytest.mark.parametrize("stop", ["cancel", "release", "cancel and release"])
async def test_stops_and_completion_leave_at_most_one_end(
    stop: str, order: str
) -> None:
    finish = asyncio.Event()

    async def work() -> JsonValue:
        await finish.wait()
        return "done"

    contexts, running = _Contexts(), RunningEffects()
    await _effects(contexts, _HandleCall(work), running)(_request())
    if order == "finish first":
        finish.set()
    stops: list[Awaitable[object]] = []
    if "cancel" in stop:
        stops += [running.cancel(_CALL), running.cancel(_CALL)]
    if "release" in stop:
        stops.append(running.release_context(_CONTEXT))
    told = await asyncio.gather(*stops)
    finish.set()

    row = contexts.row()
    assert row is not None
    assert not running.owns(_CONTEXT, _CALL)
    assert contexts.ends == (0 if row.outcome is None else 1)
    if row.outcome is None:
        # Only a release leaves the row to the Context's own stop.
        assert stop == "release"
    elif "cancel" in stop:
        cancelled = row.outcome is OperationOutcome.CANCELLED
        assert all(told[index] is cancelled for index in (0, 1))


async def test_finished_work_answers_a_late_cancel_with_no() -> None:
    contexts, running = _Contexts(), RunningEffects()
    await _effects(contexts, _HandleCall(_answer), running)(_request())
    while running.owns(_CONTEXT, _CALL):
        await asyncio.sleep(0)

    assert await running.cancel(_CALL) is False
    row = contexts.row()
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


async def test_queued_work_starts_when_it_leaves_and_not_before() -> None:
    contexts, running = _Contexts(), RunningEffects()
    call = _QueuedCall(_answer)
    reply = await _effects(contexts, call, running)(_request())

    assert _value(reply) == {"operation_id": _CALL, "token": "t"}
    row = contexts.row()
    assert row is not None
    assert (row.phase, row.deadline_at) == (OperationPhase.REQUEST_COMMITTED, 10.0)
    # The code that asked is over; its Handle still stands for the work.
    contexts.state = _end_the_code(contexts.state)

    call.departs.set()
    while running.owns(_CONTEXT, _CALL):
        await asyncio.sleep(0)
    row = contexts.row()
    assert row is not None
    assert (row.outcome, row.deadline_at) == (OperationOutcome.SUCCEEDED, 10.0)
    assert (call.entered, contexts.ends) == (1, 1)


@pytest.mark.parametrize("stop", ["cancel", "release", "close"])
async def test_queued_work_that_is_stopped_first_never_leaves(stop: str) -> None:
    contexts, running = _Contexts(), RunningEffects()
    call = _QueuedCall(_answer)
    await _effects(contexts, call, running)(_request())
    if stop == "cancel":
        assert await running.cancel(_CALL)
    elif stop == "release":
        await running.release_context(_CONTEXT)
    else:
        contexts.state = _close(contexts.state)
        call.departs.set()
    while running.owns(_CONTEXT, _CALL):
        await asyncio.sleep(0)

    row = contexts.row()
    assert row is not None
    assert call.entered == 0
    if stop == "cancel":
        assert row.outcome is OperationOutcome.CANCELLED
    else:
        # Nothing was sent, and the row still says so to whoever settles it.
        assert row.phase is OperationPhase.REQUEST_COMMITTED
