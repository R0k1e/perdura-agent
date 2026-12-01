"""Idle is a serialized observation after every Step-exit consequence."""

import pytest
from helpers.compound_context_facts import observations
from helpers.context_definitions import fixture_delivery_policy, no_effective_skills
from helpers.context_execution import bind_responsible, read_responsible
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.file_read_capture import CapturedFileRead
from perdura.abi.execution.file_write_capture import (
    CapturedFileWrite,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.run_idle_reason import RunIdleReason
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
)
from perdura.abi.execution.verification import VERIFY_TOOL_NAME, VerifyPassReceipt
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.results import ToolCallRecord
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.definitions import (
    context_command_definitions,
    context_message_definitions,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.context.reduced_message import finish_context_message
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import (
    CreateWorkItem,
    StartWorkItem,
    WorkItemOrigin,
)
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.execution.namespace_observation import StepNamespaceObservation
from perdura.kernel.execution.opening_brief import (
    opening_brief_message_ids,
)
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.execution.step_interruption import (
    InterruptedInboxDisposition,
    StepExecutionEvidence,
    StepFailureOrigin,
    StepInterruptionEvidence,
)
from perdura.kernel.execution.step_report import STEP_REPORT, StepReport
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.run.commands import (
    CancelRun,
    PauseRun,
    RecordStepExit,
    RunContinue,
    RunReturn,
    RunWait,
    StartRun,
    StartStep,
)
from perdura.kernel.run.idle import run_idle_view
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.messages import RUN_IDLE, RunIdle, StepExitRecorded
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
    WorkItemId,
)

C = ContextId("idle-owner")
R = RunId("idle-run")
S = StepId("idle-step")
SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("idle-test"),
)


def _message_definitions():
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    install_context_message_presentations(
        registry=registry,
        guide_registry=MessageGuideContributionRegistry(),
        additional_presentations=(),
    )
    registry.close()
    definitions, _ = compose_effective_message_definition_registry(registry)
    return definitions


def _boundary(mode=StepMode.NORMAL, layer=AgentRole.PERSONAL):
    definitions = _message_definitions()
    commands = {
        str(item.name): item
        for item in context_command_definitions(
            StepExecutionConfig(runtime_operation_timeout_seconds=5),
            message_definitions=definitions,
            skill_is_effective=no_effective_skills,
            delivery_policies=fixture_delivery_policy,
        )
    }
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=C,
                parent_context_id=None,
                layer=layer,
                title="Idle",
                goal="Observe settled inputs",
            ),
        )
    )
    lineage = ContextLineage(nodes=(state.record,))
    state = admit_run(
        state,
        RunInvocation(
            context_id=C,
            run_id=R,
            operation_id=OperationId("idle-invocation"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )

    def apply(name, data, current):
        batch = commands[name].decision(data, current)
        starting_position = int(current.log_position)
        for offset, message in enumerate(batch, start=1):
            definition = definitions.resolve_current(message.meta.name)
            reduced = finish_context_message(
                definition.reducer(current, message),
                position=LogPosition(starting_position + offset),
                schema_version=definition.schema_version,
                message=message,
                definitions=definitions,
            )
            assert isinstance(reduced, ContextState)
            current = reduced
        return current.model_copy(
            update={"log_position": LogPosition(starting_position + len(batch))}
        ), batch

    state, _ = apply(
        "run.start",
        StartRun(
            context_id=C,
            run_id=R,
            message_id=MessageId("run-start"),
            occurred_at=OccurredAt(1),
            source=SOURCE,
            opening_facts=RunOpeningFacts(),
            opening_brief_message_ids=opening_brief_message_ids(CommandId("run-start")),
        ),
        state,
    )
    lane = pending_lane_from(definitions)
    state, _ = apply(
        "run.start_step",
        StartStep(
            context_id=C,
            run_id=R,
            step_id=S,
            seq=StepSeq(0),
            attempt=1,
            inbox_message_ids=pending_inbox_ids_for_mode(
                state, state.run(R), mode, lane
            ),
            wake_message_ids=next_step_wake_message_ids(
                state, state.run(R), lane, definitions
            ),
            mode=mode,
            message_id=MessageId("step-start"),
            occurred_at=OccurredAt(2),
            source=SOURCE,
        ),
        state,
    )
    return state, apply


def _exit(transition, *, text=""):
    output = StepOutput(
        value=transition.value if isinstance(transition, RunReturn) else None
    )
    return RecordStepExit(
        context_id=C,
        run_id=R,
        step_id=S,
        attempt=1,
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED, output=output, error=None
        ),
        transition=transition,
        message_id=MessageId("step-exit"),
        occurred_at=OccurredAt(3),
        source=SOURCE,
        execution=StepExecutionRecord(
            execution_ms=0.0,
            canonical_code="pass",
            runtime_context=runtime_context(context_id=C, run_id=R, step_id=S),
            execution_result=output,
            text_output=StepTextOutput(display=text, total_characters=len(text)),
        ),
    )


@pytest.mark.parametrize("text", ["", "new observation"])
def test_a_parking_step_idles_whatever_it_printed(text):
    state, apply = _boundary()
    settled, batch = apply(
        "run.record_step_exit", _exit(RunWait(message_ids=()), text=text), state
    )
    assert settled.run(R).phase is RunPhase.WAITING
    idle = tuple(
        view for message in batch if (view := run_idle_view(message)) is not None
    )
    assert idle
    reports = tuple(
        message for message in observations(batch) if message.meta.name == STEP_REPORT
    )
    wake_ids = next_step_wake_message_ids(
        settled,
        settled.run(R),
        pending_lane_from(_message_definitions()),
        _message_definitions(),
    )
    if text:
        (reported,) = reports
        assert isinstance(reported.data, StepReport)
        assert reported.data.text_output == text
        assert reported.data.step_id == S
        assert reported.meta.caused_by == MessageId("step-exit")
    else:
        assert reports == ()
    # What a parking Step printed is read on its next wake, not one itself.
    assert wake_ids == ()
    assert idle[0].data == RunIdle(
        context_id=C, run_id=R, step_id=S, reason=RunIdleReason.WAITING
    )
    assert idle[0].meta.caused_by == MessageId("step-exit")
    assert all(frame.meta.name != RUN_IDLE for frame in settled.inbox.frames)


def test_succeeded_idle_remains_completed_even_when_return_has_stdout():
    state, apply = _boundary()
    settled, batch = apply(
        "run.record_step_exit",
        _exit(RunReturn(value=python_value_ref("result")), text="result printed"),
        state,
    )
    assert settled.run(R).phase is RunPhase.SUCCEEDED
    idle = tuple(
        view.data for message in batch if (view := run_idle_view(message)) is not None
    )
    assert idle == (
        RunIdle(context_id=C, run_id=R, step_id=S, reason=RunIdleReason.COMPLETED),
    )


def test_continuation_is_not_idle_between_steps():
    state, apply = _boundary()
    settled, batch = apply("run.record_step_exit", _exit(RunContinue()), state)
    assert settled.run(R).phase is RunPhase.RUNNING
    assert (
        tuple(view for message in batch if (view := run_idle_view(message)) is not None)
        == ()
    )


def test_a_return_committed_while_cancelling_settles_the_goal_and_the_run():
    # The Step record and the goal agree: the Step completed with a return, so
    # the Run succeeds and the goal records the outcome despite the late cancel.
    state, apply = _boundary(layer=AgentRole.WORKSPACE)
    cancelling, _ = apply(
        "run.cancel",
        CancelRun(
            context_id=C,
            run_id=R,
            message_id=MessageId("cancel"),
            occurred_at=OccurredAt(3),
            source=SOURCE,
        ),
        state,
    )
    settled, batch = apply(
        "run.record_step_exit",
        _exit(RunReturn(value=python_value_ref("result"))),
        cancelling,
    )
    assert settled.run(R).phase is RunPhase.SUCCEEDED
    assert settled.record.goal_outcome is not None
    assert settled.record.goal_outcome.step_id == settled.run(R).step_ids[-1]


@pytest.mark.parametrize("cancelled", [False, True])
def test_next_step_receipts_follow_the_committed_run_phase(cancelled):
    state, apply = _boundary()
    if cancelled:
        state, _ = apply(
            "run.cancel",
            CancelRun(
                context_id=C,
                run_id=R,
                message_id=MessageId("cancel"),
                occurred_at=OccurredAt(3),
                source=SOURCE,
            ),
            state,
        )
    command = _exit(RunContinue(), text="observed output")
    assert command.execution is not None
    command = command.model_copy(
        update={
            "workdir_delta": command.workdir_delta.model_copy(
                update={"root": "/workspace"}
            ),
            "captured_file_reads": (
                CapturedFileRead(
                    operation_id=OperationId("captured-read"),
                    op_name="file.read",
                    path="/workspace/input.txt",
                    content_hash="read-content-hash",
                    byte_size=7,
                ),
            ),
            "captured_file_writes": (
                CapturedFileWrite(
                    operation_id=OperationId("captured-write"),
                    op_name="file.write",
                    path="/workspace/output.txt",
                    before_status=WriteContentCaptureStatus.ABSENT,
                    after_status=WriteContentCaptureStatus.CAPTURED,
                    after_text="written\n",
                ),
            ),
            "namespace_handle_types": ("ShellInvocationHandle",),
            "execution": command.execution.model_copy(
                update={
                    "namespace_observation": StepNamespaceObservation(
                        functions=(),
                        handles=(),
                        variables=(),
                        variable_memory_total_bytes=0,
                    ),
                    "tool_calls": (
                        ToolCallRecord(
                            tool_name=VERIFY_TOOL_NAME,
                            invocation_key="verified",
                            args={},
                            result=VerifyPassReceipt(label="checked").model_dump(
                                mode="json"
                            ),
                            duration_ms=1,
                        ),
                    ),
                }
            ),
        }
    )
    settled, batch = apply("run.record_step_exit", command, state)
    names = tuple(str(message.meta.name) for message in observations(batch))
    assert names.count("step.exit_recorded") == 1
    assert names.count("step.report") == (0 if cancelled else 1)
    assert names.count("step.check_receipt") == (0 if cancelled else 1)
    assert names.count("step.write_receipt") == 1
    exit_payload = next(
        item.data for item in batch if isinstance(item.data, StepExitRecorded)
    )
    assert len(exit_payload.first_reachable) == 1
    for operation_id in ("captured-read", "captured-write"):
        operation = settled.operations.get(OperationId(operation_id))
        assert operation is not None
        assert operation.context_id == C
        assert operation.run_id == R
        assert isinstance(operation.origin, StepOperationOrigin)
        assert operation.origin.step_id == S
        assert operation.phase is OperationPhase.SETTLED
        assert operation.outcome is OperationOutcome.SUCCEEDED
    assert settled.run(R).phase is (
        RunPhase.CANCELLED if cancelled else RunPhase.RUNNING
    )
    assert settled.step(S).execution == command.execution


@pytest.mark.parametrize("mode", [StepMode.MAINTENANCE, StepMode.COMPRESSION])
def test_special_wait_correction_does_not_publish_idle(mode):
    state, apply = _boundary(mode)
    settled, batch = apply(
        "run.record_step_exit", _exit(RunWait(message_ids=())), state
    )
    assert settled.run(R).phase is RunPhase.RUNNING
    assert settled.step(S).terminal.kind is StepTerminalKind.FAILED
    assert (
        tuple(view for message in batch if (view := run_idle_view(message)) is not None)
        == ()
    )


@pytest.mark.parametrize("kind", [StepTerminalKind.FAILED, StepTerminalKind.ERROR])
def test_failure_is_not_completed_or_waiting_idle(kind):
    state, apply = _boundary()
    command = _exit(RunContinue()).model_copy(
        update={
            "terminal": StepTerminal(
                kind=kind,
                output=None,
                error=StepError(
                    category=ErrorCategory.EXECUTION_FAILED,
                    developer=DeveloperDiagnostic(summary="execution failed"),
                    agent_sentence="execution failed",
                    location="idle-test",
                ),
                failure_origin=StepFailureOrigin.LIVE
                if kind is StepTerminalKind.FAILED
                else None,
            ),
            "execution": None,
        }
    )
    settled, batch = apply("run.record_step_exit", command, state)
    assert settled.run(R).phase is (
        RunPhase.FAILED if kind is StepTerminalKind.ERROR else RunPhase.RUNNING
    )
    assert (
        tuple(view for message in batch if (view := run_idle_view(message)) is not None)
        == ()
    )


def test_rejected_wait_with_unfinished_work_has_no_idle_checkpoint():
    state, apply = _boundary()
    state, _ = apply(
        "work.create",
        CreateWorkItem(
            context_id=C,
            work_item_id=WorkItemId("active"),
            goal="Keep working",
            done_when=("Finished",),
            initial_refs=(),
            origin=WorkItemOrigin.AGENT,
            message_id=MessageId("work-created"),
            occurred_at=OccurredAt(2),
        ),
        state,
    )
    state, _ = apply(
        "work.start",
        StartWorkItem(
            work_item_id=WorkItemId("active"),
            message_id=MessageId("work-started"),
            occurred_at=OccurredAt(2),
        ),
        state,
    )
    settled, batch = apply(
        "run.record_step_exit", _exit(RunWait(message_ids=())), state
    )
    assert settled.run(R).phase is RunPhase.RUNNING
    assert settled.step(S).terminal.kind is StepTerminalKind.FAILED
    assert (
        tuple(view for message in batch if (view := run_idle_view(message)) is not None)
        == ()
    )


def test_pause_waits_for_active_step_then_ends_execution():
    state, apply = _boundary()
    pausing, _ = apply(
        "run.pause",
        PauseRun(
            context_id=C,
            run_id=R,
            message_id=MessageId("pause-request"),
            occurred_at=OccurredAt(3),
            source=SOURCE,
        ),
        state,
    )
    assert pausing.run(R).phase is RunPhase.PAUSING
    assert pausing.active_step(R) is not None

    paused, _ = apply("run.record_step_exit", _exit(RunContinue()), pausing)
    assert paused.run(R).phase is RunPhase.PAUSED
    assert not paused.run(R).pause_requested
    assert paused.active_step(R) is None


def test_terminal_step_wins_a_pause_race():
    active, apply_active = _boundary()
    pausing, _ = apply_active(
        "run.pause",
        PauseRun(
            context_id=C,
            run_id=R,
            message_id=MessageId("pause-before-return"),
            occurred_at=OccurredAt(3),
            source=SOURCE,
        ),
        active,
    )
    succeeded, _ = apply_active(
        "run.record_step_exit",
        _exit(RunReturn(value=python_value_ref("done"))),
        pausing,
    )
    assert succeeded.run(R).phase is RunPhase.SUCCEEDED


@pytest.mark.parametrize(
    "mode",
    [StepMode.NORMAL, StepMode.MAINTENANCE, StepMode.COMPRESSION],
)
def test_pause_honors_interrupted_step_recovery_before_pausing(mode):
    state, apply = _boundary(mode)
    pausing, _ = apply(
        "run.pause",
        PauseRun(
            context_id=C,
            run_id=R,
            message_id=MessageId("pause-before-restart"),
            occurred_at=OccurredAt(3),
            source=SOURCE,
        ),
        state,
    )
    interrupted_exit = _exit(RunContinue()).model_copy(
        update={
            "terminal": StepTerminal(
                kind=StepTerminalKind.FAILED,
                output=None,
                error=StepError(
                    category=ErrorCategory.EXECUTION_FAILED,
                    developer=DeveloperDiagnostic(summary="runtime interrupted"),
                    agent_sentence="runtime interrupted",
                    location="pause-recovery-test",
                ),
                failure_origin=StepFailureOrigin.RUNTIME_INTERRUPTED,
                interruption=StepInterruptionEvidence(
                    recovered_by=RuntimeComponentId("pause-recovery-test"),
                    execution=StepExecutionEvidence(
                        code_began=True, outcome_unknown_operation_ids=()
                    ),
                    inbox_disposition=(
                        InterruptedInboxDisposition.RETAINED_IN_PRIOR_TURN
                    ),
                ),
            ),
            "execution": None,
        }
    )
    recovered, _ = apply("run.record_step_exit", interrupted_exit, pausing)
    assert recovered.run(R).phase is RunPhase.PAUSING
    assert recovered.run(R).pause_requested
    assert (
        recovered.step(S).terminal.failure_origin
        is StepFailureOrigin.RUNTIME_INTERRUPTED
    )


def test_cancellation_wins_a_pause_race_and_duplicate_pause_refuses():
    state, apply = _boundary()
    pausing, _ = apply(
        "run.pause",
        PauseRun(
            context_id=C,
            run_id=R,
            message_id=MessageId("pause-race"),
            occurred_at=OccurredAt(3),
            source=SOURCE,
        ),
        state,
    )
    with pytest.raises(ContextCommandRefused):
        apply(
            "run.pause",
            PauseRun(
                context_id=C,
                run_id=R,
                message_id=MessageId("duplicate-pause"),
                occurred_at=OccurredAt(4),
                source=SOURCE,
            ),
            pausing,
        )
    cancelling, _ = apply(
        "run.cancel",
        CancelRun(
            context_id=C,
            run_id=R,
            message_id=MessageId("cancel-race"),
            occurred_at=OccurredAt(5),
            source=SOURCE,
        ),
        pausing,
    )
    assert cancelling.run(R).phase is RunPhase.CANCELLING
    assert not cancelling.run(R).pause_requested
    settled, _ = apply("run.record_step_exit", _exit(RunContinue()), cancelling)
    assert settled.run(R).phase is RunPhase.CANCELLED
