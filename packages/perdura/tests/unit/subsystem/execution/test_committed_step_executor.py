from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from helpers.agent_context import empty_agent_data_plane
from helpers.namespace_snapshots import namespace_observation, resident_variable
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.driver_spec import DriverKind, LlmDriverSpec
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlaneNamespaceObservation,
    AgentDefinition,
    AgentPromptWindowPolicy,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionPlan,
    CodeHistoryCompactionRequest,
    CodeHistorySourceRange,
    CompactablePrefixMode,
)
from perdura.kernel.execution.committed_step_executor import (
    CommittedStepExecution,
    LiveStepExecution,
    build_committed_step_executor,
)
from perdura.kernel.execution.directives import (
    ExecuteCommittedStep,
    StepExecutionReport,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepCompletedExit,
    StepExecutionRecord,
    StepExitKind,
    StepOutput,
)
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationAvailability,
    NamespaceGenerationFailure,
    NamespaceGenerationManifest,
    NamespaceGenerationOwner,
    NamespaceGenerationPayload,
    NamespaceGenerationRead,
    NamespaceGenerationRef,
    NamespaceLineageEntry,
    NamespaceManifestChecksum,
    NamespacePayloadChecksum,
)
from perdura.kernel.execution.namespace_observation import (
    StepNamespaceChangeCounts,
    StepNamespaceObservation,
)
from perdura.kernel.execution.namespace_transport import encode_generation
from perdura.kernel.execution.step_interruption import StepInterruptedByHostStop
from perdura.kernel.execution.step_namespace_generations import (
    PublishedStepNamespaceGenerations,
    WithdrawnStepNamespaceGenerations,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.commands import RunContinue
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)


@dataclass
class _Runtime(LiveStepExecution):
    executions: list[CommittedStepExecution] = field(default_factory=list)
    restored: list[bytes] = field(default_factory=list)
    close_calls: int = 0

    async def run(
        self,
        execution: CommittedStepExecution,
        *,
        execution_deadline: LocalDeadline,
    ) -> StepExecutionReport:
        del execution_deadline
        self.executions.append(execution)
        return StepExecutionReport(
            exit=StepCompletedExit(
                kind=StepExitKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
            ),
            transition=RunContinue(),
        )

    async def close(self) -> None:
        self.close_calls += 1

    async def dump_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes:
        del held_buffers
        return encode_generation(
            NamespaceGenerationPayload(
                availability=NamespaceGenerationAvailability.AVAILABLE,
                value_graph=b"whole-run-namespace",
                handle_bindings=(),
                observation=AgentDataPlaneNamespaceObservation(
                    functions=(),
                    handles=(),
                    variables=(),
                    variable_memory_total_bytes=0,
                ),
            )
        )

    async def restore_namespace(
        self,
        payload: bytes,
        source_step_terminal_message_id: MessageId,
        *,
        expected_step_terminal_message_id: MessageId,
        environment_replaced: bool,
    ) -> None:
        del expected_step_terminal_message_id, environment_replaced
        del source_step_terminal_message_id
        self.restored.append(payload)


@dataclass
class _CheckpointStore:
    writes: list[
        tuple[ContextId, NamespaceGenerationOwner, NamespaceGenerationManifest]
    ] = field(default_factory=list)
    restored: NamespaceGenerationRead | None = None
    deleted: list[tuple[ContextId, RunId, tuple[NamespaceGenerationRef, ...]]] = field(
        default_factory=list
    )

    def write_generation(
        self,
        context_id: ContextId,
        owner: NamespaceGenerationOwner,
        manifest: NamespaceGenerationManifest,
        *,
        base: NamespaceGenerationRef | None = None,
    ) -> NamespaceGenerationRef:
        del base
        self.writes.append((context_id, owner, manifest))
        return NamespaceGenerationRef(
            step_terminal_message_id=manifest.step_terminal_message_id,
            manifest_sha256=NamespaceManifestChecksum("1" * 64),
        )

    def read(
        self,
        context_id: ContextId,
        owner: NamespaceGenerationOwner,
        candidates: tuple[NamespaceGenerationRef, ...],
    ) -> NamespaceGenerationRead | None:
        del context_id, owner, candidates
        return self.restored

    def delete(
        self,
        context_id: ContextId,
        run_id: RunId,
        references: tuple[NamespaceGenerationRef, ...],
    ) -> None:
        self.deleted.append((context_id, run_id, references))


@dataclass
class _CheckpointObserver:
    failures: list[NamespaceGenerationFailure] = field(default_factory=list)

    def publish(self, failure: NamespaceGenerationFailure) -> None:
        self.failures.append(failure)


@dataclass
class _ExecutionBearingRuntime(_Runtime):
    async def run(
        self,
        execution: CommittedStepExecution,
        *,
        execution_deadline: LocalDeadline,
    ) -> StepExecutionReport:
        del execution_deadline
        self.executions.append(execution)
        output = StepOutput(value=python_value_ref("step-output"))
        return StepExecutionReport(
            exit=StepCompletedExit(kind=StepExitKind.COMPLETED, output=output),
            transition=RunContinue(),
            execution=StepExecutionRecord(
                execution_ms=0.0,
                canonical_code="answer = 1",
                runtime_context=runtime_context(
                    step_index=3,
                    context_id=ContextId("context-1"),
                    run_id=RunId("run-1"),
                    step_id=StepId("step-3"),
                ),
                execution_result=output,
                text_output="",
            ),
        )


@dataclass
class _ObservationSequenceRuntime(_ExecutionBearingRuntime):
    """Publishes one caller-supplied observation per `dump_namespace` call.

    Lets a test drive several sequential Steps of one real
    `CommittedStepExecutor` and control exactly what each Step's namespace
    generation observed, without a live sandbox process.
    """

    observations: list[AgentDataPlaneNamespaceObservation] = field(default_factory=list)
    shown: AgentDataPlaneNamespaceObservation | None = None
    _dumped: AgentDataPlaneNamespaceObservation | None = None

    async def run(
        self,
        execution: CommittedStepExecution,
        *,
        execution_deadline: LocalDeadline,
    ) -> StepExecutionReport:
        # What a Step is shown is what the Step before it left.
        if self._dumped is not None:
            self.shown = self._dumped
        return await super().run(execution, execution_deadline=execution_deadline)

    def shown_namespace(self) -> AgentDataPlaneNamespaceObservation | None:
        return self.shown

    async def dump_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes:
        del held_buffers
        observation = self.observations.pop(0)
        self._dumped = observation
        return encode_generation(
            NamespaceGenerationPayload(
                availability=NamespaceGenerationAvailability.AVAILABLE,
                value_graph=b"whole-task-namespace",
                handle_bindings=(),
                observation=observation,
            )
        )


@dataclass
class _RejectingGenerationStore(_CheckpointStore):
    def write_generation(
        self,
        context_id: ContextId,
        owner: NamespaceGenerationOwner,
        manifest: NamespaceGenerationManifest,
        *,
        base: NamespaceGenerationRef | None = None,
    ) -> NamespaceGenerationRef:
        del context_id, owner, manifest, base
        raise RuntimeError("generation store unavailable")


def _directive(
    *,
    run_id: str = "run-1",
    attempt: int = 2,
    step_index: int = 3,
) -> ExecuteCommittedStep:
    return ExecuteCommittedStep(
        layer=AgentRole.WORKSPACE,
        run=_run_record(run_id),
        attempt=AttemptOrdinal(attempt),
        step_id=StepId(f"step-{step_index}"),
        step_index=StepSeq(step_index),
        step_started_message_id=MessageId(f"step-started-{step_index}"),
        agent_context=AgentContext(
            definition=AgentDefinition(
                base_instructions=("Do the task.",),
            ),
            data_plane=empty_agent_data_plane(),
            visible_messages=(),
        ),
        settings=ExecutionSettings(default_model_id="model-1"),
        prior_turns=(),
        window_policy=_window_policy(),
        occurred_at=OccurredAt(10.0),
    )


def _window_policy() -> AgentPromptWindowPolicy:
    return AgentPromptWindowPolicy(
        observation_window=8,
        code_context_keep_steps=8,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )


def _run_record(run_id: str) -> RunRecord:
    context_id = ContextId("context-1")
    record = ContextRecord(
        context_id=context_id,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Context",
        instructions="Run goal",
        responsible_endpoint_id=context_endpoint_id(context_id),
    )
    lineage = ContextLineage(nodes=(record,))
    return RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=context_id,
            run_id=RunId(run_id),
            operation_id=OperationId(f"admit-{run_id}"),
        ),
        responsible_endpoint_id=context_endpoint_id(context_id),
        driver=LlmDriverSpec(kind=DriverKind.LLM, model_id=None, description=""),
        configuration=resolve_context(lineage),
        attempt=AttemptOrdinal(2),
        started_at=OccurredAt(9.0),
        system_recovery_ceiling=3,
    )


@pytest.mark.anyio
async def test_adapter_executes_only_the_bound_run_attempt() -> None:
    runtime = _Runtime()
    checkpoint_store = _CheckpointStore()
    checkpoint_observer = _CheckpointObserver()
    executor = build_committed_step_executor(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        attempt=AttemptOrdinal(2),
        runtime=runtime,
        generations=PublishedStepNamespaceGenerations(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            generation_store=checkpoint_store,
            generation_observer=checkpoint_observer,
        ),
    )

    report = await executor.execute(
        _directive(),
        execution_deadline=create_local_deadline(60.0),
    )

    assert report.exit.kind is StepExitKind.COMPLETED
    assert runtime.executions == [
        CommittedStepExecution(
            layer=AgentRole.WORKSPACE,
            run=_run_record("run-1"),
            attempt=AttemptOrdinal(2),
            step_id=StepId("step-3"),
            step_index=StepSeq(3),
            step_started_message_id=MessageId("step-started-3"),
            agent_context=_directive().agent_context,
            settings=ExecutionSettings(default_model_id="model-1"),
            prior_turns=(),
            window_policy=_window_policy(),
            occurred_at=OccurredAt(10.0),
        )
    ]

    with pytest.raises(ValueError, match="Context/Run identity"):
        await executor.execute(
            _directive(run_id="run-2"),
            execution_deadline=create_local_deadline(60.0),
        )
    with pytest.raises(ValueError, match="attempt"):
        await executor.execute(
            _directive(attempt=3),
            execution_deadline=create_local_deadline(60.0),
        )
    assert len(runtime.executions) == 1
    assert checkpoint_store.writes == []


@pytest.mark.anyio
async def test_committed_step_execution_retains_run_started_at_from_the_directive() -> (
    None
):
    """The admitted Run record reaches the runtime-facing execution object."""

    runtime = _Runtime()
    executor = build_committed_step_executor(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        attempt=AttemptOrdinal(2),
        runtime=runtime,
        generations=PublishedStepNamespaceGenerations(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            generation_store=_CheckpointStore(),
            generation_observer=_CheckpointObserver(),
        ),
    )

    await executor.execute(
        _directive(),
        execution_deadline=create_local_deadline(60.0),
    )

    assert runtime.executions[0].run.started_at == OccurredAt(9.0)


@pytest.mark.anyio
async def test_adapter_owns_runtime_close_exactly_once() -> None:
    runtime = _Runtime()
    executor = build_committed_step_executor(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        attempt=AttemptOrdinal(2),
        runtime=runtime,
        generations=PublishedStepNamespaceGenerations(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            generation_store=_CheckpointStore(),
            generation_observer=_CheckpointObserver(),
        ),
    )

    await executor.close()
    await executor.close()

    assert runtime.close_calls == 1
    with pytest.raises(RuntimeError, match="closed"):
        await executor.execute(
            _directive(),
            execution_deadline=create_local_deadline(60.0),
        )


@pytest.mark.anyio
async def test_checkpoint_failure_prevents_execution_completion() -> None:
    runtime = _ExecutionBearingRuntime()
    observer = _CheckpointObserver()
    executor = build_committed_step_executor(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        attempt=AttemptOrdinal(2),
        runtime=runtime,
        generations=PublishedStepNamespaceGenerations(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            generation_store=_RejectingGenerationStore(),
            generation_observer=observer,
        ),
    )
    report = await executor.execute(
        _directive(),
        execution_deadline=create_local_deadline(60.0),
    )

    assert report.exit.kind is StepExitKind.FAILED
    assert len(observer.failures) == 1
    assert observer.failures[0].error_type == "RuntimeError"
    # The Agent is told its code ran and only the variables were lost, never
    # the store's own error.
    error = report.exit.error
    assert error.expected is True
    assert "generation store unavailable" not in error.agent_sentence
    assert "generation store unavailable" in error.developer.summary


@pytest.mark.anyio
async def test_successful_generation_publish_returns_its_manifest_digest() -> None:
    runtime = _ExecutionBearingRuntime()
    store = _CheckpointStore()
    executor = build_committed_step_executor(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        attempt=AttemptOrdinal(2),
        runtime=runtime,
        generations=PublishedStepNamespaceGenerations(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            generation_store=store,
            generation_observer=_CheckpointObserver(),
        ),
    )

    report = await executor.execute(
        _directive(),
        execution_deadline=create_local_deadline(60.0),
    )

    assert report.namespace_manifest_sha256 == NamespaceManifestChecksum("1" * 64)
    assert len(store.writes) == 1


# The three cases this behaviour turns on:
# a Step that adds a Variable and a Handle states both classes; a Step that
# changes nothing records zero, distinguishable from a Step recorded without
# counts; the first Step of a Run counts against an empty predecessor.


@pytest.mark.anyio
async def test_step_records_the_variable_and_handle_it_added_against_its_predecessor() -> (
    None
):
    seeded_variable = resident_variable("ns.seed", estimated_bytes=10)
    first_observation = namespace_observation(seeded_variable, total_bytes=10)
    added_variable = resident_variable("ns.result", estimated_bytes=20)
    second_observation = namespace_observation(
        seeded_variable,
        added_variable,
        handles=1,
        total_bytes=30,
    )
    runtime = _ObservationSequenceRuntime(
        observations=[first_observation, second_observation]
    )
    executor = build_committed_step_executor(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        attempt=AttemptOrdinal(2),
        runtime=runtime,
        generations=PublishedStepNamespaceGenerations(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            generation_store=_CheckpointStore(),
            generation_observer=_CheckpointObserver(),
        ),
    )

    first_report = await executor.execute(
        _directive(step_index=1),
        execution_deadline=create_local_deadline(60.0),
    )
    assert first_report.execution is not None
    assert first_report.execution.namespace_observation == (
        StepNamespaceObservation.from_agent_observation(first_observation)
    )
    # The first Step of a Run was shown nothing: its one seeded Variable is
    # recorded as a change, not skipped as pre-existing.
    assert first_report.execution.namespace_change_counts == StepNamespaceChangeCounts(
        variables=1, functions=0, handles=0
    )

    second_report = await executor.execute(
        _directive(step_index=2),
        execution_deadline=create_local_deadline(60.0),
    )
    assert second_report.execution is not None
    assert second_report.execution.namespace_observation == (
        StepNamespaceObservation.from_agent_observation(second_observation)
    )
    # What Step 1 published is what Step 2 was shown: only the newly added
    # Variable and Handle are counted, and the seeded Variable is not counted
    # again.
    assert second_report.execution.namespace_change_counts == StepNamespaceChangeCounts(
        variables=1, functions=0, handles=1
    )


@pytest.mark.anyio
async def test_step_that_changes_nothing_records_zero_distinct_from_a_step_with_no_counts() -> (
    None
):
    stable_variable = resident_variable("ns.stable", estimated_bytes=5)
    unchanged_observation = namespace_observation(stable_variable, total_bytes=5)
    runtime = _ObservationSequenceRuntime(
        observations=[unchanged_observation, unchanged_observation]
    )
    executor = build_committed_step_executor(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        attempt=AttemptOrdinal(2),
        runtime=runtime,
        generations=PublishedStepNamespaceGenerations(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            generation_store=_CheckpointStore(),
            generation_observer=_CheckpointObserver(),
        ),
    )

    await executor.execute(
        _directive(step_index=1),
        execution_deadline=create_local_deadline(60.0),
    )
    second_report = await executor.execute(
        _directive(step_index=2),
        execution_deadline=create_local_deadline(60.0),
    )

    assert second_report.execution is not None
    assert second_report.execution.namespace_observation == (
        StepNamespaceObservation.from_agent_observation(unchanged_observation)
    )
    assert second_report.execution.namespace_change_counts == StepNamespaceChangeCounts(
        variables=0, functions=0, handles=0
    )
    # Zero is a recorded fact the executor wrote, not the field's own default:
    # a `StepExecutionRecord` nobody has recorded counts on carries `None`
    # instead, which the Dashboard must read as "not known" rather than as
    # this Step's real, recorded zero.
    unrecorded = StepExecutionRecord(
        execution_ms=0.0,
        canonical_code="answer = 1",
        runtime_context=runtime_context(
            step_index=3,
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            step_id=StepId("step-3"),
        ),
        execution_result=None,
        text_output="",
    )
    assert unrecorded.namespace_change_counts is None
    assert second_report.execution.namespace_change_counts is not None


@pytest.mark.anyio
@pytest.mark.parametrize("compress_first", [False, True])
async def test_step_after_recovery_counts_against_the_restored_generation_not_empty(
    compress_first: bool,
) -> None:
    recovered_variable = resident_variable("ns.recovered", estimated_bytes=8)
    recovered_observation = namespace_observation(recovered_variable, total_bytes=8)
    recovered_reference = NamespaceGenerationRef(
        step_terminal_message_id=MessageId("step-started-0:terminal"),
        manifest_sha256=NamespaceManifestChecksum("2" * 64),
    )
    recovered_payload = encode_generation(
        NamespaceGenerationPayload(
            availability=NamespaceGenerationAvailability.AVAILABLE,
            value_graph=b"restored-namespace",
            handle_bindings=(),
            observation=recovered_observation,
        )
    )
    store = _CheckpointStore(
        restored=NamespaceGenerationRead(
            reference=recovered_reference,
            payload=recovered_payload,
        )
    )
    added_variable = resident_variable("ns.new", estimated_bytes=4)
    next_observation = namespace_observation(
        recovered_variable,
        added_variable,
        total_bytes=12,
    )
    runtime = _ObservationSequenceRuntime(
        observations=[next_observation], shown=recovered_observation
    )
    executor = build_committed_step_executor(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        attempt=AttemptOrdinal(2),
        runtime=runtime,
        generations=PublishedStepNamespaceGenerations(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            generation_store=store,
            generation_observer=_CheckpointObserver(),
            recovery_generations=(
                NamespaceLineageEntry(
                    run_id=RunId("run-1"),
                    step_id=StepId("step-0"),
                    generation=recovered_reference,
                ),
            ),
        ),
    )

    if compress_first:
        compression = _directive(step_index=1).model_copy(
            update={
                "mode": StepMode.COMPRESSION,
                "code_history_compaction": CodeHistoryCompactionRequest(
                    plan=CodeHistoryCompactionPlan(
                        mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
                        source_characters=0,
                        source_step_range=CodeHistorySourceRange(
                            start_step_index=StepSeq(0), end_step_index=StepSeq(0)
                        ),
                        keep_steps=2,
                    ),
                    source_text="The previous Step established the namespace.",
                ),
            }
        )
        compressed = await executor.execute(
            compression, execution_deadline=create_local_deadline(60.0)
        )
        assert compressed.namespace_manifest_sha256 is None
        assert runtime.restored == []
        assert store.writes == []

    report = await executor.execute(
        _directive(step_index=2 if compress_first else 1),
        execution_deadline=create_local_deadline(60.0),
    )

    assert report.execution is not None
    # `ns.recovered` came from the restored generation, so this Step was shown
    # it -- only `ns.new` is counted, not both.
    assert report.execution.namespace_change_counts == StepNamespaceChangeCounts(
        variables=1, functions=0, handles=0
    )
    assert runtime.restored == [recovered_payload]


class _StoppedRestoreRuntime(_Runtime):
    async def restore_namespace(
        self,
        payload: bytes,
        source_step_terminal_message_id: MessageId,
        *,
        expected_step_terminal_message_id: MessageId,
        environment_replaced: bool,
    ) -> None:
        del payload, source_step_terminal_message_id
        del expected_step_terminal_message_id, environment_replaced
        raise StepInterruptedByHostStop("the host stop ended the sandbox start")


@pytest.mark.anyio
async def test_a_host_stop_during_restore_is_not_a_failed_generation() -> None:
    reference = NamespaceGenerationRef(
        step_terminal_message_id=MessageId("step-started-0:terminal"),
        manifest_sha256=NamespaceManifestChecksum("2" * 64),
    )
    runtime = _StoppedRestoreRuntime()
    observer = _CheckpointObserver()
    executor = build_committed_step_executor(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        attempt=AttemptOrdinal(2),
        runtime=runtime,
        generations=PublishedStepNamespaceGenerations(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            generation_store=_CheckpointStore(
                restored=NamespaceGenerationRead(
                    reference=reference, payload=b"generation"
                )
            ),
            generation_observer=observer,
            recovery_generations=(
                NamespaceLineageEntry(
                    run_id=RunId("run-1"),
                    step_id=StepId("step-0"),
                    generation=reference,
                ),
            ),
        ),
    )

    with pytest.raises(StepInterruptedByHostStop):
        await executor.execute(
            _directive(step_index=1), execution_deadline=create_local_deadline(60.0)
        )

    assert observer.failures == []
    assert runtime.executions == []


@pytest.mark.anyio
async def test_step_counts_every_change_it_lists_not_only_additions() -> None:
    kept = resident_variable("ns.kept", estimated_bytes=8)
    gone = resident_variable("ns.gone", estimated_bytes=8)
    mutated_before = resident_variable("ns.mutated", estimated_bytes=8).model_copy(
        update={"value_fingerprint": "before"}
    )
    mutated_after = mutated_before.model_copy(update={"value_fingerprint": "after"})
    runtime = _ObservationSequenceRuntime(
        observations=[namespace_observation(kept, mutated_after, total_bytes=16)],
        shown=namespace_observation(kept, gone, mutated_before, total_bytes=24),
    )
    executor = build_committed_step_executor(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        attempt=AttemptOrdinal(2),
        runtime=runtime,
        generations=PublishedStepNamespaceGenerations(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            generation_store=_CheckpointStore(),
            generation_observer=_CheckpointObserver(),
        ),
    )

    report = await executor.execute(
        _directive(step_index=1),
        execution_deadline=create_local_deadline(60.0),
    )

    assert report.execution is not None
    assert report.execution.namespace_change_counts == StepNamespaceChangeCounts(
        variables=2, functions=0, handles=0
    )


def test_adapter_contract_has_no_session_driver_or_persistence_capability() -> None:
    assert set(CommittedStepExecution.model_fields) == {
        "layer",
        "run",
        "attempt",
        "step_id",
        "step_index",
        "step_started_message_id",
        "agent_context",
        "settings",
        "prior_turns",
        "window_policy",
        "mode",
        "code_history_compaction",
        "dashboard_assembly",
        "occurred_at",
        "full_required",
        "call_result",
        "invocation",
    }
    assert set(LiveStepExecution.__dict__) >= {
        "run",
        "dump_namespace",
        "restore_namespace",
        "close",
    }


@pytest.mark.anyio
async def test_a_run_holding_no_namespace_publishes_and_restores_nothing() -> None:
    """Nothing is written and nothing is read back, and the Step says so.

    The withdrawal is a named alternative of the generation collaborator, so
    the executor asks for no dump at all rather than dumping an interpreter
    that carried nothing and publishing the result. A recorded
    `namespace_manifest_sha256` would claim a generation this run never made
    (NAMESPACE-001).
    """

    runtime = _ExecutionBearingRuntime()
    store = _CheckpointStore()
    store.restored = NamespaceGenerationRead(
        reference=NamespaceGenerationRef(
            step_terminal_message_id=MessageId("earlier-terminal"),
            manifest_sha256=NamespaceManifestChecksum("2" * 64),
        ),
        payload=b"unused",
    )
    executor = build_committed_step_executor(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        attempt=AttemptOrdinal(2),
        runtime=runtime,
        generations=WithdrawnStepNamespaceGenerations(),
    )

    report = await executor.execute(
        _directive(),
        execution_deadline=create_local_deadline(60.0),
    )

    assert report.exit.kind is StepExitKind.COMPLETED
    assert report.namespace_manifest_sha256 is None
    assert store.writes == []
    assert runtime.restored == []
    assert report.execution is not None
    assert report.execution.namespace_change_counts is None
    assert report.execution.namespace_observation is None


@pytest.mark.anyio
async def test_the_complete_runtime_still_publishes_what_this_step_observed() -> None:
    """The relation the withdrawal is judged against, on the same fixtures."""

    published_runtime = _ExecutionBearingRuntime()
    store = _CheckpointStore()
    published = build_committed_step_executor(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        attempt=AttemptOrdinal(2),
        runtime=published_runtime,
        generations=PublishedStepNamespaceGenerations(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            generation_store=store,
            generation_observer=_CheckpointObserver(),
        ),
    )
    withdrawn = build_committed_step_executor(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        attempt=AttemptOrdinal(2),
        runtime=_ExecutionBearingRuntime(),
        generations=WithdrawnStepNamespaceGenerations(),
    )

    published_report = await published.execute(
        _directive(),
        execution_deadline=create_local_deadline(60.0),
    )
    withdrawn_report = await withdrawn.execute(
        _directive(),
        execution_deadline=create_local_deadline(60.0),
    )

    assert published_report.namespace_manifest_sha256 is not None
    assert len(store.writes) == 1
    assert withdrawn_report.namespace_manifest_sha256 is None
    assert withdrawn_report.exit == published_report.exit
    assert withdrawn_report.transition == published_report.transition
