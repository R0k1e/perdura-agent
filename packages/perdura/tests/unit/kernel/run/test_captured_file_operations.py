"""Captured file operations and the Step exit share one native command batch."""

from helpers.compound_context_facts import observations
from helpers.context_definitions import context_commands
from helpers.context_execution import bind_responsible, read_responsible
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context
from perdura.abi.execution.file_read_capture import (
    CAPTURED_FILE_READ_OPS,
    FILE_READ_OP_OPEN_READ,
    CapturedFileRead,
)
from perdura.abi.execution.file_write_capture import (
    CAPTURED_FILE_WRITE_OPS,
    FILE_WRITE_OP_OPEN_WRITE,
    FILE_WRITE_OP_UNLINK,
    CapturedFileWrite,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    SyscallName,
)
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
    AttemptOrdinal,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.run.commands import RecordStepExit, RunContinue, StartRun, StartStep
from perdura.kernel.run.messages import STEP_EXIT_RECORDED, StepExitRecorded
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.vfs.policy.access_policy import (
    FileOperationDirection,
    file_operation_direction,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from perdura.primitive.operation_identity import derive_operation_id

_CONTEXT = ContextId("capture")
_RUN = RunId("first")
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:capture"),
)
_CONFIG = StepExecutionConfig(runtime_operation_timeout_seconds=5)


def _apply(state: ContextState, name: str, data) -> ContextState:
    definition = next(
        item for item in context_commands(_CONFIG) if str(item.name) == name
    )
    return _reduce_batch(state, definition.decision(data, state))


def _reduce_batch(state, batch):
    for message in batch:
        reducer = next(
            item.reducer
            for item in context_message_definitions()
            if item.name == message.meta.name
        )
        reduced = reducer(state, message)
        assert isinstance(reduced, ContextState)
        state = reduced
    return state


def _active_started_state() -> tuple[ContextState, StepId]:
    record = ContextRecord(
        context_id=_CONTEXT,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Capture",
        instructions="Record file effects",
    )
    state = bind_responsible(
        ContextState(
            record=record,
        )
    )
    lineage = ContextLineage(nodes=(state.record,))
    state = admit_run(
        state,
        RunInvocation(
            context_id=_CONTEXT,
            run_id=_RUN,
            operation_id=OperationId("invoke"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    state = _apply(
        state,
        "run.start",
        StartRun(
            context_id=_CONTEXT,
            run_id=_RUN,
            message_id=MessageId("started"),
            occurred_at=OccurredAt(2),
            source=_SOURCE,
            opening_facts=RunOpeningFacts(),
            opening_brief_message_ids=opening_brief_message_ids(
                CommandId("start-capture")
            ),
        ),
    )
    step_id = StepId("step-1")
    state = _apply(
        state,
        "run.start_step",
        StartStep(
            context_id=_CONTEXT,
            run_id=_RUN,
            step_id=step_id,
            seq=StepSeq(0),
            attempt=AttemptOrdinal(1),
            inbox_message_ids=(),
            message_id=MessageId("step-started"),
            occurred_at=OccurredAt(3),
            source=_SOURCE,
        ),
    )
    return state, step_id


def _exit_batch(
    state: ContextState,
    step_id: StepId,
    output: StepOutput,
    *,
    captured_file_reads=(),
    captured_file_writes=(),
):
    command = RecordStepExit(
        context_id=_CONTEXT,
        run_id=_RUN,
        step_id=step_id,
        attempt=AttemptOrdinal(1),
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED, output=output, error=None
        ),
        execution=StepExecutionRecord(
            execution_ms=0.0,
            canonical_code="pass",
            runtime_context=runtime_context(
                context_id=_CONTEXT, run_id=_RUN, step_id=step_id
            ),
            execution_result=output,
            text_output="",
        ),
        transition=RunContinue(),
        message_id=MessageId("step-completed"),
        occurred_at=OccurredAt(4),
        source=_SOURCE,
        captured_file_reads=captured_file_reads,
        captured_file_writes=captured_file_writes,
    )
    definition = next(
        item
        for item in context_commands(_CONFIG)
        if str(item.name) == "run.record_step_exit"
    )
    return definition.decision(command, state)


def _operation_id(step_id: StepId, ordinal: int) -> OperationId:
    return OperationId(
        derive_operation_id(step_id=str(step_id), operation_ordinal=ordinal)
    )


def test_captured_reads_land_as_operation_authority_facts_alongside_step_exit() -> None:
    """Each captured read becomes a recorded Operation whose name is in
    the public read classification, committed in the same batch as the Step's own exit.
    """
    state, step_id = _active_started_state()
    read = CapturedFileRead(
        operation_id=_operation_id(step_id, 2),
        op_name=FILE_READ_OP_OPEN_READ,
        path="/contexts/capture/runs/first/files/config.yaml",
        content_hash="a" * 64,
        byte_size=11,
    )
    output = StepOutput(value=python_value_ref("step-output"))

    batch = _exit_batch(state, step_id, output, captured_file_reads=(read,))

    names = tuple(message.meta.name for message in observations(batch))
    # config.yaml is a structured file this Run never showed, so the Step is
    # not silent: its report names the file (the unshown-structured-input guide).
    assert names == (
        STEP_EXIT_RECORDED,
        STEP_REPORT,
    )
    assert read.op_name in CAPTURED_FILE_READ_OPS
    assert file_operation_direction(read.op_name) is FileOperationDirection.READ

    operations = _reduce_batch(state, batch).operations
    operation = operations.require(read.operation_id)
    assert operation.phase is OperationPhase.SETTLED
    assert operation.outcome is OperationOutcome.SUCCEEDED
    assert operation.request.name == SyscallName(FILE_READ_OP_OPEN_READ)
    assert operation.request.arguments == {
        "path": "/contexts/capture/runs/first/files/config.yaml",
        "content_hash": "a" * 64,
        "byte_size": 11,
    }


def test_captured_read_never_carries_whole_file_content() -> None:
    """Enforcement item 2: a read-operation record never carries whole-file
    content by default -- only `path`, `content_hash`, and `byte_size`.
    """
    state, step_id = _active_started_state()
    read = CapturedFileRead(
        operation_id=_operation_id(step_id, 2),
        op_name=FILE_READ_OP_OPEN_READ,
        path="/contexts/capture/runs/first/files/huge.bin",
        content_hash="b" * 64,
        byte_size=10_000_000,
    )
    output = StepOutput(value=python_value_ref("step-output"))

    batch = _exit_batch(state, step_id, output, captured_file_reads=(read,))

    operations = _reduce_batch(state, batch).operations
    recorded = operations.require(read.operation_id)
    assert set(recorded.request.arguments.keys()) == {
        "path",
        "content_hash",
        "byte_size",
    }


def test_reads_and_writes_both_land_in_the_same_step_exit_batch() -> None:
    """READ-CAPTURE-SCENARIO-005: reads and writes from one Step both land,
    discriminated by direction, in the same exit batch.
    """
    state, step_id = _active_started_state()
    read = CapturedFileRead(
        operation_id=_operation_id(step_id, 2),
        op_name=FILE_READ_OP_OPEN_READ,
        path="/contexts/capture/runs/first/files/config.yaml",
        content_hash="c" * 64,
        byte_size=11,
    )
    write = CapturedFileWrite(
        operation_id=_operation_id(step_id, 3),
        op_name=FILE_WRITE_OP_OPEN_WRITE,
        path="/contexts/capture/runs/first/files/output.txt",
        before_status=WriteContentCaptureStatus.ABSENT,
        before_text=None,
        after_status=WriteContentCaptureStatus.CAPTURED,
        after_text="new content",
    )
    output = StepOutput(value=python_value_ref("step-output"))

    batch = _exit_batch(
        state,
        step_id,
        output,
        captured_file_writes=(write,),
        captured_file_reads=(read,),
    )

    operations = _reduce_batch(state, batch).operations

    anchor = next(
        message for message in batch if message.meta.name == STEP_EXIT_RECORDED
    )
    assert isinstance(anchor.data, StepExitRecorded)
    assert anchor.data.captured_files is not None
    assert anchor.data.captured_files.reads == (read,)
    assert anchor.data.captured_files.writes == (write,)
    assert tuple(record.operation_id for record in operations.operations) == (
        write.operation_id,
        read.operation_id,
    )
    read_recorded = operations.require(read.operation_id)
    write_recorded = operations.require(write.operation_id)
    assert read_recorded.request.name == SyscallName(FILE_READ_OP_OPEN_READ)
    assert write_recorded.request.name == SyscallName(FILE_WRITE_OP_OPEN_WRITE)
    assert (
        read_recorded.terminal_message_id
        == write_recorded.terminal_message_id
        == anchor.meta.id
    )


def test_no_captured_reads_behaves_exactly_as_before() -> None:
    state, step_id = _active_started_state()
    output = StepOutput(value=python_value_ref("step-output"))
    batch = _exit_batch(state, step_id, output)
    assert tuple(message.meta.name for message in observations(batch)) == (
        STEP_EXIT_RECORDED,
    )


def test_captured_writes_land_as_operation_authority_facts_alongside_step_exit() -> (
    None
):
    """Item 6: each captured write becomes a recorded Operation whose name is
    in the public write classification, committed in the same batch as the Step's own exit.
    """
    state, step_id = _active_started_state()
    write = CapturedFileWrite(
        operation_id=_operation_id(step_id, 2),
        op_name=FILE_WRITE_OP_OPEN_WRITE,
        path="/contexts/capture/runs/first/files/report.txt",
        before_status=WriteContentCaptureStatus.CAPTURED,
        before_text="old contents",
        after_status=WriteContentCaptureStatus.CAPTURED,
        after_text="new contents",
    )
    output = StepOutput(value=python_value_ref("step-output"))

    batch = _exit_batch(state, step_id, output, captured_file_writes=(write,))

    names = tuple(message.meta.name for message in observations(batch))
    assert names == (STEP_EXIT_RECORDED,)
    assert write.op_name in CAPTURED_FILE_WRITE_OPS
    assert file_operation_direction(write.op_name) is FileOperationDirection.WRITE

    operations = _reduce_batch(state, batch).operations
    operation = operations.require(write.operation_id)
    assert operation.phase is OperationPhase.SETTLED
    assert operation.outcome is OperationOutcome.SUCCEEDED
    assert operation.request.name == SyscallName(FILE_WRITE_OP_OPEN_WRITE)
    assert operation.request.arguments == {
        "path": "/contexts/capture/runs/first/files/report.txt",
        "before_status": "captured",
        "before_text": "old contents",
        "before_sha256": None,
        "after_status": "captured",
        "after_text": "new contents",
        "after_sha256": None,
    }


def test_over_threshold_before_never_fabricates_text_and_stays_distinct_from_absent() -> (
    None
):
    """Item 7 + item 8.

    An over-threshold before-capture carries no `before_text` (never fabricated
    or truncated placeholder text), and its `before_status` ("over_threshold")
    is a different value than a genuine "no prior file" ("absent") -- the two
    must never collapse into the same representation.
    """
    state, step_id = _active_started_state()
    uncapturable = CapturedFileWrite(
        operation_id=_operation_id(step_id, 2),
        op_name=FILE_WRITE_OP_OPEN_WRITE,
        path="/contexts/capture/runs/first/files/huge.bin",
        before_status=WriteContentCaptureStatus.OVER_THRESHOLD,
        before_text=None,
        after_status=WriteContentCaptureStatus.CAPTURED,
        after_text="small now",
    )
    new_file = CapturedFileWrite(
        operation_id=_operation_id(step_id, 3),
        op_name=FILE_WRITE_OP_OPEN_WRITE,
        path="/contexts/capture/runs/first/files/brand-new.txt",
        before_status=WriteContentCaptureStatus.ABSENT,
        before_text=None,
        after_status=WriteContentCaptureStatus.CAPTURED,
        after_text="hello",
    )
    output = StepOutput(value=python_value_ref("step-output"))

    batch = _exit_batch(
        state, step_id, output, captured_file_writes=(uncapturable, new_file)
    )

    operations = _reduce_batch(state, batch).operations

    uncapturable_recorded = operations.require(uncapturable.operation_id)
    assert uncapturable_recorded.request.arguments["before_status"] == "over_threshold"
    assert uncapturable_recorded.request.arguments["before_text"] is None

    new_file_recorded = operations.require(new_file.operation_id)
    assert new_file_recorded.request.arguments["before_status"] == "absent"
    assert new_file_recorded.request.arguments["before_text"] is None

    # The two refusal reasons never collapse into the same representation.
    assert (
        uncapturable_recorded.request.arguments["before_status"]
        != new_file_recorded.request.arguments["before_status"]
    )


def test_deletion_captures_before_content_with_no_after_file() -> None:
    """`_sandboxed_unlink`-shaped capture: real before content, absent after."""
    state, step_id = _active_started_state()
    deletion = CapturedFileWrite(
        operation_id=_operation_id(step_id, 2),
        op_name=FILE_WRITE_OP_UNLINK,
        path="/contexts/capture/runs/first/files/scratch.txt",
        before_status=WriteContentCaptureStatus.CAPTURED,
        before_text="temporary content",
        after_status=WriteContentCaptureStatus.ABSENT,
        after_text=None,
    )
    output = StepOutput(value=python_value_ref("step-output"))

    batch = _exit_batch(state, step_id, output, captured_file_writes=(deletion,))

    operations = _reduce_batch(state, batch).operations
    recorded = operations.require(deletion.operation_id)
    assert recorded.request.name == SyscallName(FILE_WRITE_OP_UNLINK)
    assert recorded.request.arguments["before_text"] == "temporary content"
    assert recorded.request.arguments["after_status"] == "absent"
    assert recorded.request.arguments["after_text"] is None
