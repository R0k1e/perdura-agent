"""Canonical-source reads of code retain exact provenance and refusal bounds."""

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers.code_call_operations import CodeCallContext, open_code_call_context
from perdura.abi.execution.run_owned_operations import RunOperation
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.json import JsonObject
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.kernel.context.code_run_state import CodeRunClaim
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[CodeCallContext]:
    opened = await open_code_call_context(tmp_path)
    try:
        yield opened
    finally:
        await opened.held.close()


async def _recorded(
    context: CodeCallContext, name: str, code: str = "pass"
) -> CodeRunClaim:
    """Code of this Context that ran and ended."""

    claim = await context.held.runs(name, context.inference, code=code)
    await context.held.ends(claim)
    return claim


async def _call(context: CodeCallContext, arguments: JsonObject):
    """Running code records its read; the executor serves that call."""

    call = await context.records_call(
        RunOperation.CANONICAL_CODE.value, arguments, phase=OperationPhase.EXECUTING
    )
    return context.executor(call)


def _ctx(executor) -> SimpleNamespace:
    return SimpleNamespace(
        context_id=executor.context_id,
        run_id=None,
        operation_id=executor.operation_id,
        step_id=None,
        instance_id=LOCAL_INSTANCE_ID,
    )


async def _read(context: CodeCallContext, arguments: JsonObject):
    executor = await _call(context, arguments)
    ctx = _ctx(executor)
    prepared = await executor.prepare_operation(
        RunOperation.CANONICAL_CODE, arguments, ctx
    )
    return await prepared.invoke(ctx)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "code", ["x = 1\nreport(x)", "x" * (40 * 1024)], ids=["exact", "oversized"]
)
async def test_canonical_code_matches_the_complete_recording(context, code):
    claim = await _recorded(context, "source", code)
    result = await _read(context, {"step_id": str(claim.claim_id)})
    assert result["code_run_id"] == str(claim.code_run_id)
    assert result["canonical_code"] == code


@pytest.mark.anyio
@pytest.mark.parametrize("target", ["missing", "unrecorded", "foreign_context"])
async def test_source_read_refuses_a_step_without_matching_recorded_ownership(
    context, tmp_path, target
):
    if target == "missing":
        identity = "opaque-step-absent"
    elif target == "unrecorded":
        # An Inference of this Context that no code is recorded under.
        identity = str(context.inference.origin.operation_id)
    else:
        (tmp_path / "other").mkdir()
        other = await open_code_call_context(tmp_path / "other")
        try:
            identity = str((await _recorded(other, "theirs")).claim_id)
        finally:
            await other.held.close()
    with pytest.raises(ValueError):
        await _read(context, {"step_id": identity})


@pytest.mark.anyio
async def test_a_step_of_an_earlier_run_of_the_context_is_readable(context):
    earlier = await _recorded(context, "earlier", "report('earlier')")
    await context.held.ends(context.claim)
    await context.held.concludes(context.inference)
    context.inference = await context.held.answers(await context.held.hears("Go on"))
    context.claim = await context.held.runs("later", context.inference)
    result = await _read(context, {"step_id": str(earlier.claim_id)})
    assert result["code_run_id"] == str(earlier.code_run_id)
    assert result["canonical_code"] == "report('earlier')"


@pytest.mark.anyio
async def test_source_read_rejects_arguments_different_from_its_recorded_call(context):
    claim = await _recorded(context, "source")
    executor = await _call(context, {"step_id": str(claim.claim_id)})
    with pytest.raises(ContextAccessDenied):
        await executor.prepare_operation(
            RunOperation.CANONICAL_CODE, {"step_id": "another-step"}, _ctx(executor)
        )


@pytest.mark.anyio
@pytest.mark.parametrize("arguments", [{}, {"step_id": " "}, {"step_id": 3}])
async def test_source_read_requires_an_explicit_step_identity(context, arguments):
    with pytest.raises(ValueError, match="Step identity"):
        await _read(context, arguments)
