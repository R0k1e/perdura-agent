"""The Context's namespace head moves with each generation-bearing terminal commit."""

from __future__ import annotations

from helpers.context_definitions import context_commands
from helpers.context_execution import bind_responsible, read_responsible
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationRef,
    NamespaceLineageEntry,
    NamespaceManifestChecksum,
)
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.run.commands import (
    RecordStepExit,
    RunContinue,
    RunFail,
    RunTransition,
    StartRun,
    StartStep,
)
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.generation_recovery import namespace_lineage
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
)

_CONTEXT = ContextId("research")
_FIRST = RunId("first")
_SECOND = RunId("second")
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test"),
)


def _apply(state: ContextState, name: str, data: object) -> ContextState:
    definition = next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if str(item.name) == name
    )
    for message in definition.decision(data, state):
        reducer = next(
            item.reducer
            for item in context_message_definitions()
            if item.name == message.meta.name
        )
        result = reducer(state, message)
        assert isinstance(result, ContextState)
        state = result
    return state


def _admit(state: ContextState, run_id: RunId) -> ContextState:
    lineage = ContextLineage(nodes=(state.record,))
    return admit_run(
        state,
        RunInvocation(
            context_id=_CONTEXT,
            run_id=run_id,
            operation_id=OperationId(f"invoke-{run_id}"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )


def _context() -> ContextState:
    initial = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=_CONTEXT,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Research",
                instructions="Durable goal",
            ),
        )
    )
    return _admit(initial, _FIRST)


def _start(state: ContextState, run_id: RunId) -> ContextState:
    return _apply(
        state,
        "run.start",
        StartRun(
            context_id=_CONTEXT,
            run_id=run_id,
            message_id=MessageId(f"{run_id}-started"),
            occurred_at=OccurredAt(1),
            source=_SOURCE,
            opening_facts=RunOpeningFacts(),
            opening_brief_message_ids=opening_brief_message_ids(
                CommandId(f"{run_id}-start")
            ),
        ),
    )


def _settle_step(
    state: ContextState,
    run_id: RunId,
    index: int,
    *,
    manifest: str | None,
    transition: RunTransition | None = None,
) -> ContextState:
    step_id = StepId(f"{run_id}-step-{index}")
    state = _apply(
        state,
        "run.start_step",
        StartStep(
            context_id=_CONTEXT,
            run_id=run_id,
            step_id=step_id,
            seq=state.next_step_seq(),
            attempt=1,
            inbox_message_ids=(),
            message_id=MessageId(f"{step_id}-started"),
            occurred_at=OccurredAt(2 + index),
            source=_SOURCE,
        ),
    )
    return _apply(
        state,
        "run.record_step_exit",
        RecordStepExit(
            context_id=_CONTEXT,
            run_id=run_id,
            step_id=step_id,
            attempt=1,
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=None),
                error=None,
                namespace_manifest_sha256=None
                if manifest is None
                else NamespaceManifestChecksum(manifest * 64),
            ),
            transition=transition or RunContinue(),
            message_id=MessageId(f"{step_id}-terminal"),
            occurred_at=OccurredAt(2.5 + index),
            source=_SOURCE,
        ),
    )


def _entry(run_id: RunId, index: int, manifest: str) -> NamespaceLineageEntry:
    step_id = StepId(f"{run_id}-step-{index}")
    return NamespaceLineageEntry(
        run_id=run_id,
        step_id=step_id,
        generation=NamespaceGenerationRef(
            step_terminal_message_id=MessageId(f"{step_id}-terminal"),
            manifest_sha256=NamespaceManifestChecksum(manifest * 64),
        ),
    )


def test_a_generation_bearing_terminal_commit_moves_the_head() -> None:
    running = _start(_context(), _FIRST)
    assert running.namespace_head is None
    first = _settle_step(running, _FIRST, 0, manifest="a")
    assert first.namespace_head == _entry(_FIRST, 0, "a")
    assert first.step(StepId("first-step-0")).namespace_predecessor is None
    second = _settle_step(first, _FIRST, 1, manifest="b")
    assert second.namespace_head == _entry(_FIRST, 1, "b")
    assert second.step(StepId("first-step-1")).namespace_predecessor == (
        _entry(_FIRST, 0, "a")
    )


def test_a_terminal_without_a_generation_leaves_the_head() -> None:
    first = _settle_step(_start(_context(), _FIRST), _FIRST, 0, manifest="a")
    unchanged = _settle_step(first, _FIRST, 1, manifest=None)
    assert unchanged.namespace_head == first.namespace_head


def test_the_lineage_follows_execution_order_across_runs() -> None:
    failed = _settle_step(
        _settle_step(_start(_context(), _FIRST), _FIRST, 0, manifest="a"),
        _FIRST,
        1,
        manifest="b",
        transition=RunFail(
            error=RunFailure(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="stop here"),
                agent_sentence="stop here",
                exit_code=1,
            ),
            origin=RunFailureClaimOrigin.AGENT_CLAIMED,
        ),
    )
    later = _settle_step(
        _start(_admit(failed, _SECOND), _SECOND), _SECOND, 0, manifest="c"
    )
    assert namespace_lineage(later, 2) == (
        _entry(_SECOND, 0, "c"),
        _entry(_FIRST, 1, "b"),
    )
    assert namespace_lineage(later, 3)[2] == _entry(_FIRST, 0, "a")
