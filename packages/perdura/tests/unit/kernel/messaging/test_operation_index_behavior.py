"""One index answers every question about a Context's recorded operations.

Every answer is compared with a naive walk over the operations tuple, which is
how each of these questions used to be answered in about thirty places. The
oracle is kept here, in the test, so the comparison stays a real one: the
production code no longer holds a second implementation to compare against.
"""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.syscall import (
    CodeOperationOrigin,
    CodeRunOperationOrigin,
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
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
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    FIRST_SANDBOX_OPERATION_ORDINAL,
    derive_operation_id,
)

_RUNS = ("run-0", "run-1", "run-2")
_STEPS = ("step-0", "step-1", "step-2", "step-3")


def _step_run(step_id: str) -> str:
    return _RUNS[_STEPS.index(step_id) % len(_RUNS)]


def _decision_id(step_id: str) -> OperationId:
    return OperationId(
        derive_operation_id(
            step_id=step_id,
            operation_ordinal=DECISION_OPERATION_ORDINAL,
        )
    )


def _sandbox_id(step_id: str, ordinal: int) -> OperationId:
    return OperationId(
        derive_operation_id(
            step_id=step_id,
            operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL + ordinal,
        )
    )


def _record(
    operation_id: OperationId,
    *,
    run_id: str | None,
    origin: StepOperationOrigin | CodeOperationOrigin | CodeRunOperationOrigin,
    name: str = "shell.execute",
) -> OperationRecord:
    return OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=operation_id,
        context_id=ContextId("context-1"),
        run_id=(
            None
            if run_id is None or isinstance(origin, CodeRunOperationOrigin)
            else RunId(run_id)
        ),
        origin=origin,
        request=SyscallRequest(
            name=SyscallName(name),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId(f"{operation_id}:requested"),
        requested_at=OccurredAt(1.0),
        deadline_at=None,
        phase=OperationPhase.REQUEST_COMMITTED,
    )


# The naive answers, retained here only as the oracle.


def _oracle_get(
    operations: tuple[OperationRecord, ...],
    operation_id: OperationId,
) -> OperationRecord | None:
    return next(
        (item for item in operations if item.operation_id == operation_id),
        None,
    )


def _oracle_origin_step(
    operations: tuple[OperationRecord, ...],
    operation: OperationRecord,
) -> StepId | None:
    origin = operation.origin
    if isinstance(origin, StepOperationOrigin):
        return origin.step_id
    if isinstance(origin, CodeRunOperationOrigin):
        return None
    parent = _oracle_get(operations, origin.code_operation_id)
    if parent is None or not isinstance(parent.origin, StepOperationOrigin):
        raise AssertionError("the generator only parents Code operations on Steps")
    return parent.origin.step_id


def _oracle_submitted(
    operations: tuple[OperationRecord, ...],
    step_id: StepId,
) -> tuple[OperationRecord, ...]:
    return tuple(
        item
        for item in operations
        if isinstance(item.origin, StepOperationOrigin)
        and item.origin.step_id == step_id
    )


def _oracle_originated(
    operations: tuple[OperationRecord, ...],
    step_id: StepId,
) -> tuple[OperationRecord, ...]:
    return tuple(
        item for item in operations if _oracle_origin_step(operations, item) == step_id
    )


def _oracle_of_run(
    operations: tuple[OperationRecord, ...],
    run_id: RunId,
) -> tuple[OperationRecord, ...]:
    return tuple(item for item in operations if item.run_id == run_id)


def _oracle_decision(
    operations: tuple[OperationRecord, ...],
    step_id: StepId,
) -> OperationRecord | None:
    return _oracle_get(operations, _decision_id(str(step_id)))


_ORIGIN_KINDS = st.sampled_from(("step", "code", "code_run", "decision"))


@st.composite
def _operations(draw: st.DrawFn) -> tuple[OperationRecord, ...]:
    """A Context's history holding Step, Code, event and decision operations."""

    kinds = draw(st.lists(_ORIGIN_KINDS, min_size=0, max_size=14))
    records: list[OperationRecord] = []
    code_parents: list[OperationRecord] = []
    recorded_ids: set[OperationId] = set()
    for position, kind in enumerate(kinds):
        step_id = _STEPS[draw(st.integers(min_value=0, max_value=len(_STEPS) - 1))]
        run_id = _step_run(step_id)
        if kind == "decision":
            operation_id = _decision_id(step_id)
            if operation_id in recorded_ids:
                continue
            record = _record(
                operation_id,
                run_id=run_id,
                origin=StepOperationOrigin(step_id=StepId(step_id)),
                name="model.infer",
            )
        elif kind == "step" or (kind == "code" and not code_parents):
            record = _record(
                _sandbox_id(step_id, position),
                run_id=run_id,
                origin=StepOperationOrigin(step_id=StepId(step_id)),
            )
        elif kind == "code":
            parent = code_parents[
                draw(st.integers(min_value=0, max_value=len(code_parents) - 1))
            ]
            record = _record(
                OperationId(f"code-{position}"),
                run_id=str(parent.run_id),
                origin=CodeOperationOrigin(code_operation_id=parent.operation_id),
            )
        else:
            record = _record(
                OperationId(f"code-run-{position}"),
                run_id=run_id,
                origin=CodeRunOperationOrigin(
                    claim_message_id=MessageId(f"claim-{position}")
                ),
            )
        if record.operation_id in recorded_ids:
            continue
        recorded_ids.add(record.operation_id)
        records.append(record)
        if isinstance(record.origin, StepOperationOrigin):
            code_parents.append(record)
    return tuple(records)


def _assert_every_query_matches_the_oracle(state: OperationState) -> None:
    operations = state.operations
    for record in operations:
        assert state.get(record.operation_id) is _oracle_get(
            operations, record.operation_id
        )
        assert state.require(record.operation_id) is record
        assert state.origin_step_id(record) == _oracle_origin_step(operations, record)
    assert state.get(OperationId("nothing-recorded")) is None
    for step in _STEPS:
        step_id = StepId(step)
        assert state.submitted_by_step(step_id) == _oracle_submitted(
            operations, step_id
        )
        assert state.originated_by_step(step_id) == _oracle_originated(
            operations, step_id
        )
        assert state.decision_of(step_id) == _oracle_decision(operations, step_id)
    for run in _RUNS:
        run_id = RunId(run)
        assert state.of_run(run_id) == _oracle_of_run(operations, run_id)


@given(operations=_operations())
def test_every_query_equals_the_naive_walk_it_replaced(
    operations: tuple[OperationRecord, ...],
) -> None:
    """COST-INDEX-001: one index answers every operation question."""

    _assert_every_query_matches_the_oracle(OperationState(operations=operations))


@given(operations=_operations())
def test_a_code_run_operation_belongs_to_no_step(
    operations: tuple[OperationRecord, ...],
) -> None:
    """A CodeRun's operation has no Step behind it, which is an answer."""

    state = OperationState(operations=operations)
    event_operations = tuple(
        record
        for record in operations
        if isinstance(record.origin, CodeRunOperationOrigin)
    )
    for record in event_operations:
        assert record.context_id == ContextId("context-1")
        assert record.run_id is None
        assert state.origin_step_id(record) is None
    originated = tuple(
        record for step in _STEPS for record in state.originated_by_step(StepId(step))
    )
    assert frozenset(record.operation_id for record in event_operations).isdisjoint(
        record.operation_id for record in originated
    )


def _long_history(size: int) -> tuple[OperationRecord, ...]:
    return tuple(
        _record(
            _sandbox_id(_STEPS[index % len(_STEPS)], index),
            run_id=_step_run(_STEPS[index % len(_STEPS)]),
            origin=StepOperationOrigin(step_id=StepId(_STEPS[index % len(_STEPS)])),
        )
        for index in range(size)
    )


def test_a_derived_state_answers_for_itself_and_leaves_its_source_answering() -> None:
    """COST-INDEX-002: the index is carried forward, never mutated in place."""

    for size in (10, 3_000):
        history = _long_history(size)
        state = OperationState(operations=history)
        _assert_every_query_matches_the_oracle(state)
        added = _record(
            OperationId("appended-operation"),
            run_id="run-0",
            origin=StepOperationOrigin(step_id=StepId("step-0")),
        )
        appended = state.append(added)
        _assert_every_query_matches_the_oracle(appended)
        assert appended.get(added.operation_id) is added
        assert state.get(added.operation_id) is None
        assert state.operations == history

        settled = history[size // 2].model_copy(
            update={"phase": OperationPhase.EXECUTING}
        )
        replaced = appended.replace(settled)
        _assert_every_query_matches_the_oracle(replaced)
        assert replaced.get(settled.operation_id) is settled
        assert replaced.operations[size // 2] is settled
        assert appended.get(settled.operation_id) is history[size // 2]


def test_appending_and_replacing_refuse_what_the_history_cannot_hold() -> None:
    """A duplicate id and an unrecorded replacement are refused by name."""

    first = _record(
        _sandbox_id("step-0", 0),
        run_id="run-0",
        origin=StepOperationOrigin(step_id=StepId("step-0")),
    )
    state = OperationState(operations=(first,))
    try:
        state.append(first)
    except ValueError as error:
        assert "already recorded" in str(error)
    else:
        raise AssertionError("appending a recorded OperationId must be refused")
    unknown = _record(
        OperationId("never-requested"),
        run_id="run-0",
        origin=StepOperationOrigin(step_id=StepId("step-0")),
    )
    try:
        state.replace(unknown)
    except ValueError as error:
        assert "no recorded operation to replace" in str(error)
    else:
        raise AssertionError("replacing an unrecorded operation must be refused")


def test_every_result_is_in_recorded_order_not_identity_order() -> None:
    """COST-INDEX-005: a query lists operations in the order they were requested."""

    requested = tuple(
        _record(
            _sandbox_id("step-0", index),
            run_id="run-0",
            origin=StepOperationOrigin(step_id=StepId("step-0")),
        )
        for index in range(6)
    )
    state = OperationState()
    for record in requested:
        state = state.append(record)
    expected = tuple(record.operation_id for record in requested)
    assert expected != tuple(sorted(expected, key=str))
    assert (
        tuple(
            record.operation_id for record in state.submitted_by_step(StepId("step-0"))
        )
        == expected
    )
    assert (
        tuple(
            record.operation_id for record in state.originated_by_step(StepId("step-0"))
        )
        == expected
    )
    assert (
        tuple(record.operation_id for record in state.of_run(RunId("run-0")))
        == expected
    )


def test_the_index_is_neither_serialized_nor_compared() -> None:
    """A state is worth exactly its operations: the index is derived from them."""

    history = _long_history(4)
    queried = OperationState(operations=history)
    _assert_every_query_matches_the_oracle(queried)
    untouched = OperationState(operations=history)

    assert queried == untouched
    assert queried.model_dump() == untouched.model_dump()
    assert set(queried.model_dump()) == {"operations"}


@given(st.lists(st.one_of(st.sampled_from(_RUNS), st.none()), min_size=1, max_size=12))
def test_operation_references_follow_context_order_across_executions(
    readers: list[str | None],
) -> None:
    state = OperationState()
    expected = []
    for ordinal, reader in enumerate(readers):
        record = _record(
            OperationId(f"read-{ordinal}"),
            run_id=reader,
            origin=(
                CodeRunOperationOrigin(
                    claim_message_id=MessageId(f"read-claim-{ordinal}")
                )
                if reader is None
                else StepOperationOrigin(step_id=StepId(f"read-step-{ordinal}"))
            ),
            name="operation.result.read",
        )
        record = record.model_copy(
            update={
                "request": record.request.model_copy(
                    update={"arguments": {"operation_id": "child-goal"}}
                )
            }
        )
        state = state.append(record)
        expected.append(record)
        assert state.referring_to("child-goal") == tuple(expected)
    reopened = OperationState.model_validate_json(state.model_dump_json())
    assert reopened.referring_to("child-goal") == tuple(expected)


def test_a_decision_recorded_under_an_earlier_identity_is_found() -> None:
    """A store of an earlier release names its decisions by the whole digest."""

    step_id = "57748296459c9b9a137c50a48b2ec04eb81e265b5173b51586d0b452890ee553"  # pragma: allowlist secret
    digest = "635dc2320429578fa27e065ad66d339fefeecad99b5bb3a835f2c9eabf4da6fc"  # pragma: allowlist secret
    recorded = _record(
        OperationId(digest),
        run_id="run-0",
        origin=StepOperationOrigin(step_id=StepId(step_id)),
        name="model.infer",
    )
    state = OperationState(operations=(recorded,))
    assert state.decision_of(StepId(step_id)) is recorded
    assert state.decision_of(StepId("step-0")) is None
