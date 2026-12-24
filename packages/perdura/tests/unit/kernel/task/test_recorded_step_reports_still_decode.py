"""What a released build recorded of a Step's report is still read as it was."""

from __future__ import annotations

import json
from hashlib import sha256

import pytest
from helpers.context_definitions import context_message_registry
from helpers.long_context_history import long_context
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.context.partitions.legacy_execution import CONTEXT_STEP
from perdura.kernel.execution.models import (
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.step_report import (
    STEP_REPORT,
    StepReport,
    StepReportOutcome,
)
from perdura.kernel.messaging.actor_current_state import (
    ActorStateDigest,
    ActorStatePayload,
    ActorStateStoredRecord,
)
from perdura.kernel.messaging.actor_state_contracts import ActorStateUpgradeFailed
from perdura.kernel.run.commands import RunContinue
from perdura.kernel.run.messages import STEP_EXIT_RECORDED, StepExitRecorded
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.run.step_storage import StoredStepProjection
from perdura.primitive.identities import LogPosition
from pydantic import BaseModel, ValidationError

_EVIDENCE = pytest.mark.parametrize("evidence", [None, False, True, "invalid-boolean"])


def _step() -> StepProjection:
    """One recorded Step whose code asserted something."""

    step = long_context(runs=2, steps_per_run=1, messages_per_run=0).state.steps[0]
    assert step.execution is not None
    return step.model_copy(
        update={
            "execution": step.execution.model_copy(update={"assert_executed": True})
        }
    )


def _report(step: StepProjection) -> StepReport:
    return StepReport(
        context_id=step.context_id,
        run_id=step.run_id,
        step_id=step.step_id,
        index=step.seq,
        mode=StepMode.NORMAL,
        outcome=StepReportOutcome.COMPLETED,
        text_output="observed",
        assert_executed=True,
        discarded_variable="answer",
    )


def _exit(step: StepProjection) -> StepExitRecorded:
    return StepExitRecorded(
        context_id=step.context_id,
        run_id=step.run_id,
        step_id=step.step_id,
        attempt=step.attempt,
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED,
            output=StepOutput(value=None),
            error=None,
        ),
        execution=step.execution,
        transition=RunContinue(),
        phase=RunPhase.RUNNING,
    )


def _state_evidence(target: dict[str, object], evidence: bool | str | None) -> None:
    if evidence is None:
        del target["assert_executed"]
    else:
        target["assert_executed"] = evidence


def _decoded(name: MessageName, recorded: dict[str, object]) -> BaseModel:
    definition = context_message_registry().resolve_current(name)
    return definition.decode_payload(recorded, from_version=definition.schema_version)


@_EVIDENCE
def test_a_recorded_assertion_is_read_from_the_report(
    evidence: bool | str | None,
) -> None:
    recorded = _report(_step()).model_dump(mode="json")
    _state_evidence(recorded, evidence)
    if isinstance(evidence, str):
        with pytest.raises(ValidationError):
            _decoded(STEP_REPORT, recorded)
        return

    report = _decoded(STEP_REPORT, recorded)

    assert isinstance(report, StepReport)
    assert report.assert_executed is (evidence is True)


@_EVIDENCE
def test_a_recorded_assertion_is_read_from_the_step_exit(
    evidence: bool | str | None,
) -> None:
    recorded = _exit(_step()).model_dump(mode="json")
    _state_evidence(recorded["execution"], evidence)
    if isinstance(evidence, str):
        with pytest.raises(ValidationError):
            _decoded(STEP_EXIT_RECORDED, recorded)
        return

    ended = _decoded(STEP_EXIT_RECORDED, recorded)

    assert isinstance(ended, StepExitRecorded)
    assert ended.execution is not None
    assert ended.execution.assert_executed is (evidence is True)


@_EVIDENCE
def test_a_recorded_assertion_is_read_from_the_stored_step(
    evidence: bool | str | None,
) -> None:
    step = _step()
    recorded = StoredStepProjection.from_step(step).model_dump(mode="json")
    _state_evidence(recorded["execution"], evidence)
    payload = ActorStatePayload(json.dumps(recorded))
    stored = ActorStateStoredRecord(
        partition=CONTEXT_STEP.partition,
        record_key=CONTEXT_STEP.key(str(step.step_id)),
        ordinal=0,
        payload_json=payload,
        payload_sha256=ActorStateDigest(sha256(payload.encode()).hexdigest()),
        last_changed_position=LogPosition(1),
    )
    if isinstance(evidence, str):
        with pytest.raises(ActorStateUpgradeFailed):
            CONTEXT_STEP.decode_record(stored)
        return

    read = CONTEXT_STEP.decode_record(stored).hydrate(
        lambda base: pytest.fail(f"Initial Step refers to earlier observation {base}")
    )

    assert read.execution is not None
    assert read.execution.assert_executed is (evidence is True)


def test_a_report_recorded_before_discarded_variables_is_read() -> None:
    recorded = _report(_step()).model_dump(mode="json")
    del recorded["discarded_variable"]

    report = _decoded(STEP_REPORT, recorded)

    assert isinstance(report, StepReport)
    assert report.discarded_variable is None
    assert report.text_output == "observed"
