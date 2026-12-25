"""COMMIT-COST-003: incremental validation refuses what the full check refuses.

Over generated chains of changes to a history of Operation records, some valid and
some not, the replaced-node validator must reach the verdict the whole-state
round trip reaches, install a state equal to the one it installs, and never
disagree with its own full-container mode, which the suite-wide cross-check
compares on every call.
"""

from __future__ import annotations

import pytest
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
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)
from perdura.primitive.identity_span import (
    CROSS_CHECK_INCREMENTAL_STATE_ENV,
    cross_check_incremental_state,
)
from pydantic import BaseModel, ConfigDict, model_validator


class _History(BaseModel):
    """A frozen tree whose one tuple of records grows and changes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    revision: int = 0
    operations: tuple[NativeOperationRecord, ...] = ()

    @model_validator(mode="after")
    def _operations_are_distinct(self) -> _History:
        identities = [record.operation_id for record in self.operations]
        if len(set(identities)) != len(identities):
            raise ValueError("operation identities must be distinct")
        return self


def _operation(identity: int) -> NativeOperationRecord:
    return NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(f"operation-{identity}"),
        context_id=ContextId("context"),
        run_id=RunId("run"),
        origin=StepOperationOrigin(step_id=StepId("step")),
        request=SyscallRequest(
            name=SyscallName("shell.execute"),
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
) -> tuple[NativeOperationRecord, ...]:
    kind, argument = change
    if kind == "append":
        return (*operations, _operation(argument))
    if kind == "append_invalid":
        invalid = NativeOperationRecord.model_construct(
            **{**_operation(argument).__dict__, "phase": "not-a-phase"}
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
        installed = _History(operations=(_operation(0), _operation(1)))
        for step, change in enumerate(changes, start=1):
            candidate = installed.model_copy(
                update={
                    "revision": step,
                    "operations": _changed_operations(installed.operations, change),
                }
            )
            oracle_error: ValueError | None = None
            try:
                oracle = revalidate_closed_frozen_model(
                    candidate, model_type=_History, location="test.oracle"
                )
            except ValueError as error:
                oracle_error = error
            incremental_error: ValueError | None = None
            try:
                validated = revalidate_replaced_nodes(
                    candidate,
                    previous=installed,
                    model_type=_History,
                    location="test.incremental",
                )
            except ValueError as error:
                incremental_error = error
            assert _verdict(incremental_error) == _verdict(oracle_error)
            if incremental_error is None:
                assert validated == oracle
                installed = validated


pytestmark = pytest.mark.contract_family("runtime.execution")
