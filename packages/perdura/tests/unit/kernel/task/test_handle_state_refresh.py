"""The per-Step resolution of a Step's observed Handles.

HRO-STATES-ARE-REFRESHED, HRO-ROW-STATES-THE-OPERATION,
HRO-RUNNING-ROW-SAYS-HOW-FAR and HRO-SETTLED-ROW-SAYS-HOW-IT-ENDED: one function asks
one port about every observed Handle, the Operation record answers for a
Handle that names one, the Context-state authority registered for a type answers
for that type, and a Handle nothing answers for keeps what the sandbox
reported.
"""

from __future__ import annotations

from collections.abc import Mapping

import pytest
from helpers.resource_authorities import HandleTypeResourceAuthorities
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_owned_operations import OperationOperation
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.agent_context import (
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.abi.tool.async_result import result_state_for_operation_outcome
from perdura.abi.tool.handle_status import (
    HandleStates,
    ReferenceState,
    ResultState,
    SessionState,
    handle_state_summary,
)
from perdura.abi.tool.specification import HandleLifecycleKind, HandleStateResult
from perdura.kernel.execution.handle_authorities import DurableControlObservation
from perdura.kernel.execution.handle_state_refresh import (
    DriverTableStateSource,
    DurableControlStateSource,
    FirstAnswerHandleStateSource,
    HandleStateRefresh,
    HandleStateSource,
    OperationRecordStateSource,
    refresh_handle_observations,
)
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)

_HOLDER = RunId("run-holder")
_CONTEXT_ID = ContextId("context-holder")
_OTHER_RUN = RunId("task-other")
_OPERATION_ID = OperationId("handle:shell:job:invocation-1")
_REQUESTED_AT = 1_000.0
_KIND = "shell_invocation"


def _handle_operation(
    *,
    outcome: OperationOutcome | None = None,
    terminal_after: float | None = None,
    timeout: float | None = None,
    operation_id: OperationId = _OPERATION_ID,
) -> OperationRecord:
    settled = outcome is not None
    return OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=operation_id,
        context_id=_CONTEXT_ID,
        run_id=_HOLDER,
        origin=StepOperationOrigin(step_id=StepId("step-spawn")),
        request=SyscallRequest(
            name=SyscallName("shell.invocation"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId(f"request:{operation_id}"),
        deadline_at=None if timeout is None else OccurredAt(_REQUESTED_AT + timeout),
        requested_at=OccurredAt(_REQUESTED_AT),
        phase=OperationPhase.SETTLED if settled else OperationPhase.EXECUTING,
        outcome=outcome,
        terminal_message_id=MessageId(f"terminal:{operation_id}") if settled else None,
        terminal_at=(
            None
            if terminal_after is None
            else OccurredAt(_REQUESTED_AT + terminal_after)
        ),
        result=(
            SyscallResult(value={"stdout": "done"})
            if outcome is OperationOutcome.SUCCEEDED
            else None
        ),
        error=(
            SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode("stopped"),
                developer=DeveloperDiagnostic(summary="the command did not finish"),
                agent_sentence="the command did not finish",
                details={},
            )
            if settled and outcome is not OperationOutcome.SUCCEEDED
            else None
        ),
    )


def _result_read(
    *,
    reader: RunId,
    returned: JsonValue,
    read_id: str,
) -> OperationRecord:
    """One recorded ``operation.result.read`` of the Handle's Operation."""

    return OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(read_id),
        context_id=_CONTEXT_ID,
        run_id=reader,
        origin=StepOperationOrigin(step_id=StepId("step-read")),
        request=SyscallRequest(
            name=SyscallName(OperationOperation.RESULT_READ.value),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"operation_id": str(_OPERATION_ID)},
        ),
        request_message_id=MessageId(f"request:{read_id}"),
        deadline_at=None,
        requested_at=OccurredAt(_REQUESTED_AT + 30.0),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId(f"terminal:{read_id}"),
        terminal_at=OccurredAt(_REQUESTED_AT + 30.0),
        result=SyscallResult(value=returned),
    )


def _observed(
    public_path: str = "job",
    *,
    handle_type: str = "ShellInvocationHandle",
    identity: JsonObject | None = None,
    states: HandleStates | None = None,
) -> AgentDataPlaneHandleObservation:
    reported = (
        states if states is not None else HandleStates(result=ResultState.PENDING)
    )
    return AgentDataPlaneHandleObservation(
        public_path=public_path,
        handle_type=handle_type,
        lifecycle_kind=HandleLifecycleKind.RESOURCE,
        state=HandleStateResult(
            kind=_KIND,
            identity=(
                {"operation_id": str(_OPERATION_ID)} if identity is None else identity
            ),
            reference=reported.reference,
            session=reported.session,
            result=reported.result,
            summary=handle_state_summary(_KIND, reported),
            details={"command": ["sleep", "25"]},
        ),
    )


def _namespace(
    *handles: AgentDataPlaneHandleObservation,
) -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=handles,
        variables=(),
        variable_memory_total_bytes=0,
    )


def _ledger(*records: OperationRecord) -> HandleStateSource:
    return OperationRecordStateSource(operations=OperationState(operations=records))


async def _refreshed(
    source: HandleStateSource,
    *handles: AgentDataPlaneHandleObservation,
    step_after: float = 0.0,
    holder: RunId = _HOLDER,
) -> HandleStateRefresh:
    return await refresh_handle_observations(
        _namespace(*handles),
        source,
        step_started_at=OccurredAt(_REQUESTED_AT + step_after),
        holding_run_id=holder,
    )


class _FixedAuthority:
    def __init__(self, observation: DurableControlObservation | None) -> None:
        self._observation = observation
        self.asked: list[Mapping[str, JsonValue]] = []

    async def observe(
        self, identity: Mapping[str, JsonValue]
    ) -> DurableControlObservation | None:
        self.asked.append(identity)
        return self._observation


async def test_a_running_operation_states_how_long_against_its_declared_deadline() -> (
    None
):
    """HRO-RUNNING-ROW-SAYS-HOW-FAR: 1200.4 s into a 600 s budget, unsettled."""

    refresh = await _refreshed(
        _ledger(_handle_operation(timeout=600.0)), _observed(), step_after=1200.4
    )

    (handle,) = refresh.observation.handles
    assert handle.operation is not None
    assert handle.operation.outcome is None
    assert handle.operation.elapsed_seconds == 1200
    assert handle.operation.deadline_seconds == 600
    assert handle.operation.read is False
    assert handle.state.result is ResultState.PENDING
    assert refresh.assignments == ()


async def test_an_operation_requested_with_no_timeout_states_no_deadline() -> None:
    refresh = await _refreshed(
        _ledger(_handle_operation()), _observed(), step_after=3.0
    )

    (handle,) = refresh.observation.handles
    assert handle.operation is not None
    assert handle.operation.deadline_seconds is None


async def test_a_step_committed_before_the_request_states_no_negative_time() -> None:
    refresh = await _refreshed(
        _ledger(_handle_operation()), _observed(), step_after=-5.0
    )

    (handle,) = refresh.observation.handles
    assert handle.operation is not None
    assert handle.operation.elapsed_seconds == 0


@pytest.mark.parametrize("outcome", list(OperationOutcome))
async def test_a_settled_operation_states_its_ending_and_its_own_duration(
    outcome: OperationOutcome,
) -> None:
    """HRO-SETTLED-ROW-SAYS-HOW-IT-ENDED: the time is the Operation's, not the Step's."""

    source = _ledger(
        _handle_operation(outcome=outcome, terminal_after=24.98, timeout=120.0)
    )

    soon = await _refreshed(source, _observed(), step_after=25.0)
    later = await _refreshed(source, _observed(), step_after=4_000.0)

    (handle,) = soon.observation.handles
    assert handle.operation is not None
    assert handle.operation.outcome is outcome
    assert handle.operation.elapsed_seconds == 24
    assert handle.operation.deadline_seconds == 120
    assert handle.state.reference is ReferenceState.PRESENT
    assert handle.state.result is result_state_for_operation_outcome(outcome)
    assert later.observation == soon.observation


async def test_a_settlement_reaches_the_sandbox_as_one_assignment_per_identity() -> (
    None
):
    """Two names bound to one Handle are two rows and one assignment."""

    source = _ledger(
        _handle_operation(outcome=OperationOutcome.SUCCEEDED, terminal_after=1.0)
    )

    refresh = await _refreshed(
        source, _observed("job"), _observed("alias"), step_after=2.0
    )

    assert [handle.public_path for handle in refresh.observation.handles] == [
        "job",
        "alias",
    ]
    (assignment,) = refresh.assignments
    assert assignment.handle_type == "ShellInvocationHandle"
    assert assignment.identity == {"operation_id": str(_OPERATION_ID)}
    assert assignment.states == HandleStates(result=ResultState.COMPLETED)
    for handle in refresh.observation.handles:
        assert handle.state.states() == assignment.states
        assert handle.state.summary == handle_state_summary(_KIND, assignment.states)


async def test_a_sandbox_that_already_holds_the_states_is_sent_nothing() -> None:
    source = _ledger(
        _handle_operation(outcome=OperationOutcome.SUCCEEDED, terminal_after=1.0)
    )
    reported = _observed(states=HandleStates(result=ResultState.COMPLETED))

    refresh = await _refreshed(source, reported, step_after=2.0)

    assert refresh.assignments == ()
    (handle,) = refresh.observation.handles
    assert handle.state == reported.state
    assert handle.operation is not None


async def test_an_operation_the_context_does_not_record_is_a_gone_reference() -> None:
    refresh = await _refreshed(_ledger(), _observed(), step_after=2.0)

    (handle,) = refresh.observation.handles
    assert handle.operation is None
    assert handle.state.states() == HandleStates(
        reference=ReferenceState.GONE, result=ResultState.PENDING
    )
    (assignment,) = refresh.assignments
    assert assignment.states == handle.state.states()


@pytest.mark.parametrize(
    ("reader", "returned", "expected"),
    [
        (_HOLDER, {"kind": "succeeded", "result": {"value": "done"}}, True),
        (_OTHER_RUN, {"kind": "succeeded", "result": {"value": "done"}}, True),
        (_HOLDER, None, False),
    ],
)
async def test_read_survives_a_different_execution_of_the_same_context(
    reader: RunId,
    returned: JsonValue,
    expected: bool,
) -> None:
    source = _ledger(
        _handle_operation(outcome=OperationOutcome.SUCCEEDED, terminal_after=1.0),
        _result_read(reader=reader, returned=returned, read_id="read-1"),
    )

    refresh = await _refreshed(source, _observed(), step_after=40.0)

    (handle,) = refresh.observation.handles
    assert handle.operation is not None
    assert handle.operation.read is expected


async def test_a_handle_nothing_answers_for_keeps_what_the_sandbox_reported() -> None:
    reported = _observed(
        handle_type="ChannelHandle",
        identity={"channel_id": "channel-1"},
        states=HandleStates(reference=ReferenceState.UNKNOWN),
    )
    source = FirstAnswerHandleStateSource(
        sources=(_ledger(), DurableControlStateSource(authorities={}))
    )

    refresh = await _refreshed(source, reported)

    assert refresh.observation.handles == (reported,)
    assert refresh.assignments == ()


async def test_the_registered_authority_answers_for_its_type() -> None:
    authority = _FixedAuthority(
        DurableControlObservation(
            data={}, states=HandleStates(result=ResultState.COMPLETED)
        )
    )
    reported = _observed(
        handle_type="InputRequestHandle", identity={"message_id": "message-1"}
    )

    refresh = await _refreshed(
        DurableControlStateSource(authorities={"InputRequestHandle": authority}),
        reported,
    )

    (handle,) = refresh.observation.handles
    assert authority.asked == [{"message_id": "message-1"}]
    assert handle.operation is None
    assert handle.state.states() == HandleStates(result=ResultState.COMPLETED)
    assert [assignment.states for assignment in refresh.assignments] == [
        HandleStates(result=ResultState.COMPLETED)
    ]


async def test_an_object_its_authority_no_longer_holds_is_a_gone_reference() -> None:
    reported = _observed(
        handle_type="WorkItemHandle",
        identity={"work_item_id": "work-1"},
        states=HandleStates(),
    )

    refresh = await _refreshed(
        DurableControlStateSource(
            authorities={"WorkItemHandle": _FixedAuthority(None)}
        ),
        reported,
    )

    (handle,) = refresh.observation.handles
    assert handle.state.states() == HandleStates(reference=ReferenceState.GONE)


async def test_an_answer_gives_no_state_to_a_capability_the_handle_does_not_carry() -> (
    None
):
    """An authority that reports a result does not give one to a session Handle."""

    reported = _observed(
        handle_type="ShellSessionHandle",
        identity={"session_id": "session-1"},
        states=HandleStates(session=SessionState.OPEN),
    )
    authority = _FixedAuthority(
        DurableControlObservation(
            data={}, states=HandleStates(result=ResultState.COMPLETED)
        )
    )

    refresh = await _refreshed(
        DurableControlStateSource(authorities={"ShellSessionHandle": authority}),
        reported,
    )

    assert refresh.observation.handles == (reported,)
    assert refresh.assignments == ()


async def test_the_operation_record_answers_before_the_authority_of_the_type() -> None:
    """A Handle that names an Operation is answered by its record, whatever its type."""

    authority = _FixedAuthority(None)
    source = FirstAnswerHandleStateSource(
        sources=(
            _ledger(
                _handle_operation(
                    outcome=OperationOutcome.SUCCEEDED, terminal_after=1.0
                )
            ),
            DurableControlStateSource(authorities={"AgentHandle": authority}),
        )
    )

    refresh = await _refreshed(
        source, _observed(handle_type="AgentHandle"), step_after=2.0
    )

    (handle,) = refresh.observation.handles
    assert authority.asked == []
    assert handle.operation is not None
    assert handle.operation.outcome is OperationOutcome.SUCCEEDED
    assert handle.state.reference is ReferenceState.PRESENT


class _DriverTable:
    """A driver's own table: the identities it holds, and what it was asked."""

    def __init__(
        self,
        handle_type: str,
        *held_session_ids: str,
        ended: Mapping[str, SessionState] | None = None,
    ) -> None:
        self._handle_type = handle_type
        self._held = frozenset(held_session_ids)
        self._ended = dict(ended or {})
        self.asked_contexts: list[ContextId] = []

    @property
    def held_handle_types(self) -> frozenset[str]:
        return frozenset({self._handle_type})

    def holds(
        self, identity: Mapping[str, JsonValue], *, context_id: ContextId
    ) -> bool:
        self.asked_contexts.append(context_id)
        return identity.get("session_id") in self._held

    def recorded_end(
        self, identity: Mapping[str, JsonValue], *, context_id: ContextId
    ) -> SessionState | None:
        del context_id
        session_id = identity.get("session_id")
        if not isinstance(session_id, str):
            return None
        return self._ended.get(session_id)


def _driver_source(*tables: _DriverTable) -> HandleStateSource:
    return DriverTableStateSource(
        index=HandleTypeResourceAuthorities(
            {
                handle_type: table
                for table in tables
                for handle_type in table.held_handle_types
            },
        ),
        chain=contribution_owner_chain(context_lineage=(_CONTEXT_ID,)),
        context_id=_CONTEXT_ID,
    )


def _session(
    reported: SessionState, *, session_id: str = "session-1"
) -> AgentDataPlaneHandleObservation:
    return _observed(
        "shell",
        handle_type="ShellSessionHandle",
        identity={"session_id": session_id},
        states=HandleStates(session=reported),
    )


@pytest.mark.parametrize(
    ("held", "reported", "recorded", "resolved"),
    [
        (True, SessionState.OPEN, None, SessionState.OPEN),
        (False, SessionState.OPEN, None, SessionState.CRASHED),
        (False, SessionState.OPEN, SessionState.CLOSED, SessionState.CLOSED),
        (False, SessionState.OPEN, SessionState.CRASHED, SessionState.CRASHED),
        (False, SessionState.CRASHED, None, SessionState.CRASHED),
        (True, SessionState.CRASHED, None, SessionState.OPEN),
        (False, SessionState.CLOSED, None, SessionState.CLOSED),
        (True, SessionState.CLOSED, None, SessionState.CLOSED),
        (False, SessionState.CRASHED, SessionState.CLOSED, SessionState.CLOSED),
    ],
)
async def test_a_session_is_what_its_driver_holds_unless_the_sandbox_closed_it(
    held: bool,
    reported: SessionState,
    recorded: SessionState | None,
    resolved: SessionState,
) -> None:
    table = _DriverTable(
        "ShellSessionHandle",
        *(("session-1",) if held else ()),
        ended={} if recorded is None else {"session-1": recorded},
    )

    refresh = await _refreshed(_driver_source(table), _session(reported))

    (handle,) = refresh.observation.handles
    assert handle.state.session is resolved
    assert handle.state.reference is ReferenceState.PRESENT
    assert handle.operation is None
    assert table.asked_contexts == [_CONTEXT_ID]
    assert [one.states.session for one in refresh.assignments] == (
        [] if resolved is reported else [resolved]
    )


@pytest.mark.parametrize(
    ("held", "resolved"),
    [(True, ReferenceState.PRESENT), (False, ReferenceState.GONE)],
)
async def test_an_object_with_no_session_is_present_while_its_driver_holds_it(
    held: bool, resolved: ReferenceState
) -> None:
    table = _DriverTable("LocatorHandle", *(("session-1",) if held else ()))
    locator = _observed(
        "button",
        handle_type="LocatorHandle",
        identity={"session_id": "session-1"},
        states=HandleStates(),
    )

    refresh = await _refreshed(_driver_source(table), locator)

    (handle,) = refresh.observation.handles
    assert handle.state.reference is resolved
    assert handle.state.session is None


async def test_a_driver_that_is_not_bound_turns_nothing_into_gone() -> None:
    reported = _session(SessionState.OPEN)

    refresh = await _refreshed(_driver_source(), reported)

    assert refresh.observation.handles == (reported,)
    assert refresh.assignments == ()


async def test_the_operation_record_answers_before_a_driver_that_let_the_object_go() -> (
    None
):
    table = _DriverTable("WebDownloadHandle")
    download = _observed(handle_type="WebDownloadHandle")
    source = FirstAnswerHandleStateSource(
        sources=(
            _ledger(
                _handle_operation(
                    outcome=OperationOutcome.SUCCEEDED, terminal_after=20.0
                )
            ),
            _driver_source(table),
        )
    )

    refresh = await _refreshed(source, download, step_after=30.0)

    (handle,) = refresh.observation.handles
    assert handle.state.reference is ReferenceState.PRESENT
    assert handle.state.result is ResultState.COMPLETED
    assert table.asked_contexts == []
