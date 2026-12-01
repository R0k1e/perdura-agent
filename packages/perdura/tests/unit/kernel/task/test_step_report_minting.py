"""Native Context-owned Step report minting contracts.

The recorded Run phase owns terminal suppression, including cancellation that
settles a Step whose submitted transition asked to continue.
"""

from __future__ import annotations

import json
from hashlib import sha256

import pytest
from helpers.compound_context_facts import observations
from helpers.context_definitions import context_message_registry
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    RUN_ID,
    STEP_ID,
    cancelling,
    continue_exit,
    execution_record,
    exit_command,
    project_context_batch,
    recorded_step_batch,
    state_with_active_step,
    tool_operation,
)
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.file_write_capture import (
    FILE_WRITE_OP_OPEN_WRITE,
    CapturedFileWrite,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.run_wait_reason import RunWaitReason, RunWaitReasonKind
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    SyscallName,
)
from perdura.abi.notice.message import Message
from perdura.kernel.context.current_state_contracts import CONTEXT_STEP
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepTextOutput,
)
from perdura.kernel.execution.namespace_observation import StepNamespaceObservation
from perdura.kernel.execution.observation_render import failure_boundary_statement
from perdura.kernel.execution.step_report import (
    STEP_REPORT,
    StepReport,
    StepReportOutcome,
    step_report_wakes_its_run,
)
from perdura.kernel.messaging.actor_current_state import (
    ActorStateDigest,
    ActorStatePayload,
    ActorStateStoredRecord,
    actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_contracts import ActorStateUpgradeFailed
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.commands import (
    RunContinue,
    RunFail,
    RunReturn,
    RunTransition,
    RunWait,
)
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.messages import (
    STEP_EXIT_RECORDED,
    StepExitRecorded,
)
from perdura.kernel.run.step_storage import StoredStepProjection
from perdura.primitive.identities import LogPosition, OperationId
from perdura.primitive.text import OBSERVATION_TEXT_CHAR_LIMIT
from pydantic import ValidationError

_CONTINUE = RunContinue()
_WAIT = RunWait(
    message_ids=(),
    reason=RunWaitReason(kind=RunWaitReasonKind.REQUESTED),
)
_FAIL = RunFail(
    error=RunFailure(
        category=ErrorCategory.EXECUTION_FAILED,
        developer=DeveloperDiagnostic(summary="agent code failed"),
        agent_sentence="agent code failed",
        exit_code=1,
    ),
    origin=RunFailureClaimOrigin.AGENT_CLAIMED,
)


def _reports(batch: tuple[Message, ...]) -> tuple[StepReport, ...]:
    return tuple(
        StepReport.model_validate(message.data)
        for message in observations(batch)
        if message.meta.name == STEP_REPORT
    )


def _one_report(batch: tuple[Message, ...]) -> StepReport:
    reports = _reports(batch)
    assert len(reports) == 1
    return reports[0]


def test_a_continuing_step_that_carries_something_mints_exactly_one_report() -> None:
    state = state_with_active_step()

    batch = recorded_step_batch(
        continue_exit(execution=execution_record(text_output="printed")),
        state,
    )

    assert len(_reports(batch)) == 1


def test_a_suspending_step_mints_a_report_because_its_task_continues() -> None:
    """A waiting Run is woken by its next input and reads its mailbox then."""

    state = state_with_active_step()

    batch = recorded_step_batch(
        exit_command(
            transition=_WAIT,
            execution=execution_record(text_output="printed"),
        ),
        state,
    )

    report = _one_report(batch)
    assert report.outcome is StepReportOutcome.COMPLETED


_SUCCEED = RunReturn(
    value=PythonValueRef(python_value_id=PythonValueId("0" * 64)),
)


@pytest.mark.parametrize(
    "transition",
    [_FAIL, _SUCCEED],
    ids=["fail", "succeed"],
)
def test_a_step_whose_transition_ends_its_task_mints_no_report(
    transition: RunTransition,
) -> None:
    state = state_with_active_step()

    batch = recorded_step_batch(
        exit_command(transition=transition),
        state,
    )

    assert _reports(batch) == ()


def test_a_step_settling_on_a_cancelling_task_mints_no_report() -> None:
    """The recorded transition is the Run's phase, not the Command's ask.

    A Run already in `CANCELLING` commits a cancelled Run for a Step that
    asked to continue, so this is the shape that makes "the transition the
    Command carries" the wrong criterion.
    """

    state = cancelling(state_with_active_step())

    batch = recorded_step_batch(
        continue_exit(execution=execution_record(text_output="printed")),
        state,
    )

    assert _reports(batch) == ()
    assert state.run(RUN_ID).phase is RunPhase.CANCELLING
    assert project_context_batch(state, batch).run(RUN_ID).phase is RunPhase.CANCELLED


def test_the_canonical_facts_a_skipped_report_would_have_summarised_remain() -> None:
    """STEP-REPORT-001b: an ending batch keeps every fact a report would merge.

    Stated as a relation between the two batches the same Step can commit:
    apart from the Run terminal one carries and the report the other carries,
    they hold the same canonical facts.
    """

    state = state_with_active_step()
    execution = execution_record(text_output="printed")

    ending = recorded_step_batch(
        exit_command(transition=_FAIL, execution=execution),
        state,
    )
    continuing = recorded_step_batch(
        exit_command(transition=_CONTINUE, execution=execution),
        state,
    )

    ending_names = {message.meta.name for message in observations(ending)}
    continuing_names = {message.meta.name for message in observations(continuing)}
    assert ending_names == continuing_names - {STEP_REPORT}
    ended = next(
        StepExitRecorded.model_validate(message.data)
        for message in observations(ending)
        if message.meta.name == STEP_EXIT_RECORDED
    )
    continued = next(
        StepExitRecorded.model_validate(message.data)
        for message in observations(continuing)
        if message.meta.name == STEP_EXIT_RECORDED
    )
    assert ended.execution == continued.execution == execution
    assert ended.terminal == continued.terminal


def test_a_failed_report_carries_the_error_and_its_executed_boundary() -> None:
    state = state_with_active_step()

    batch = recorded_step_batch(continue_exit(failed=True), state)

    report = _one_report(batch)
    assert report.outcome is StepReportOutcome.FAILED
    assert report.error is not None
    assert report.executed_boundary == failure_boundary_statement(
        failure_location=report.error.location
    )


def test_a_completed_report_carries_no_error_and_no_boundary() -> None:
    state = state_with_active_step()

    report = _one_report(
        recorded_step_batch(
            continue_exit(execution=execution_record(text_output="printed")),
            state,
        )
    )

    assert report.outcome is StepReportOutcome.COMPLETED
    assert (report.error, report.executed_boundary) == (None, None)


def test_a_special_step_correction_reports_the_failure_it_commits() -> None:
    """A COMPRESSION Step that asked to wait is corrected into a failure.

    The report reads the terminal this decision commits, not the exit the
    Command carried, so the corrected outcome and the corrected error are
    what it states.
    """

    state = state_with_active_step(mode=StepMode.COMPRESSION)

    batch = recorded_step_batch(
        exit_command(transition=_WAIT),
        state,
    )

    report = _one_report(batch)
    assert report.outcome is StepReportOutcome.FAILED
    assert report.error is not None
    assert report.error.category is ErrorCategory.POLICY_DENIED


def test_the_report_takes_the_display_the_execution_record_already_holds() -> None:
    """The report is the next Step's mailbox item, so it carries the display.

    A report that carried the whole source put Step n's entire output inside
    Step n+1's prompt snapshot, inbox frame and operation record, so each Step
    contained the previous one whole and the persisted payload doubled per
    Step. The bound itself is not applied here any more: the execution record
    holds the bounded display and the body it omitted
    (a-large-durable-value-is-stored-once), so this path takes both facts
    rather than re-rendering a string that is already bounded -- a second pass
    omits nothing and would report `text_truncated` False for a Step whose
    output really was truncated.
    """

    state = state_with_active_step()
    limit = OBSERVATION_TEXT_CHAR_LIMIT
    truncated = StepTextOutput(
        display="head" + "\n\u2500\u2500 omitted \u2500\u2500\n" + "tail",
        total_characters=limit * 20,
        body_ref=PythonValueRef(python_value_id=PythonValueId("b" * 64)),
    )

    whole = _one_report(
        recorded_step_batch(
            continue_exit(execution=execution_record(text_output="brief")),
            state,
        )
    )
    abbreviated = _one_report(
        recorded_step_batch(
            continue_exit(execution=execution_record(text_output=truncated)),
            state,
        )
    )

    assert (whole.text_output, whole.text_truncated) == ("brief", False)
    assert abbreviated.text_output == truncated.display
    assert abbreviated.text_truncated is True


def test_the_report_carries_the_handle_types_its_batch_commits() -> None:
    """Read off the sibling Messages, so the rule is not derived twice.

    What the Step wrote is not among them. `step.write_receipt` is the one
    budgeted observation of that, minted in this same batch
    (a-written-effect-comes-back-as-a-receipt), so the report states the
    Step's other facts and the write still reaches the same Run.
    """

    state = state_with_active_step()
    observed_path = "/task/notes.md"
    operations = OperationState(
        operations=(
            tool_operation(
                operation_id="op-show",
                tool_name="file.show",
                syscall_name=SyscallName("file.show"),
                result_value={"resolved_path": observed_path},
            ),
        )
    )
    command = continue_exit(
        execution=execution_record(text_output="done").model_copy(
            update={
                "namespace_observation": StepNamespaceObservation(
                    functions=(),
                    handles=(),
                    variables=(),
                    variable_memory_total_bytes=0,
                )
            }
        ),
    ).model_copy(
        update={
            "namespace_handle_types": ("ShellInvocationHandle", "CodeHandle"),
            "captured_file_writes": (
                CapturedFileWrite(
                    operation_id=OperationId("op-write"),
                    op_name=FILE_WRITE_OP_OPEN_WRITE,
                    path=observed_path,
                    before_status=WriteContentCaptureStatus.CAPTURED,
                    before_text="old",
                    after_status=WriteContentCaptureStatus.CAPTURED,
                    after_text="new",
                ),
            ),
        }
    )

    batch = recorded_step_batch(command, state, operations)

    report = _one_report(batch)
    committed_handle_types = next(
        message.data.first_reachable
        for message in batch
        if isinstance(message.data, StepExitRecorded)
    )
    assert (
        report.handles_now_reachable
        == committed_handle_types
        == ("CodeHandle", "ShellInvocationHandle")
    )
    write_fields = {"writes"}
    assert write_fields.isdisjoint(type(report).model_fields)


def test_the_report_is_addressed_to_its_own_task_and_step() -> None:
    state = state_with_active_step()

    report = _one_report(
        recorded_step_batch(
            continue_exit(execution=execution_record(text_output="printed")),
            state,
        )
    )

    assert (report.context_id, report.run_id, report.step_id) == (
        CONTEXT_ID,
        RUN_ID,
        STEP_ID,
    )
    assert (report.index, report.mode) == (
        state.step(STEP_ID).seq,
        state.step(STEP_ID).mode,
    )


def test_a_quiet_successful_step_mints_no_report() -> None:
    """SILENT-STEP-001.

    A Step that printed nothing, wrote nothing, reached no new Handle type
    and completed has nothing to report. Reporting it would be a regression
    rather than a merge: `step.exit_recorded` is admitted only for a
    non-empty text output, so such a Step produces no mailbox item today and
    must keep producing none.
    """

    state = state_with_active_step()

    batch = recorded_step_batch(
        continue_exit(execution=execution_record(text_output="")),
        state,
    )

    assert _reports(batch) == ()


def test_a_step_that_recorded_no_execution_at_all_mints_no_report() -> None:
    state = state_with_active_step()

    batch = recorded_step_batch(continue_exit(), state)

    assert _reports(batch) == ()


@pytest.mark.parametrize(
    "text_output",
    ["printed", " "],
    ids=["ordinary-output", "whitespace-is-still-output"],
)
def test_any_text_output_is_something_to_report(text_output: str) -> None:
    """The gate reads emptiness, not meaning: the Step said something."""

    state = state_with_active_step()

    batch = recorded_step_batch(
        continue_exit(execution=execution_record(text_output=text_output)),
        state,
    )

    assert _one_report(batch).text_output == text_output


def test_a_failure_is_always_something_to_report() -> None:
    """SILENT-STEP-001 admits every outcome that is not a completion.

    A Step refused at a boundary can produce no text, no write and no new
    Handle type, and the refusal is then the only thing it has to say; a gate
    that called that Step silent would delete it.
    """

    state = state_with_active_step()

    batch = recorded_step_batch(
        continue_exit(execution=execution_record(text_output=""), failed=True),
        state,
    )

    report = _one_report(batch)
    assert report.outcome is StepReportOutcome.FAILED
    assert (report.text_output, report.handles_now_reachable) == ("", ())
    assert report.executed_boundary is not None


def test_a_silent_asserting_step_keeps_its_report_and_assertion_fact() -> None:
    execution = execution_record().model_copy(update={"assert_executed": True})
    batch = recorded_step_batch(
        continue_exit(execution=execution),
        state_with_active_step(),
    )
    assert _one_report(batch).assert_executed is True


@pytest.mark.parametrize("evidence", [None, False, True, "invalid-boolean"])
def test_assertion_evidence_decodes_through_its_message_definitions(
    evidence: bool | str | None,
) -> None:
    execution = execution_record().model_copy(update={"assert_executed": True})
    batch = recorded_step_batch(
        continue_exit(execution=execution), state_with_active_step()
    )
    definitions = context_message_registry()
    for message in observations(batch):
        if message.meta.name not in (STEP_EXIT_RECORDED, STEP_REPORT):
            continue
        raw = message.data.model_dump(mode="json")
        target = raw if message.meta.name == STEP_REPORT else raw["execution"]
        if evidence is None:
            target.pop("assert_executed")
        else:
            target["assert_executed"] = evidence
        definition = definitions.resolve_current(message.meta.name)
        if isinstance(evidence, str):
            with pytest.raises(ValidationError):
                definition.decode_payload(raw, from_version=definition.schema_version)
            continue
        decoded = definition.decode_payload(raw, from_version=definition.schema_version)
        if isinstance(decoded, StepExitRecorded):
            assert decoded.execution is not None
            assert decoded.execution.assert_executed is (evidence is True)
        else:
            assert isinstance(decoded, StepReport)
            assert decoded.assert_executed is (evidence is True)


@pytest.mark.parametrize("evidence", [None, False, True, "invalid-boolean"])
def test_assertion_evidence_decodes_from_the_materialized_step_record(
    evidence: bool | str | None,
) -> None:
    state = state_with_active_step()
    execution = execution_record().model_copy(update={"assert_executed": True})
    batch = recorded_step_batch(continue_exit(execution=execution), state)
    written = project_context_batch(state, batch).steps[0]
    raw = StoredStepProjection.from_step(written).model_dump(mode="json")
    if evidence is None:
        raw["execution"].pop("assert_executed")
    else:
        raw["execution"]["assert_executed"] = evidence
    payload = ActorStatePayload(json.dumps(raw))
    stored = ActorStateStoredRecord(
        partition=CONTEXT_STEP.partition,
        record_key=actor_state_record_key(str(written.step_id)),
        ordinal=0,
        payload_json=payload,
        payload_sha256=ActorStateDigest(sha256(payload.encode()).hexdigest()),
        last_changed_position=LogPosition(1),
    )
    if isinstance(evidence, str):
        with pytest.raises(ActorStateUpgradeFailed):
            CONTEXT_STEP.decode_record(stored)
        return
    recovered = CONTEXT_STEP.decode_record(stored).hydrate(
        lambda base: pytest.fail(f"Initial Step refers to earlier observation {base}")
    )
    assert recovered.execution is not None
    assert recovered.execution.assert_executed is (evidence is True)


def test_an_omitted_call_notice_does_not_wake_an_explicit_suspend() -> None:
    report = StepReport(
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
        step_id=STEP_ID,
        index=state_with_active_step().step(STEP_ID).seq,
        mode=StepMode.NORMAL,
        outcome=StepReportOutcome.COMPLETED,
        parked=True,
        completion_notice="Later calls did not run.",
    )
    assert not step_report_wakes_its_run(report)
    assert step_report_wakes_its_run(report.model_copy(update={"parked": False}))


@pytest.mark.parametrize(
    ("code", "failed", "discarded"),
    [
        ("answer", False, "answer"),
        ("answer\nother", False, "other"),
        ("answer\npass", False, None),
        ("raise ValueError()\nanswer", True, None),
        ("answer.value", False, None),
        ("answer()", False, None),
    ],
)
def test_discarded_variable_fact_uses_only_normal_completion_evidence(
    code: str,
    failed: bool,
    discarded: str | None,
) -> None:
    execution = execution_record(text_output="observed").model_copy(
        update={"canonical_code": code}
    )
    report = _one_report(
        recorded_step_batch(
            continue_exit(execution=execution, failed=failed),
            state_with_active_step(),
        )
    )
    assert report.discarded_variable == discarded


def test_a_maintenance_step_does_not_teach_goal_completion() -> None:
    execution = execution_record(text_output="observed").model_copy(
        update={"canonical_code": "answer"}
    )
    report = _one_report(
        recorded_step_batch(
            continue_exit(execution=execution),
            state_with_active_step(mode=StepMode.MAINTENANCE),
        )
    )
    assert report.discarded_variable is None


def test_a_historical_report_without_discarded_variable_remains_readable() -> None:
    report = _one_report(
        recorded_step_batch(
            continue_exit(execution=execution_record(text_output="observed")),
            state_with_active_step(),
        )
    )
    historical = report.model_dump(mode="json")
    historical.pop("discarded_variable")
    decoded = (
        context_message_registry()
        .resolve_current(STEP_REPORT)
        .decode_payload(
            historical,
            from_version=1,
        )
    )
    assert isinstance(decoded, StepReport)
    assert decoded.discarded_variable is None
    assert decoded.text_output == report.text_output
