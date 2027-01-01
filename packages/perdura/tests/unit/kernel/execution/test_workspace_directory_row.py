"""The status one Workspace's directory row shows, read from its rows."""

import pytest
from helpers.held_contexts import HeldContext
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.code_run_state import CodeRunClaim, CodeRunId
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.execution.current_state_rows import (
    StateReading,
    WorkspaceStatus,
    workspace_directory_entries,
    workspace_reading,
)
from perdura.primitive.identities import ContextId, MessageId

_WORKSPACE = ContextId("a_research0000")


def _context(*, paused: bool = False, running: bool = False) -> HeldContext:
    context = HeldContext(
        ContextRecord(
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
    if running:
        claim = CodeRunClaim(
            code_run_id=CodeRunId("r_reading00000"),
            context_id=_WORKSPACE,
            claim_id=MessageId("m_claim0000000"),
        )
        context.write(lambda tx: tx.put(claim))
    return context


@pytest.mark.parametrize(
    ("running", "paused", "status"),
    [
        (False, False, WorkspaceStatus.IDLE),
        (True, False, WorkspaceStatus.RUNNING_CODE),
        (True, True, WorkspaceStatus.PAUSED),
    ],
)
def test_the_row_names_the_workspace_and_its_status(
    running: bool, paused: bool, status: WorkspaceStatus
) -> None:
    context = _context(paused=paused, running=running)
    reading = context.ask(workspace_reading)
    assert reading.status is status

    (row,) = context.ask(
        lambda rows: workspace_directory_entries(
            StateReading(rows, workspaces=(reading,))
        )
    )

    assert row.text == (
        f'{_WORKSPACE}  "Research"  {status.value}  "Read the sources and report."'
    )


__all__: list[str] = []
