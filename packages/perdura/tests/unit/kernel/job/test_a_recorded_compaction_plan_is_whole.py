"""The plan a released build recorded for compressing its code history."""

from __future__ import annotations

import pytest
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionPlan,
    CodeHistorySourceRange,
    CompactablePrefixMode,
)
from perdura.primitive.identities import StepSeq
from pydantic import ValidationError


@pytest.mark.parametrize("missing_field", ("mode", "source_characters"))
def test_a_recorded_compaction_plan_requires_its_current_dimensions(
    missing_field: str,
) -> None:
    plan = CodeHistoryCompactionPlan(
        mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
        source_characters=0,
        source_step_range=CodeHistorySourceRange(
            start_step_index=StepSeq(0), end_step_index=StepSeq(0)
        ),
        keep_steps=0,
    )
    recorded = plan.model_dump(mode="json")
    assert CodeHistoryCompactionPlan.model_validate(recorded) == plan
    del recorded[missing_field]

    with pytest.raises(ValidationError) as refused:
        CodeHistoryCompactionPlan.model_validate(recorded)

    assert refused.value.errors()[0]["loc"] == (missing_field,)
    assert refused.value.errors()[0]["type"] == "missing"
