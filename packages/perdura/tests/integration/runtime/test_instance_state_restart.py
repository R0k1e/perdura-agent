from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.instance_actor import running_instance
from helpers.instance_rows import views
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.instance.context_provisioning_commands import (
    PROVISION_CONTEXT,
    ProvisionContext,
)
from perdura.kernel.instance.setup import CHANGE_SETUP_PHASE_NAME, ChangeSetupPhase
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)
from perdura.primitive.setup_phase import SetupPhase

from packages.perdura.tests.helpers.actor_deadline import actor_test_deadline


def _setup_command() -> Command:
    return Command(
        command_id=CommandId("setup-incomplete"),
        name=CHANGE_SETUP_PHASE_NAME,
        data=ChangeSetupPhase(
            phase=SetupPhase.INCOMPLETE,
            message_id=MessageId("setup-incomplete-message"),
            occurred_at=OccurredAt(10.0),
            caused_by=None,
        ),
    )


def _provision_context_command() -> Command:
    context_id = ContextId("context-1")
    return Command(
        command_id=CommandId("provision-context-1"),
        name=PROVISION_CONTEXT,
        data=ProvisionContext(
            intent=ContextProvisioningIntent(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                operation_id=OperationId("create-context-1"),
                title="First Context",
                instructions="Prove deterministic restart",
                initial_responsible=responsible_descriptor(context_id),
                initial_declarations=ContextDeclarations(),
                parent_endpoint=None,
            ),
            message_id=MessageId("provision-context-1-message"),
            occurred_at=OccurredAt(20.0),
        ),
    )


@pytest.mark.anyio
async def test_instance_state_restart_rebuilds_setup_and_context_directory(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    async with running_instance(path) as actor:
        await actor.ref.ask(_setup_command(), deadline=actor_test_deadline())
        await actor.ref.ask(
            _provision_context_command(), deadline=actor_test_deadline()
        )
        live_state = actor.state

    async with running_instance(path) as actor:
        recovered_state = actor.state

    assert live_state.log_position == LogPosition(2)
    assert views(recovered_state) == views(live_state)
    assert recovered_state.setup.phase is SetupPhase.INCOMPLETE
    assert tuple(
        entry.intent.context_id for entry in recovered_state.contexts.entries
    ) == (ContextId("context-1"),)


pytestmark = pytest.mark.contract_family("runtime.context")
