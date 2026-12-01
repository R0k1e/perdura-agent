"""Native Run canonical-source reads retain exact provenance and refusal bounds."""

from dataclasses import replace

import pytest
from helpers.run_canonical_code import canonical_source_executor, recorded_step
from perdura.abi.execution.run_owned_operations import RunOperation
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.primitive.identities import ContextId, StepId


def _set_reading_window(ports, step_id: StepId, floor: int) -> None:
    window = RetainedTurnWindow.jumping(bound=1, ceiling=1, floor=floor)
    ports.state = ports.state.model_copy(
        update={
            "steps": tuple(
                step.model_copy(update={"retained_turn_window": window})
                if step.step_id == step_id
                else step
                for step in ports.state.steps
            )
        }
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "code", ["x = 1\nreport(x)", "x" * (40 * 1024)], ids=["exact", "oversized"]
)
async def test_canonical_code_matches_the_complete_recording(tmp_path, code):
    executor, ports = canonical_source_executor(tmp_path, (code,))
    step_id = recorded_step(executor, ports)
    arguments = {"step_id": str(step_id)}
    ports.record_request(executor, arguments)
    assert await executor.run(RunOperation.CANONICAL_CODE, arguments) == {
        "step_id": str(step_id),
        "canonical_code": code,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("target", ["missing", "unrecorded", "foreign_context"])
async def test_source_read_refuses_a_step_without_matching_recorded_ownership(
    tmp_path, target
):
    executor, ports = canonical_source_executor(tmp_path, (None,), runs=2)
    step_id = recorded_step(executor, ports)
    if target == "missing":
        step_id = type(step_id)("opaque-step-absent")
    elif target == "foreign_context":
        step = ports.state.step(step_id).model_copy(
            update={"context_id": ContextId("foreign")}
        )
        ports.state = ports.state.model_copy(
            update={
                "steps": tuple(
                    step if item.step_id == step_id else item
                    for item in ports.state.steps
                )
            }
        )
    arguments = {"step_id": str(step_id)}
    if target != "foreign_context":
        ports.record_request(executor, arguments)
    else:
        # Inject a corrupt read projection after a valid recorded source request.
        changed = ports.state
        ports.state = canonical_source_executor(tmp_path, (None,), runs=2)[1].state
        ports.record_request(executor, arguments)
        ports.state = ports.state.model_copy(update={"steps": changed.steps})
    with pytest.raises(ValueError):
        await executor.run(RunOperation.CANONICAL_CODE, arguments)


@pytest.mark.anyio
async def test_a_step_of_an_earlier_run_of_the_context_is_readable(tmp_path):
    executor, ports = canonical_source_executor(tmp_path, ("pass",), runs=2)
    recorded_step(executor, ports)
    earlier = next(
        step
        for step in ports.state.steps_of(ports.state.runs[0].invocation.run_id)
        if step.execution is not None
    )
    arguments = {"step_id": str(earlier.step_id)}
    ports.record_request(executor, arguments)
    assert await executor.run(RunOperation.CANONICAL_CODE, arguments) == {
        "step_id": str(earlier.step_id),
        "canonical_code": earlier.execution.canonical_code,
    }


@pytest.mark.anyio
async def test_out_of_window_source_is_absent_after_validating_the_call(tmp_path):
    source = "secret-source = 1\n"
    executor, ports = canonical_source_executor(tmp_path, (source,))
    target = recorded_step(executor, ports)
    arguments = {"step_id": str(target)}
    withdrawn = replace(executor, past_is_retrievable=False)
    with pytest.raises(ContextAccessDenied):
        await withdrawn.run(RunOperation.CANONICAL_CODE, arguments)
    ports.record_request(executor, arguments)
    _set_reading_window(ports, executor.step_id, floor=0)
    visible = await withdrawn.run(RunOperation.CANONICAL_CODE, arguments)
    assert visible == {"step_id": str(target), "canonical_code": source}
    _set_reading_window(ports, executor.step_id, floor=1)
    withheld = await withdrawn.run(RunOperation.CANONICAL_CODE, arguments)
    assert withheld == {"step_id": str(target), "canonical_code": None}
    assert source not in str(withheld)


@pytest.mark.anyio
async def test_source_read_rejects_arguments_different_from_its_recorded_call(tmp_path):
    executor, ports = canonical_source_executor(tmp_path, ("pass",))
    ports.record_request(executor, {"step_id": str(recorded_step(executor, ports))})
    with pytest.raises(ContextAccessDenied):
        await executor.run(RunOperation.CANONICAL_CODE, {"step_id": "another-step"})


@pytest.mark.anyio
@pytest.mark.parametrize("arguments", [{}, {"step_id": " "}, {"step_id": 3}])
async def test_source_read_requires_an_explicit_step_identity(tmp_path, arguments):
    executor, ports = canonical_source_executor(tmp_path, ("pass",))
    ports.record_request(executor, arguments)
    with pytest.raises(ValueError, match="Step identity"):
        await executor.run(RunOperation.CANONICAL_CODE, arguments)
