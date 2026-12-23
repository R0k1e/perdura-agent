"""Retention follows native typed Run/Step/Operation references."""

from helpers.context_definitions import historical_context_commands as context_commands
from helpers.declared_waker_fixtures import (
    STEP_ID,
    execution_record,
    exit_command,
    reduce_fact,
    state_with_active_step,
    state_with_prior_run,
    tool_operation,
)
from helpers.historical_step_commands import RECORD_STEP_EXIT
from helpers.python_values import python_value_ref
from perdura.abi.execution.long_text import LongTextMarker, LongTextMarkerBody
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.abi.json import project_boundary_model
from perdura.abi.plugin.resource import ResourceDigest
from perdura.abi.tool.handle_ready import CodeHandleIdentity
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.python_value_retention import (
    discardable_value_digests,
    retained_python_value_refs,
    text_value_refs,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.value_commands import message_values
from perdura.kernel.context.value_index import (
    ResultBodyValue,
    StoredValue,
    ValueIndex,
    ValueKind,
)
from perdura.kernel.execution.models import (
    StepExecutionRecord,
)
from perdura.kernel.execution.runtime_context import RecordedStepRuntimeContext
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.commands import RunContinue, RunReturn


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
            ExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if item.name == RECORD_STEP_EXIT
    )
    for fact in definition.decision(command, state):
        state = reduce_fact(state, fact)
    return state


def test_retained_python_values_follow_typed_run_and_code_result_references() -> None:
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
            "steps": (prior, *state.steps[1:]),
            "operations": OperationState(operations=(code,)),
        }
    )
    assert retained_python_value_refs(updated) == frozenset(
        {run_result_ref, code_result_ref, step_result_ref}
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


def _stored(kind: ValueKind, character: str, digest: str | None = None) -> StoredValue:
    return StoredValue(
        kind=kind,
        python_value_id=PythonValueId(character * 64),
        digest=ResourceDigest((digest or character) * 64),
    )


def test_cleanup_deletes_only_python_values_nothing_retained_names() -> None:
    retained = _stored(ValueKind.PYTHON_VALUE, "a")
    unreferenced = _stored(ValueKind.PYTHON_VALUE, "b")
    shares_text_bytes = _stored(ValueKind.PYTHON_VALUE, "c", digest="d")
    long_text = _stored(ValueKind.LONG_TEXT, "d")
    result_body = ResultBodyValue(digest=ResourceDigest("e" * 64), size=4096)
    state = state_with_active_step().model_copy(
        update={
            "value_index": ValueIndex(
                entries=(
                    retained,
                    unreferenced,
                    shares_text_bytes,
                    long_text,
                    result_body,
                )
            )
        }
    )

    assert discardable_value_digests(state, frozenset({retained.ref})) == frozenset(
        {unreferenced.digest}
    )
    assert text_value_refs(state) == (long_text.ref,)


def test_a_fact_indexes_the_values_it_names_with_their_kind() -> None:
    text = PythonValueRef(python_value_id=PythonValueId("c" * 64), digest="d" * 64)
    value = PythonValueRef(python_value_id=PythonValueId("e" * 64), digest="f" * 64)
    recorded_before = PythonValueRef(python_value_id=PythonValueId("1" * 64))
    marker = project_boundary_model(
        LongTextMarker(
            long_text=LongTextMarkerBody(
                ref=text, total_characters=32_001, display="head"
            )
        )
    )

    found = message_values(
        {
            "stdout": marker,
            "result": value.model_dump(mode="json"),
            "old": recorded_before.model_dump(mode="json"),
        }
    )

    assert found == (
        StoredValue(
            kind=ValueKind.LONG_TEXT,
            python_value_id=text.python_value_id,
            digest=ResourceDigest("d" * 64),
        ),
        StoredValue(
            kind=ValueKind.PYTHON_VALUE,
            python_value_id=value.python_value_id,
            digest=ResourceDigest("f" * 64),
        ),
    )
    index = ValueIndex().with_entries(found)
    assert index.with_entries(found) is index
