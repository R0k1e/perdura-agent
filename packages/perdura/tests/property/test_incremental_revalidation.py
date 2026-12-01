"""COMMIT-COST-003: incremental validation refuses what the full check refuses.

Over generated chains of changes to a Context's operation history, some valid and
some not, the replaced-node validator must reach the verdict the whole-state
round trip reaches, install a state equal to the one it installs, and never
disagree with its own full-container mode, which the suite-wide cross-check
compares on every call.
"""

from __future__ import annotations

import pytest
from helpers.long_context_history import long_context
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.syscall import (
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    revalidate_closed_frozen_model,
    revalidate_replaced_nodes,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.operation.records import (
    NativeOperationRecord,
    NativeOperationState,
)
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)
from perdura.primitive.identity_span import (
    CROSS_CHECK_INCREMENTAL_STATE_ENV,
    cross_check_incremental_state,
)


def _operation(identity: int, *, state: ContextState) -> NativeOperationRecord:
    step = state.steps[0]
    return NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(f"operation-{identity}"),
        context_id=state.record.context_id,
        run_id=step.run_id,
        origin=StepOperationOrigin(step_id=step.step_id),
        request=SyscallRequest(
            name=SyscallName("entropy.bytes"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"count": identity},
        ),
        request_message_id=MessageId(f"operation-{identity}-requested"),
        requested_at=OccurredAt(float(identity)),
        deadline_at=None,
        phase=OperationPhase.REQUEST_COMMITTED,
    )


_IDENTITIES = st.integers(0, 6)
_POSITIONS = st.integers(0, 20)

_CHANGES = st.one_of(
    st.tuples(st.just("append"), _IDENTITIES),
    st.tuples(st.just("append_existing_object"), _POSITIONS),
    st.tuples(st.just("append_invalid"), _IDENTITIES),
    st.tuples(st.just("start"), _POSITIONS),
    st.tuples(st.just("replace_invalid"), _POSITIONS),
    st.tuples(st.just("delete"), _POSITIONS),
    st.tuples(st.just("move_last_first"), st.just(0)),
    st.tuples(st.just("position_only"), st.just(0)),
)


def _changed_operations(
    operations: tuple[NativeOperationRecord, ...],
    change: tuple[str, int],
    *,
    state: ContextState,
) -> tuple[NativeOperationRecord, ...]:
    kind, argument = change
    if kind == "append":
        return (*operations, _operation(argument, state=state))
    if kind == "append_invalid":
        invalid = NativeOperationRecord.model_construct(
            **{**_operation(argument, state=state).__dict__, "phase": "not-a-phase"}
        )
        return (*operations, invalid)
    if kind == "position_only" or not operations:
        return operations
    index = argument % len(operations)
    if kind == "append_existing_object":
        return (*operations, operations[index])
    if kind == "start":
        started = operations[index].model_copy(
            update={"phase": OperationPhase.EXECUTING}
        )
        return (*operations[:index], started, *operations[index + 1 :])
    if kind == "replace_invalid":
        invalid = operations[index].model_copy(update={"context_id": ContextId("")})
        return (*operations[:index], invalid, *operations[index + 1 :])
    if kind == "delete":
        return (*operations[:index], *operations[index + 1 :])
    return (operations[-1], *operations[:-1])


def _verdict(error: ValueError | None) -> str:
    return "accepted" if error is None else "refused"


@given(changes=st.lists(_CHANGES, min_size=1, max_size=10))
def test_every_incremental_verdict_is_the_full_verdict(
    changes: list[tuple[str, int]],
) -> None:
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv(CROSS_CHECK_INCREMENTAL_STATE_ENV, "1")
        assert cross_check_incremental_state()
        state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
        installed = ContextState.model_validate(
            {
                **state.model_dump(mode="python"),
                "operations": NativeOperationState(
                    operations=(
                        _operation(0, state=state),
                        _operation(1, state=state),
                        *state.operations.operations,
                    )
                ),
            }
        )
        for step, change in enumerate(changes, start=int(installed.log_position) + 1):
            candidate = installed.model_copy(
                update={
                    "log_position": LogPosition(step),
                    "operations": NativeOperationState.model_construct(
                        operations=_changed_operations(
                            installed.operations.operations, change, state=installed
                        )
                    ),
                }
            )
            oracle_error: ValueError | None = None
            try:
                oracle = revalidate_closed_frozen_model(
                    candidate, model_type=ContextState, location="test.oracle"
                )
            except ValueError as error:
                oracle_error = error
            incremental_error: ValueError | None = None
            try:
                validated = revalidate_replaced_nodes(
                    candidate,
                    previous=installed,
                    model_type=ContextState,
                    location="test.incremental",
                )
            except ValueError as error:
                incremental_error = error
            assert _verdict(incremental_error) == _verdict(oracle_error)
            if incremental_error is None:
                assert validated == oracle
                installed = validated


pytestmark = pytest.mark.contract_family("runtime.execution")
