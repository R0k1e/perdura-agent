import json
from typing import ClassVar

from helpers.runtime_context import runtime_context
from perdura.abi.execution.run_phase import RunPhase
from perdura.infra.persistence.message_log.codec import canonical_json
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.run.commands import RunContinue
from perdura.kernel.run.messages import StepExitRecorded
from perdura.kernel.run.step_storage import StoredStepExit
from perdura.primitive.identities import ContextId, RunId, StepId
from pydantic import BaseModel, ConfigDict, Field


class _AliasedMessagePayload(BaseModel):
    model_config = ConfigDict(frozen=True)

    message_log_exclude_fields: ClassVar[set[str]] = {"transient"}
    value: str = Field(serialization_alias="public_value")
    transient: str


def test_message_serialization_keeps_its_alias_and_field_projection() -> None:
    payload = _AliasedMessagePayload(value="中文", transient="ephemeral")

    assert canonical_json(payload) == '{"public_value":"中文"}'


def test_stored_step_exit_json_carries_its_context_run_and_execution() -> None:
    execution = StepExecutionRecord(
        execution_ms=0.0,
        runtime_context=runtime_context(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            step_id=StepId("step-1"),
        ),
        canonical_code="print('once')\n",
        execution_result=None,
        text_output="once\n",
    )
    payload = StepExitRecorded(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        step_id=StepId("step-1"),
        attempt=AttemptOrdinal(1),
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED,
            output=StepOutput(value=None),
            error=None,
        ),
        execution=execution,
        transition=RunContinue(),
        phase=RunPhase.RUNNING,
    )
    stored = json.loads(canonical_json(StoredStepExit.from_exit(payload)))
    assert stored["context_id"] == "context-1"
    assert stored["run_id"] == "run-1"
    assert stored["step_id"] == "step-1"
    assert stored["execution"]["canonical_code"] == "print('once')\n"
    assert stored["execution"]["text_output"]["display"] == "once\n"
    assert (
        stored["execution"]["observations"]["runtime"]["value"]
        == execution.runtime_context.data
    )
