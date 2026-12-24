"""Native Run Handle history retains bounded recorded evidence and exact ownership.

Only the admission/read transport is isolated. The real Handle, Host operation
request decoder and ContextAgentReads execute against canonical Context state.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.long_context_history import long_context
from helpers.upgraded_history import upgraded_state
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextHostOperation,
    parse_context_request,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    PermissionUnavailableError,
)
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_agent_reads import ContextAgentReads
from perdura.app.context_execution_port import (
    ContextExecutionAccess,
    ContextExecutionMessages,
)
from perdura.app.context_host_operations import ContextHostOperations
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import StepTextOutput
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import LogPosition, OperationId, SchemaVersion


def _state() -> ContextState:
    state = long_context(
        runs=2,
        steps_per_run=2,
        messages_per_run=0,
    ).state
    steps = list(state.steps)
    for index in range(2):
        step = steps[index]
        assert step.execution is not None
        steps[index] = step.model_copy(
            update={
                "execution": step.execution.model_copy(
                    update={
                        "reasoning_content": f"Considering step {index}.",
                        "intent_summary": "Finish the step.",
                        "text_output": StepTextOutput(
                            display=f"output {index}", total_characters=8
                        ),
                    }
                )
            }
        )
    return upgraded_state(state.model_copy(update={"steps": tuple(steps)}))


async def _recorded_message(context_id, message_id):
    """The Message that ended one CodeRun, at the position its Step ended at."""

    order = [record.settled_message_id for record in _state().code_runs.records]
    return LogPosition(order.index(message_id) + 1), SchemaVersion(1), MagicMock()


def _boundary(state: ContextState, monkeypatch: pytest.MonkeyPatch):
    caller = ContextCaller(
        context_id=state.record.context_id,
        run_id=state.code_runs.admissions[-1].origin.run_id,
        operation_id=OperationId("history-read"),
    )
    coordinator = ContextAdmissionCoordinator()
    access = MagicMock(spec=ContextExecutionAccess)
    access.validate_call = AsyncMock(return_value=state)
    access.validate_preparation = AsyncMock(return_value=state)
    access.target = AsyncMock(return_value=state)
    access.preparation_target = AsyncMock(return_value=state)
    messages = MagicMock(spec=ContextExecutionMessages)
    messages.get_message = _recorded_message
    reads = ContextAgentReads(
        access=access,
        messages=messages,
        coordinator=coordinator,
        directory=ContextDirectory,
    )
    host = ContextHostOperations(
        workspaces=MagicMock(),
        instance=MagicMock(),
        deliveries=MagicMock(),
        access=access,
        coordinator=coordinator,
        reads=reads,
        runs=MagicMock(),
        settings=MagicMock(),
        secrets=MagicMock(),
        plugins=MagicMock(),
        capabilities=MagicMock(),
        run_control=MagicMock(),
        lifecycle=MagicMock(),
        messages=MagicMock(),
    )

    class CurrentLineage:
        async def lineage(self, context_id):
            assert context_id == state.record.context_id
            return ContextLineage(nodes=(state.record,))

    live = ContextLivePermissions(state.record.context_id, CurrentLineage())
    context = MagicMock(spec=StepKernelCtx)
    context.instance_id = LOCAL_INSTANCE_ID
    context.context_id = caller.context_id
    context.run_id = caller.run_id
    context.operation_id = caller.operation_id
    context.context_operations = host

    async def require_permissions(
        requirements, *, ownership=(), reason="", disclosure=None, refusal_aliases=()
    ):
        decision = await live.resolve(
            requirements, ownership=ownership, refusal_aliases=refusal_aliases
        )
        if decision.denied:
            raise PermissionDeniedError(decision.denied)
        if decision.missing:
            raise PermissionUnavailableError(decision.missing)

    context.require_permissions = require_permissions

    class Wire:
        async def sys_call(self, name: str, arguments: JsonObject):
            operation = ContextHostOperation(name)
            prepared = await host.prepare(
                operation,
                parse_context_request(operation, arguments),
                ctx=context,
            )
            try:
                await require_permissions(
                    prepared.requirements,
                    ownership=prepared.ownership,
                    refusal_aliases=prepared.refusal_aliases,
                )
                return await prepared.invoke(context)
            finally:
                prepared.close()

    monkeypatch.setattr("perdura.abi.tool.agent_handle.get_sandbox_ctx", Wire)
    handle = AgentHandle(context_id=state.record.context_id)
    return handle, access


@pytest.mark.anyio
async def test_context_history_reads_released_code_runs_across_inferences(monkeypatch):
    state = _state()
    handle, _access = _boundary(state, monkeypatch)
    result = await handle.history(limit=20)
    assert result["n"] == 4
    *ended, stopped = result["items"]
    assert ended == [
        {
            "code_run_id": f"run-{run}:step-{step}",
            "step": seq,
            "code": f"step_{step}()",
            "output": f"output {step}",
            "result": None,
            "error": None,
            "status": "succeeded",
        }
        for seq, (run, step) in enumerate(((0, 0), (0, 1), (1, 0)))
    ]
    assert (stopped["code_run_id"], stopped["status"]) == (
        "run-1:step-1",
        "interrupted",
    )


@pytest.mark.anyio
async def test_context_history_serves_what_a_released_code_run_returned(monkeypatch):
    state = _state()
    returned = state.archived_code_runs[1].model_copy(update={"value": "42"})
    state = state.model_copy(
        update={
            "archived_code_runs": (
                state.archived_code_runs[0],
                returned,
                *state.archived_code_runs[2:],
            )
        }
    )
    handle, _access = _boundary(state, monkeypatch)
    result = await handle.history()
    assert [item["result"] for item in result["items"]] == [None, "42", None, None]


@pytest.mark.anyio
async def test_context_history_bounds_the_number_of_code_runs(monkeypatch):
    handle, _access = _boundary(_state(), monkeypatch)
    result = await handle.history(limit=2)
    assert result["n"] == 2
    assert [item["step"] for item in result["items"]] == [2, 3]


@pytest.mark.anyio
async def test_context_history_reauthorizes_the_target_context(monkeypatch):
    handle, access = _boundary(_state(), monkeypatch)
    access.target.side_effect = ContextAccessDenied("Context is not authorized")
    with pytest.raises(ContextAccessDenied, match="not authorized"):
        await handle.history()
