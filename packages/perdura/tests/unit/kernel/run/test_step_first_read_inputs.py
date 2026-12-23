"""First-read receipts use this Run's canonical Operation authority."""

from helpers.compound_context_facts import observations
from helpers.context_definitions import historical_context_commands as context_commands
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context
from perdura.abi.execution.file_read_capture import (
    FILE_READ_OP_OPEN_READ,
    CapturedFileRead,
)
from perdura.abi.execution.file_write_capture import (
    FILE_WRITE_OP_OPEN_WRITE,
    CapturedFileWrite,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.syscall import (
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.workdir_snapshot import WorkdirSnapshotDelta
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkState
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.step_write_receipt import (
    FIRST_READ_INPUT_LIMIT,
    STEP_WRITE_RECEIPT,
    StepWriteReceipt,
)
from perdura.kernel.execution.step_write_receipt_transform import (
    agent_visible_receipt,
    step_write_receipt_guide,
)
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.commands import RecordStepExit, RunContinue
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
)

_RUN = RunId("run-1")
_OTHER_RUN = RunId("run-0")
_STEP = StepId("run-1:step-1")
_WORKDIR = "/contexts/long-context/runs/run-1/workdir"
_INPUT = "inputs/alpha.pdf"
_PRODUCT = f"{_WORKDIR}/digest.md"
_NO_OPERATIONS = OperationState()
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:first-read"),
)


def _recorded_read(
    operation_id: str, path: str, *, run_id: RunId = _RUN
) -> OperationRecord:
    return OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(operation_id),
        context_id=LONG_CONTEXT_ID,
        run_id=run_id,
        origin=StepOperationOrigin(step_id=StepId(f"{run_id}:step-0")),
        request=SyscallRequest(
            name=SyscallName(FILE_READ_OP_OPEN_READ),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"path": path, "content_hash": "abc", "byte_size": 4},
        ),
        request_message_id=MessageId(f"{operation_id}-requested"),
        deadline_at=None,
        requested_at=OccurredAt(2),
        phase=OperationPhase.REQUEST_COMMITTED,
    )


def _exit(
    *,
    reads: tuple[CapturedFileRead, ...] = (),
    writes: tuple[CapturedFileWrite, ...] = (),
    operations: OperationState = _NO_OPERATIONS,
) -> tuple[Message, StepWriteReceipt]:
    recorded = long_context(
        runs=2,
        steps_per_run=2,
        messages_per_run=0,
    ).state
    state = ContextState.model_validate(
        {
            **recorded.model_dump(mode="python"),
            "operations": OperationState(
                operations=(*recorded.operations.operations, *operations.operations)
            ),
            "work": WorkState(),
        }
    )
    output = StepOutput(value=python_value_ref("step-output"))
    command = RecordStepExit(
        context_id=LONG_CONTEXT_ID,
        run_id=_RUN,
        step_id=_STEP,
        attempt=AttemptOrdinal(1),
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED, output=output, error=None
        ),
        execution=StepExecutionRecord(
            execution_ms=0.0,
            canonical_code="pass",
            runtime_context=runtime_context(
                context_id=LONG_CONTEXT_ID, run_id=_RUN, step_id=_STEP, step_index=1
            ),
            execution_result=output,
            text_output="",
        ),
        transition=RunContinue(),
        message_id=MessageId("step-completed"),
        occurred_at=OccurredAt(9001),
        source=_SOURCE,
        captured_file_reads=reads,
        captured_file_writes=writes,
        workdir_delta=WorkdirSnapshotDelta(root=_WORKDIR, available=True),
    )
    definition = next(
        item
        for item in context_commands(
            ExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if str(item.name) == "run.record_step_exit"
    )
    batch = definition.decision(command, state)
    receipts = [
        message
        for message in observations(batch)
        if message.meta.name == STEP_WRITE_RECEIPT
    ]
    assert len(receipts) == 1
    payload = receipts[0].data
    assert isinstance(payload, StepWriteReceipt)
    return receipts[0], payload


def _text_write() -> CapturedFileWrite:
    return CapturedFileWrite(
        operation_id=OperationId("op-write-1"),
        op_name=FILE_WRITE_OP_OPEN_WRITE,
        path=_PRODUCT,
        before_status=WriteContentCaptureStatus.ABSENT,
        before_text=None,
        after_status=WriteContentCaptureStatus.CAPTURED,
        after_text="digest\n",
    )


def _read_capture(path: str = _INPUT) -> CapturedFileRead:
    return CapturedFileRead(
        operation_id=OperationId("op-read-1"),
        op_name=FILE_READ_OP_OPEN_READ,
        path=path,
        content_hash="abc",
        byte_size=4,
    )


def _guide(message: Message) -> tuple[str, ...]:
    return step_write_receipt_guide(message, AgentViewContext())


def test_a_first_read_and_a_write_in_one_step_are_named_in_the_receipt() -> None:
    message, payload = _exit(reads=(_read_capture(),), writes=(_text_write(),))

    assert payload.first_read_inputs == (_INPUT,)
    sentence = _guide(message)[-1]
    written = tuple(entry.path for entry in payload.receipt.changed)
    assert _INPUT in sentence
    assert written == ("digest.md",)


def test_absolute_first_read_paths_stay_in_evidence_without_entering_the_guide() -> (
    None
):
    message, payload = _exit(reads=(_read_capture(),), writes=(_text_write(),))
    absolute = "/implementation/cache.lock"
    payload = payload.model_copy(update={"first_read_inputs": (absolute,)})
    message = message.model_copy(update={"data": payload})

    assert payload.first_read_inputs == (absolute,)
    assert _guide(message) == ()


def test_the_sentence_attaches_no_sample_of_the_read_input() -> None:
    """`CapturedFileRead` carries a hash and a size; neither is quoted."""

    message, _payload = _exit(reads=(_read_capture(),), writes=(_text_write(),))
    sentence = _guide(message)[-1]

    captured_input_hash = "abc"
    captured_product_content = "digest\n"
    assert captured_input_hash not in sentence
    assert captured_product_content not in sentence


def test_a_repeated_read_does_not_trigger_the_sentence() -> None:
    """The answer comes from the Operation authority's recorded read paths.

    MBX-003: the guide's fixed three-sentence preamble is now stated once in
    the static instruction ([inbound_observation], commit f22a9cfdc), so a
    receipt with no first-read sentence and a fully-shown text product (no
    docs snapshot to offer file.show/check with, no checkable WorkItem) now
    renders no guide line at all.
    """

    operations = OperationState(operations=(_recorded_read("op-read-earlier", _INPUT),))

    message, payload = _exit(
        reads=(_read_capture(),),
        writes=(_text_write(),),
        operations=operations,
    )

    assert payload.first_read_inputs == ()
    assert _guide(message) == ()


def test_another_runs_earlier_read_does_not_make_this_read_a_repeat() -> None:
    """`previously unread` is scoped to the Run, which OperationRecord names."""

    operations = OperationState(
        operations=(_recorded_read("op-read-elsewhere", _INPUT, run_id=_OTHER_RUN),)
    )

    _message_, payload = _exit(
        reads=(_read_capture(),),
        writes=(_text_write(),),
        operations=operations,
    )

    assert payload.first_read_inputs == (_INPUT,)


def test_a_shell_read_is_invisible_to_the_second_injection_point() -> None:
    """Read capture is the Python interception layer, and this states it.

    A Step that read its input by running a command in the Shell produces no
    capture at all, so the receipt says nothing about the read -- rather than
    implying the Step read nothing.
    """

    message, payload = _exit(writes=(_text_write(),))

    assert payload.first_read_inputs == ()
    # MBX-003: the preamble is now static-instruction text, not a guide line;
    # see test_a_repeated_read_does_not_trigger_the_sentence above.
    assert _guide(message) == ()


def test_a_step_that_read_and_wrote_nothing_textual_mints_no_sentence() -> None:
    """Both halves are required: co-occurrence is the whole claim."""

    binary_write = _text_write().model_copy(
        update={
            "after_status": WriteContentCaptureStatus.NOT_UTF8,
            "after_text": None,
        }
    )

    _message_, payload = _exit(reads=(_read_capture(),), writes=(binary_write,))

    assert payload.first_read_inputs == ()


def test_first_read_inputs_over_the_limit_are_counted() -> None:
    reads = tuple(
        _read_capture(f"/mnt/papers/{index}.pdf").model_copy(
            update={"operation_id": OperationId(f"op-read-{index}")}
        )
        for index in range(FIRST_READ_INPUT_LIMIT + 2)
    )

    _message, payload = _exit(reads=reads, writes=(_text_write(),))
    visible = agent_visible_receipt(
        payload.receipt, inputs_not_listed=payload.inputs_not_listed
    )

    assert len(payload.first_read_inputs) == FIRST_READ_INPUT_LIMIT
    assert payload.inputs_not_listed == 2
    assert visible["inputs_not_listed"] == 2
