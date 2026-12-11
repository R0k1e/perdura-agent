"""Settling a Step's captured file operations appends them as one batch."""

from __future__ import annotations

from functools import reduce

import pytest
from helpers.captured_file_history import (
    CAPTURE_CONTEXT,
    CAPTURE_RUN,
    capture_step,
    captured_reads,
    settle_reads,
    settled_history,
)
from perdura.abi.execution.syscall import CodeOperationOrigin
from perdura.kernel.operation.records import NativeOperationState
from perdura.primitive.identities import OperationId

STEPS = tuple(capture_step(step) for step in range(12))


def _answers(state: NativeOperationState, referred: OperationId) -> dict:
    """Every question the operation index answers, asked of `state`."""

    return {
        "operations": state.operations,
        "positions": [state.position(op.operation_id) for op in state.operations],
        "origins": [state.origin_step_id(op) for op in state.operations],
        "submitted": [state.submitted_by_step(step) for step in STEPS],
        "originated": [state.originated_by_step(step) for step in STEPS],
        "of_run": state.of_run(CAPTURE_RUN),
        "of_context": state.of_context(CAPTURE_CONTEXT),
        "invoked": state.invoked_by(CAPTURE_RUN, "call-1"),
        "referring": state.referring_to(referred),
    }


def _batch(history: NativeOperationState):
    settled = settle_reads(NativeOperationState(), step=9, count=4).operations
    in_batch_parent = settled[1]
    child = settled[0].model_copy(
        update={
            "operation_id": OperationId("code-child"),
            "origin": CodeOperationOrigin(
                code_operation_id=in_batch_parent.operation_id
            ),
            "request": settled[0].request.model_copy(
                update={
                    "invocation_key": "call-1",
                    "arguments": {"operation_id": history.operations[0].operation_id},
                }
            ),
        }
    )
    earlier_child = settled[2].model_copy(
        update={
            "operation_id": OperationId("history-child"),
            "origin": CodeOperationOrigin(
                code_operation_id=history.operations[2].operation_id
            ),
        }
    )
    return (*settled[:2], child, *settled[2:], earlier_child)


@pytest.mark.parametrize("indexed", [True, False])
def test_a_batch_append_equals_appending_each_record(indexed: bool) -> None:
    history = settled_history(steps=3, reads_per_step=4)
    referred = history.operations[0].operation_id
    if indexed:
        _answers(history, referred)
    batch = _batch(history)

    batched = history.append_many(batch)
    one_by_one = reduce(lambda state, record: state.append(record), batch, history)
    rebuilt = NativeOperationState.model_construct(
        operations=(*history.operations, *batch)
    )

    assert _answers(batched, referred) == _answers(rebuilt, referred)
    assert _answers(one_by_one, referred) == _answers(rebuilt, referred)
    assert history.append_many(()) is history


@pytest.mark.parametrize("repeat", ["history", "batch"])
def test_a_batch_refuses_a_duplicate_as_appending_each_would(repeat: str) -> None:
    history = settled_history(steps=2, reads_per_step=3)
    batch = settle_reads(NativeOperationState(), step=5, count=3).operations
    duplicate = history.operations[1] if repeat == "history" else batch[0]
    batch = (*batch[:2], duplicate, *batch[2:])

    with pytest.raises(ValueError) as one_by_one:
        reduce(lambda state, record: state.append(record), batch, history)
    with pytest.raises(ValueError) as batched:
        history.append_many(batch)

    assert str(batched.value) == str(one_by_one.value)


def test_settling_a_step_exit_records_every_capture_in_order() -> None:
    history = settled_history(steps=2, reads_per_step=3)
    captures = captured_reads(7, 5)

    settled = settle_reads(history, step=7, count=5)

    assert settled.operations[: len(history.operations)] == history.operations
    assert [
        operation.operation_id
        for operation in settled.operations[len(history.operations) :]
    ] == [read.operation_id for read in captures.reads]
    assert [
        operation.operation_id
        for operation in settled.submitted_by_step(capture_step(7))
    ] == [read.operation_id for read in captures.reads]
