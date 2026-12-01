"""Retention follows native typed Run/Step/Operation references."""

from helpers.context_definitions import context_commands
from helpers.declared_waker_fixtures import (
    STEP_ID,
    delivery,
    execution_record,
    exit_command,
    inbox,
    reduce_fact,
    state_with_active_step,
    state_with_prior_run,
    tool_operation,
)
from helpers.python_values import python_value_ref
from perdura.abi.execution.long_text import LongTextMarker, LongTextMarkerBody
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.abi.json import project_boundary_model
from perdura.abi.tool.handle_ready import CodeHandleIdentity
from perdura.abi.tool.results import ToolCallRecord
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.goal import ContextGoalReturned, ContextGoalSignature
from perdura.kernel.context.python_value_retention import retained_python_value_refs
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    StepExecutionRecord,
    StepTextOutput,
)
from perdura.kernel.execution.runtime_context import RecordedStepRuntimeContext
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.commands import RunContinue, RunReturn
from perdura.kernel.run.definitions import RECORD_STEP_EXIT
from perdura.primitive.text import OBSERVATION_TEXT_CHAR_LIMIT


def _completed(
    execution: StepExecutionRecord,
    *,
    returned: PythonValueRef | None = None,
    state: ContextState | None = None,
) -> ContextState:
    state = state_with_active_step() if state is None else state
    execution = execution.model_copy(
        update={
            "runtime_context": RecordedStepRuntimeContext.record(
                execution.runtime_context.decode().model_copy(
                    update={"step": state.step(STEP_ID).seq}
                )
            )
        }
    )
    command = exit_command(execution=execution)
    command = command.model_copy(
        update={
            "terminal": command.terminal.model_copy(
                update={"output": execution.execution_result}
            ),
            "transition": RunContinue()
            if returned is None
            else RunReturn(value=returned),
        }
    )
    definition = next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if item.name == RECORD_STEP_EXIT
    )
    for fact in definition.decision(command, state):
        state = reduce_fact(state, fact)
    return state


def test_retained_python_values_follow_typed_run_and_code_result_references() -> None:
    arguments_ref = python_value_ref("run", "arguments")
    contract_ref = python_value_ref("run", "contract")
    run_result_ref = python_value_ref("run", "result")
    code_result_ref = python_value_ref("code", "result")
    step_result_ref = python_value_ref("step-output")
    state = _completed(
        execution_record(value=step_result_ref), state=state_with_prior_run()
    )
    prior = state.steps[0]
    prior = prior.model_copy(
        update={
            "terminal": prior.terminal.model_copy(
                update={
                    "output": prior.terminal.output.model_copy(
                        update={"value": run_result_ref}
                    )
                }
            )
        }
    )
    record = state.record.model_copy(
        update={
            "goal_signature": ContextGoalSignature(
                arguments=arguments_ref,
                return_contract=contract_ref,
                return_contract_excerpt="str",
            ),
            "goal_outcome": ContextGoalReturned(
                message_id=prior.terminal_message_id,
                occurred_at=prior.terminal_at,
                execution_id=prior.run_id,
                step_id=prior.step_id,
                value=run_result_ref,
            ),
        }
    )
    code = tool_operation(
        operation_id="code",
        tool_name="code",
        arguments={
            "identity": CodeHandleIdentity(code_id="code-1", name="watcher").model_dump(
                mode="json"
            )
        },
        result_value=code_result_ref.model_dump(mode="json"),
    )
    updated = ContextState.model_validate(
        {
            **state.model_dump(mode="python"),
            "record": record,
            "steps": (prior, *state.steps[1:]),
            "operations": OperationState(operations=(code,)),
        }
    )
    assert retained_python_value_refs(updated) == frozenset(
        {arguments_ref, contract_ref, run_result_ref, code_result_ref, step_result_ref}
    )


def test_retained_python_values_do_not_infer_references_from_arbitrary_json() -> None:
    state = state_with_active_step()
    fake_ref = python_value_ref("untrusted-json")
    operation = tool_operation(
        operation_id="arbitrary",
        tool_name="plugin.call",
        arguments=fake_ref.model_dump(mode="json"),
        result_value=fake_ref.model_dump(mode="json"),
    )
    updated = ContextState.model_validate(
        {
            **state.model_dump(mode="python"),
            "operations": OperationState(operations=(operation,)),
        }
    )
    assert retained_python_value_refs(updated) == frozenset()


def test_retained_python_values_include_a_truncated_steps_text_output_body_ref() -> (
    None
):
    body_ref = PythonValueRef(python_value_id=PythonValueId("b" * 64))
    state = _completed(
        execution_record(
            text_output=StepTextOutput(
                display="head",
                total_characters=OBSERVATION_TEXT_CHAR_LIMIT + 4,
                body_ref=body_ref,
            )
        )
    )
    assert retained_python_value_refs(state) == frozenset({body_ref})


def test_retained_python_values_ignore_an_untruncated_steps_absent_body_ref() -> None:
    state = _completed(execution_record(text_output="brief"))
    assert state.steps[0].execution.text_output.body_ref is None
    assert retained_python_value_refs(state) == frozenset()


def test_retained_python_values_collect_long_text_markers() -> None:
    references = tuple(
        PythonValueRef(python_value_id=PythonValueId(character * 64))
        for character in "cdef"
    )
    markers = tuple(
        project_boundary_model(
            LongTextMarker(
                long_text=LongTextMarkerBody(
                    ref=reference, total_characters=32_001, display="head"
                )
            )
        )
        for reference in references
    )
    state = _completed(
        execution_record(
            tool_calls=(
                ToolCallRecord(
                    invocation_key="call-1",
                    duration_ms=1,
                    tool_name="shell.get",
                    args={},
                    result={"stdout": markers[0]},
                ),
            )
        )
    )
    frame, row = delivery("inbox-marker", wake_eligible=True, position=1)
    operation = tool_operation(
        operation_id="long-text",
        tool_name="plugin.call",
        arguments={"payload": markers[1]},
        result_value={"stdout": markers[2]},
    )
    updated = ContextState.model_validate(
        {
            **state.model_dump(mode="python"),
            "operations": OperationState(operations=(operation,)),
            "inbox": inbox(
                (frame.model_copy(update={"payload": {"gist": markers[3]}}), row)
            ),
        }
    )
    assert retained_python_value_refs(updated) == frozenset(references)
