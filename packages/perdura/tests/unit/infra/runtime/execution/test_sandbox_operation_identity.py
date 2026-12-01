from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.primitive.identities import ContextId, RunId, StepId, StepSeq
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    FIRST_SANDBOX_OPERATION_ORDINAL,
    derive_operation_id,
)


@given(
    step_id=st.text(alphabet="abc012-_", min_size=1, max_size=30),
    other_step_id=st.text(alphabet="xyz789-_", min_size=1, max_size=30),
)
def test_operation_identity_depends_only_on_canonical_step_and_ordinal(
    step_id: str,
    other_step_id: str,
) -> None:
    first = SandboxProcessContext(
        context_id=ContextId("sandbox-context"),
        run_id=RunId("sandbox-run"),
        runtime_identity="sandbox-runtime",
        patch={},
        workdir="/sandbox",
    )
    second = SandboxProcessContext(
        context_id=ContextId("sandbox-context"),
        run_id=RunId("sandbox-run"),
        runtime_identity="sandbox-runtime",
        patch={},
        workdir="/different",
    )
    first.begin_step_identity(
        step_id=StepId(step_id),
        step_index=StepSeq(0),
        first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
    )
    second.begin_step_identity(
        step_id=StepId(step_id),
        step_index=StepSeq(0),
        first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
    )

    assert first.next_operation_id() == second.next_operation_id()
    assert first.next_operation_id() == second.next_operation_id()

    other = SandboxProcessContext(
        context_id=ContextId("sandbox-context"),
        run_id=RunId("sandbox-run"),
        runtime_identity="sandbox-runtime",
        patch={},
        workdir="/sandbox",
    )
    other.begin_step_identity(
        step_id=StepId(other_step_id),
        step_index=StepSeq(0),
        first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
    )
    if other_step_id != step_id:
        assert other.next_operation_id() != first.next_operation_id()


def test_begin_step_identity_resets_ordinal_without_code_derived_identity() -> None:
    context = SandboxProcessContext(
        context_id=ContextId("sandbox-context"),
        run_id=RunId("sandbox-run"),
        runtime_identity="sandbox-runtime",
        patch={},
        workdir="/sandbox",
    )
    context.begin_step_identity(
        step_id=StepId("step-1"),
        step_index=StepSeq(0),
        first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
    )
    first = context.next_operation_id()
    decision_operation = derive_operation_id(
        step_id="step-1", operation_ordinal=DECISION_OPERATION_ORDINAL
    )
    assert str(first) != decision_operation
    context.next_operation_id()

    context.begin_step_identity(
        step_id=StepId("step-1"),
        step_index=StepSeq(0),
        first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
    )

    assert context.next_operation_id() == first
