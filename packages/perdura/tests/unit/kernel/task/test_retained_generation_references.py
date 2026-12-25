"""A Context keeps the newest generations of its namespace lineage, whoever owns them."""

from __future__ import annotations

import pytest
from helpers.conversation_state import validated_conversation_state
from helpers.long_context_history import long_context
from hypothesis import given, settings
from hypothesis import strategies as st
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.namespace_rows import namespace_lineage
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkState
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationRef,
    NamespaceLineageEntry,
    NamespaceManifestChecksum,
)
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.inbox.models import InboxState
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.generation_recovery import retained_generation_references
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)

_OWNER = ContextId("long-context")
_FIRST = RunId("run-first")
_SECOND = RunId("run-second")
_MANIFEST = NamespaceManifestChecksum("a" * 64)


def _entry(run_id: RunId, index: int) -> NamespaceLineageEntry:
    return NamespaceLineageEntry(
        run_id=run_id,
        step_id=StepId(f"{run_id}-step-{index}"),
        generation=NamespaceGenerationRef(
            step_terminal_message_id=MessageId(f"{run_id}-terminal-{index}"),
            manifest_sha256=_MANIFEST,
        ),
    )


def _step(
    run_id: RunId,
    index: int,
    predecessor: NamespaceLineageEntry | None,
    *,
    seq: int,
) -> StepProjection:
    entry = _entry(run_id, index)
    return StepProjection(
        context_id=_OWNER,
        run_id=run_id,
        step_id=entry.step_id,
        seq=StepSeq(seq),
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId(f"{run_id}-started-{index}"),
        started_at=OccurredAt(index + 3),
        inbox_message_ids=(),
        terminal_message_id=entry.generation.step_terminal_message_id,
        terminal_at=OccurredAt(index + 3.5),
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED,
            output=StepOutput(value=None),
            error=None,
            namespace_manifest_sha256=_MANIFEST,
        ),
        namespace_predecessor=predecessor,
    )


def _run(
    run_id: RunId, phase: RunPhase, steps: tuple[StepProjection, ...]
) -> RunRecord:
    base = long_context(runs=1, steps_per_run=1, messages_per_run=0).state.runs[0]
    return base.model_copy(
        update={
            "invocation": base.invocation.model_copy(
                update={
                    "run_id": run_id,
                    "operation_id": OperationId(f"invoke:{run_id}"),
                    "name": str(run_id),
                }
            ),
            "phase": phase,
            "step_ids": tuple(step.step_id for step in steps),
        }
    )


def _lineage_state(
    runs: tuple[tuple[RunId, RunPhase, int], ...],
) -> ContextState:
    """Runs execute in order; every Step publishes and becomes the head."""

    base = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    head: NamespaceLineageEntry | None = None
    records: list[RunRecord] = []
    steps: list[StepProjection] = []
    for run_id, phase, count in runs:
        own: list[StepProjection] = []
        for index in range(count):
            own.append(_step(run_id, index, head, seq=len(steps) + len(own)))
            head = _entry(run_id, index)
        records.append(_run(run_id, phase, tuple(own)))
        steps.extend(own)
    return validated_conversation_state(
        base,
        {
            "runs": tuple(records),
            "steps": tuple(steps),
            "namespace_head": head,
            "operations": OperationState(),
            "step_prompts": StepPromptState(),
            "work": WorkState(),
            "inbox": InboxState(),
        },
    )


def test_keep_below_one_is_refused() -> None:
    state = _lineage_state(((_FIRST, RunPhase.RUNNING, 2),))
    with pytest.raises(ValueError, match="keep"):
        retained_generation_references(state, 0)


def test_a_context_without_a_head_retains_nothing() -> None:
    state = _lineage_state(((_FIRST, RunPhase.QUEUED, 0),))
    assert namespace_lineage(state, 2) == ()
    assert retained_generation_references(state, 2) == ()


@pytest.mark.parametrize(
    "phase",
    [RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED, RunPhase.RUNNING],
)
def test_a_settled_or_live_run_keeps_the_newest_two_it_wrote(phase: RunPhase) -> None:
    state = _lineage_state(((_FIRST, phase, 5),))
    assert retained_generation_references(state, 2) == (
        _entry(_FIRST, 4).generation,
        _entry(_FIRST, 3).generation,
    )


def test_the_lineage_crosses_runs_in_execution_order() -> None:
    state = _lineage_state(
        ((_FIRST, RunPhase.FAILED, 5), (_SECOND, RunPhase.RUNNING, 1))
    )
    assert namespace_lineage(state, 2) == (_entry(_SECOND, 0), _entry(_FIRST, 4))
    assert retained_generation_references(state, 2) == (
        _entry(_SECOND, 0).generation,
        _entry(_FIRST, 4).generation,
    )


def test_generations_that_left_the_lineage_are_not_retained() -> None:
    state = _lineage_state(
        ((_FIRST, RunPhase.FAILED, 5), (_SECOND, RunPhase.SUCCEEDED, 2))
    )
    assert retained_generation_references(state, 2) == (
        _entry(_SECOND, 1).generation,
        _entry(_SECOND, 0).generation,
    )


def test_a_head_that_is_not_its_owners_newest_generation_is_refused() -> None:
    state = _lineage_state(((_FIRST, RunPhase.RUNNING, 3),))
    stale = state.model_copy(update={"namespace_head": _entry(_FIRST, 1)})
    with pytest.raises(ValueError, match="newest"):
        namespace_lineage(stale, 2)


@given(
    keep=st.integers(min_value=1, max_value=4),
    first=st.integers(min_value=1, max_value=6),
    second=st.integers(min_value=0, max_value=6),
)
@settings(max_examples=80)
def test_retained_sets_partition_the_newest_keep_of_the_lineage(
    keep: int, first: int, second: int
) -> None:
    state = _lineage_state(
        ((_FIRST, RunPhase.FAILED, first), (_SECOND, RunPhase.RUNNING, second))
    )
    order = (
        *(_entry(_SECOND, index) for index in range(second - 1, -1, -1)),
        *(_entry(_FIRST, index) for index in range(first - 1, -1, -1)),
    )
    assert namespace_lineage(state, keep) == order[:keep]
    retained = retained_generation_references(state, keep)
    assert retained == tuple(entry.generation for entry in order[:keep])
