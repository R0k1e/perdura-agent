"""A missing Context store does not prevent sibling communication setup."""

from functools import partial
from pathlib import Path

import pytest
from helpers.context_directory import acknowledge_context_ready, admit_context_intent
from helpers.context_execution import responsible_descriptor
from helpers.context_owner import bare_context_artifacts
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.communication.channel_rows import is_member
from perdura.kernel.communication.context_opening import parent_context_channel_id
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningIntent,
)
from perdura.primitive.identities import ContextId, MessageId, OccurredAt, OperationId


def _intent(
    context_id: ContextId,
    *,
    parent_context_id: ContextId | None = None,
) -> ContextProvisioningIntent:
    return ContextProvisioningIntent(
        initial_responsible=responsible_descriptor(context_id),
        initial_declarations=ContextDeclarations(),
        parent_endpoint=(
            None
            if parent_context_id is None
            else responsible_descriptor(parent_context_id)
        ),
        context_id=context_id,
        parent_context_id=parent_context_id,
        layer=AgentRole.PERSONAL if parent_context_id is None else AgentRole.WORKSPACE,
        operation_id=OperationId(f"provision-{context_id}"),
        title=str(context_id),
        instructions="Use this Context",
    )


@pytest.mark.anyio
async def test_missing_ready_child_store_does_not_block_sibling_parent_channel(
    tmp_path: Path,
) -> None:
    parent_id = ContextId("personal")
    directory = admit_context_intent(
        ContextDirectory(), _intent(parent_id), MessageId("parent-provisioned")
    )
    supervisor = ContextSupervisor(
        diagnostics=BindableRuntimeDiagnosticSink(),
        instance_root=tmp_path,
        activity=LogAdvanceHub(location="Context communication isolation"),
        directory=lambda: directory,
        artifacts=bare_context_artifacts(tmp_path),
        clock=lambda: OccurredAt(1),
        mailbox_capacity=4,
        command_timeout_seconds=5,
        shutdown_timeout_seconds=5,
    )

    async with supervisor.running():
        parent_entry = directory.entries[0]
        parent_opened = await supervisor.ensure_context(parent_entry)
        directory = acknowledge_context_ready(
            directory,
            parent_id,
            parent_entry.provisioning_message_id,
            parent_opened,
        )

        missing_id = ContextId("missing-store")
        directory = admit_context_intent(
            directory,
            _intent(missing_id, parent_context_id=parent_id),
            MessageId("missing-provisioned"),
        )
        healthy_id = ContextId("healthy")
        directory = admit_context_intent(
            directory,
            _intent(healthy_id, parent_context_id=parent_id),
            MessageId("healthy-provisioned"),
        )
        missing_entry = directory.entries[1]
        directory = acknowledge_context_ready(
            directory,
            missing_id,
            missing_entry.provisioning_message_id,
            MessageId("missing-opened"),
        )

        with pytest.raises(ContextRuntimeUnavailableError):
            await supervisor.now(missing_id)

        healthy_entry = directory.entries[2]
        opened = await supervisor.ensure_context(healthy_entry)
        directory = acknowledge_context_ready(
            directory,
            healthy_id,
            healthy_entry.provisioning_message_id,
            opened,
        )
        channel = parent_context_channel_id(healthy_id, parent_id)
        for member in (healthy_id, parent_id):
            assert await supervisor.read(
                healthy_id,
                partial(
                    is_member,
                    channel_id=channel,
                    endpoint_id=context_endpoint_id(member),
                ),
            )
