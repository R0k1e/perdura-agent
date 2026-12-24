"""The status one Workspace's directory row shows, read from its state."""

import pytest
from helpers.context_execution import bind_responsible
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.code_run_state import CodeRunClaim, CodeRunId
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.context_state_elements import (
    StateReading,
    WorkspaceStatus,
    workspace_directory_entries,
    workspace_reading,
)
from perdura.primitive.identities import ContextId, MessageId

_WORKSPACE = ContextId("a_research0000")


def _state(*, paused: bool = False, running: bool = False) -> ContextState:
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=_WORKSPACE,
                parent_context_id=ContextId("a_personal0000"),
                layer=AgentRole.WORKSPACE,
                title="Research",
                instructions="Read the sources\nand report.",
                responsible_endpoint_id=None,
                paused=paused,
                declarations=ContextDeclarations(
                    settings=ExecutionSettings(user_timezone="UTC")
                ),
            )
        )
    )
    if not running:
        return state
    claim = CodeRunClaim(
        code_run_id=CodeRunId("r_reading00000"),
        context_id=_WORKSPACE,
        claim_id=MessageId("m_claim0000000"),
    )
    return state.model_copy(
        update={"code_runs": state.code_runs.model_copy(update={"running": (claim,)})}
    )


@pytest.mark.parametrize(
    ("state", "status"),
    [
        (_state(), WorkspaceStatus.IDLE),
        (_state(running=True), WorkspaceStatus.RUNNING_CODE),
        (_state(paused=True, running=True), WorkspaceStatus.PAUSED),
    ],
)
def test_the_row_names_the_workspace_and_its_status(
    state: ContextState, status: WorkspaceStatus
) -> None:
    reading = workspace_reading(state)
    assert reading.status is status
    (row,) = workspace_directory_entries(StateReading(state, workspaces=(reading,)))
    assert row.text == (
        f'{_WORKSPACE}  "Research"  {status.value}  "Read the sources and report."'
    )


__all__: list[str] = []
