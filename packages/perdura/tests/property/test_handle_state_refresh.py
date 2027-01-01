"""The per-Step Handle resolution, as properties over what a Context can record.

HRO-ROW-STATES-THE-OPERATION, HRO-RUNNING-ROW-SAYS-HOW-FAR and
HRO-SETTLED-ROW-SAYS-HOW-IT-ENDED. For any request
time, declared timeout, ending and Step start: the observed result state and
the stated outcome agree, the elapsed time never is negative and never
decreases from one Step to a later one, a settled Operation states the same
facts in every later Step, and what is sent to the sandbox is exactly what
differs from what it reported.
"""

from __future__ import annotations

import math

from helpers.held_contexts import HeldContext, HeldContexts
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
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
from perdura.abi.notice.data_plane_observation import (
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.async_result import result_state_for_operation_outcome
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.handle_status import (
    HandleStates,
    ReferenceState,
    ResultState,
    handle_state_summary,
)
from perdura.abi.tool.specification import HandleLifecycleKind, HandleStateResult
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.execution.handle_state_refresh import (
    HandleStateRefresh,
    OperationRecordStateSource,
    refresh_handle_observations,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)

_RUN = RunId("run-holder")
_CONTEXT = ContextId("context-holder")
_OPERATION_ID = OperationId("handle:web:job:search-1")
_KIND = "web_search"

# Quarter seconds are exact in binary, so a floor over a difference of two of
# them is the floor of the real difference.
_QUARTERS = st.integers(min_value=0, max_value=40_000).map(lambda n: n / 4)
_REQUESTED_AT = st.integers(min_value=0, max_value=2_000_000_000).map(float)
_TIMEOUTS = st.one_of(st.none(), st.integers(min_value=1, max_value=7_200).map(float))
_ENDINGS = st.one_of(
    st.none(), st.tuples(st.sampled_from(list(OperationOutcome)), _QUARTERS)
)
_REPORTED = st.builds(
    HandleStates,
    reference=st.sampled_from(list(ReferenceState)),
    result=st.sampled_from(list(ResultState)),
)


def _record(
    requested_at: float,
    timeout: float | None,
    ending: tuple[OperationOutcome, float] | None,
) -> NativeOperationRecord:
    outcome = None if ending is None else ending[0]
    return NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=_OPERATION_ID,
        context_id=_CONTEXT,
        run_id=_RUN,
        origin=StepOperationOrigin(step_id=StepId("step-request")),
        request=SyscallRequest(
            name=SyscallName("web.search"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId("request"),
        deadline_at=None if timeout is None else OccurredAt(requested_at + timeout),
        limit_seconds=timeout,
        requested_at=OccurredAt(requested_at),
        phase=(OperationPhase.EXECUTING if ending is None else OperationPhase.SETTLED),
        outcome=outcome,
        terminal_message_id=None if ending is None else MessageId("terminal"),
        terminal_at=None if ending is None else OccurredAt(requested_at + ending[1]),
        result=(
            SyscallResult(value={"results": []})
            if outcome is OperationOutcome.SUCCEEDED
            else None
        ),
        error=(
            None
            if outcome is None or outcome is OperationOutcome.SUCCEEDED
            else SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode("ended"),
                developer=DeveloperDiagnostic(
                    summary="the search did not return results"
                ),
                agent_sentence="the search did not return results",
                details={},
            )
        ),
    )


def _holding(record: NativeOperationRecord | None) -> HeldContext:
    """The rows of the Context, with this call among them or with none."""

    context = HeldContext(
        ContextRecord(
            context_id=_CONTEXT,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="",
        )
    )
    if record is not None:
        context.write(lambda tx: tx.put(record))
    return context


async def _refresh(
    record: NativeOperationRecord | None,
    reported: HandleStates,
    step_started_at: float,
) -> HandleStateRefresh:
    observed = AgentDataPlaneHandleObservation(
        public_path="found",
        handle_type="WebSearchHandle",
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        state=HandleStateResult(
            kind=_KIND,
            identity={"operation_id": str(_OPERATION_ID)},
            reference=reported.reference,
            result=reported.result,
            summary=handle_state_summary(_KIND, reported),
            details={"query": "tides"},
        ),
    )
    return await refresh_handle_observations(
        AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(observed,),
            variables=(),
            variable_memory_total_bytes=0,
        ),
        OperationRecordStateSource(HeldContexts((_holding(record),)), _CONTEXT),
        step_started_at=OccurredAt(step_started_at),
        holding_run_id=_RUN,
    )


@given(
    requested_at=_REQUESTED_AT,
    timeout=_TIMEOUTS,
    ending=_ENDINGS,
    step_after=_QUARTERS,
    reported=_REPORTED,
)
async def test_a_recorded_operation_is_stated_as_the_record_holds_it(
    requested_at: float,
    timeout: float | None,
    ending: tuple[OperationOutcome, float] | None,
    step_after: float,
    reported: HandleStates,
) -> None:
    refresh = await _refresh(
        _record(requested_at, timeout, ending), reported, requested_at + step_after
    )

    (handle,) = refresh.observation.handles
    operation = handle.operation
    assert operation is not None
    outcome = None if ending is None else ending[0]
    measured = step_after if ending is None else ending[1]
    assert operation.outcome is outcome
    assert operation.elapsed_seconds == math.floor(measured)
    assert operation.deadline_seconds == (None if timeout is None else int(timeout))
    assert operation.read is False
    resolved = HandleStates(
        reference=ReferenceState.PRESENT,
        result=result_state_for_operation_outcome(outcome),
    )
    assert handle.state.states() == resolved
    assert handle.state.summary == handle_state_summary(_KIND, resolved)
    assert handle.state.details == {"query": "tides"}
    assert [assignment.states for assignment in refresh.assignments] == (
        [] if resolved == reported else [resolved]
    )


@given(
    requested_at=_REQUESTED_AT,
    timeout=_TIMEOUTS,
    ending=_ENDINGS,
    first_step=_QUARTERS,
    between_steps=_QUARTERS,
)
async def test_elapsed_time_does_not_decrease_and_a_settled_operation_does_not_move(
    requested_at: float,
    timeout: float | None,
    ending: tuple[OperationOutcome, float] | None,
    first_step: float,
    between_steps: float,
) -> None:
    record = _record(requested_at, timeout, ending)
    reported = HandleStates(result=ResultState.PENDING)

    earlier = await _refresh(record, reported, requested_at + first_step)
    later = await _refresh(record, reported, requested_at + first_step + between_steps)

    (before,) = earlier.observation.handles
    (after,) = later.observation.handles
    assert before.operation is not None
    assert after.operation is not None
    assert before.operation.elapsed_seconds <= after.operation.elapsed_seconds
    if ending is not None:
        assert after == before


@given(step_started_at=_REQUESTED_AT, reported=_REPORTED)
async def test_an_unrecorded_operation_is_gone_and_states_no_operation(
    step_started_at: float,
    reported: HandleStates,
) -> None:
    refresh = await _refresh(None, reported, step_started_at)

    (handle,) = refresh.observation.handles
    gone = reported.model_copy(update={"reference": ReferenceState.GONE})
    assert handle.operation is None
    assert handle.state.states() == gone
    assert [assignment.states for assignment in refresh.assignments] == (
        [] if gone == reported else [gone]
    )
