"""Only the Agent that opened a workspace reads what that workspace delivered."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.long_context_history import long_context
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextFetchRequest,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_agent_deliveries import ContextAgentDeliveries
from perdura.app.context_execution_port import (
    ContextExecutionAccess,
)
from perdura.primitive.identities import ContextId, OperationId, RunId


def _deliveries(parent: ContextId | None):
    state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    state = state.model_copy(
        update={"record": state.record.model_copy(update={"parent_context_id": parent})}
    )
    access = MagicMock(spec=ContextExecutionAccess)
    for name in (
        "validate_call",
        "validate_preparation",
        "target",
        "preparation_target",
    ):
        setattr(access, name, AsyncMock(return_value=state))
    deliveries = ContextAgentDeliveries(
        access=access,
        coordinator=ContextAdmissionCoordinator(),
        resources=MagicMock(),
    )
    return state, deliveries


def _caller(context_id: str) -> ContextCaller:
    return ContextCaller(
        context_id=ContextId(context_id),
        run_id=RunId("run"),
        operation_id=OperationId("operation"),
    )


@pytest.mark.anyio
@pytest.mark.parametrize("parent", [None, ContextId("somebody-else")])
async def test_a_caller_that_did_not_open_the_workspace_reads_nothing(
    parent: ContextId | None,
) -> None:
    state, deliveries = _deliveries(parent)
    caller = _caller("sibling")
    request = ContextFetchRequest(
        context_id=state.record.context_id, delivery="result:another-context"
    )
    with pytest.raises(ContextAccessDenied):
        await deliveries.deliveries(
            caller, context_id=state.record.context_id, arguments={}
        )
    for preparation in (True, False):
        with pytest.raises(ContextAccessDenied):
            await deliveries.file(caller, request, preparation=preparation)


@pytest.mark.anyio
async def test_the_opening_parent_finds_no_delivery_that_was_never_made() -> None:
    parent = ContextId("parent")
    state, deliveries = _deliveries(parent)
    request = ContextFetchRequest(
        context_id=state.record.context_id, delivery="result:missing"
    )
    listed = await deliveries.deliveries(
        _caller("parent"), context_id=state.record.context_id, arguments={}
    )
    assert listed == {"items": []}
    with pytest.raises(LookupError):
        await deliveries.file(_caller("parent"), request, preparation=True)
