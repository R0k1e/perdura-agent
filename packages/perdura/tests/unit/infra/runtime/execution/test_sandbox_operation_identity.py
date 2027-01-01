from __future__ import annotations

import contextvars

from hypothesis import given
from hypothesis import strategies as st
from perdura.infra.runtime.sandbox.process_state import (
    CURRENT_SUBMISSION_SCOPE,
    SandboxProcessContext,
    SubmissionScope,
)
from perdura.primitive.identities import ContextId, OperationId, RunId, StepId
from perdura.primitive.operation_identity import (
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
    first.current_step_id = StepId(step_id)
    second.current_step_id = StepId(step_id)

    assert first.next_operation_id() == second.next_operation_id()
    assert first.next_operation_id() == second.next_operation_id()

    other = SandboxProcessContext(
        context_id=ContextId("sandbox-context"),
        run_id=RunId("sandbox-run"),
        runtime_identity="sandbox-runtime",
        patch={},
        workdir="/sandbox",
    )
    other.current_step_id = StepId(other_step_id)
    if other_step_id != step_id:
        assert other.next_operation_id() != first.next_operation_id()


def test_two_submissions_with_one_token_derive_the_same_operations() -> None:
    context = SandboxProcessContext(
        context_id=ContextId("sandbox-context"),
        run_id=RunId("sandbox-run"),
        runtime_identity="sandbox-runtime",
        patch={},
        workdir="/sandbox",
    )

    def submitted() -> list[OperationId]:
        CURRENT_SUBMISSION_SCOPE.set(SubmissionScope(current_step_id=StepId("step-1")))
        return [context.next_operation_id(), context.next_operation_id()]

    first = contextvars.copy_context().run(submitted)
    second = contextvars.copy_context().run(submitted)

    assert first == second
    assert first == [
        derive_operation_id(step_id="step-1", operation_ordinal=ordinal)
        for ordinal in (
            FIRST_SANDBOX_OPERATION_ORDINAL,
            FIRST_SANDBOX_OPERATION_ORDINAL + 1,
        )
    ]
