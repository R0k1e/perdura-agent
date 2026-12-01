from __future__ import annotations

import pytest
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context
from perdura.abi.execution.step_mode import StepMode
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepExecutionRecord,
    StepOutput,
)
from perdura.kernel.run.messages import StepStarted
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
)

_CONTEXT = ContextId("modes")
_RUN = RunId("run-1")
_STEP = StepId("step-1")


def _started(mode: StepMode) -> StepStarted:
    return StepStarted(
        step=StepProjection(
            context_id=_CONTEXT,
            run_id=_RUN,
            step_id=_STEP,
            seq=StepSeq(1),
            attempt=AttemptOrdinal(1),
            started_message_id=MessageId("started"),
            started_at=OccurredAt(1),
            inbox_message_ids=(),
            mode=mode,
        )
    )


def test_step_mode_is_the_closed_three_value_execution_policy() -> None:
    assert tuple(mode.value for mode in StepMode) == (
        "normal",
        "maintenance",
        "compression",
    )


def test_current_step_started_persists_mode_without_request_payload() -> None:
    started = _started(StepMode.MAINTENANCE)
    restored = StepStarted.model_validate_json(started.model_dump_json())
    assert restored.step.mode is StepMode.MAINTENANCE
    assert restored.step == started.step


def test_compression_result_has_one_unambiguous_persisted_field() -> None:
    record = StepExecutionRecord(
        execution_ms=0.0,
        canonical_code="compressed_code_history = 'index'",
        runtime_context=runtime_context(
            context_id=_CONTEXT, run_id=_RUN, step_id=_STEP
        ),
        execution_result=StepOutput(value=python_value_ref("result")),
        code_history_compaction_result="index",
        text_output="",
    )
    restored = StepExecutionRecord.model_validate_json(record.model_dump_json())
    assert restored.code_history_compaction_result == "index"
    assert restored.runtime_context == record.runtime_context


@pytest.mark.parametrize("field", ["purpose", "compaction_plan"])
def test_normal_step_started_rejects_mode_specific_request_fields(field: str) -> None:
    payload = _started(StepMode.NORMAL).model_dump(mode="python")
    payload["step"][field] = None
    with pytest.raises(ValueError):
        StepStarted.model_validate(payload)
