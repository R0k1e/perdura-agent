"""A missing Context store does not prevent sibling communication setup."""

from pathlib import Path

import pytest
from helpers.context_definitions import fixture_delivery_policy, no_effective_skills
from helpers.context_execution import responsible_descriptor
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.runtime.context_supervisor import (
    ContextActorArtifacts,
    ContextSupervisor,
)
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.communication.context_opening import parent_context_channel_id
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.definitions import (
    context_command_definitions,
    context_message_definitions,
)
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningIntent,
    acknowledge_context_ready,
    admit_context_intent,
)
from perdura.kernel.messaging.command import CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_publication import (
    CurrentMessageDefinitionArtifacts,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.primitive.identities import ContextId, MessageId, OccurredAt, OperationId


class _Publications:
    async def load(self, message, state):
        raise ValueError("The fixture admits no package publications")

    async def load_current(self, state):
        return CurrentMessageDefinitionArtifacts(definitions=(), presentations=())


class _Artifacts:
    async def build(self) -> ContextActorArtifacts:
        messages = MessageDefinitionRegistry()
        for definition in context_message_definitions():
            messages.register(definition)
        messages.close()
        effective, installer = compose_effective_message_definition_registry(messages)
        commands = CommandDefinitionRegistry()
        for definition in context_command_definitions(
            StepExecutionConfig(runtime_operation_timeout_seconds=5),
            message_definitions=effective,
            skill_is_effective=no_effective_skills,
            delivery_policies=fixture_delivery_policy,
        ):
            commands.register(definition)
        commands.close()
        return ContextActorArtifacts(
            commands=commands,
            guides=MessageGuideContributionRegistry(),
            message_definitions=effective,
            publication_loader=_Publications(),
            publication_installer=installer,
        )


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
        artifacts=_Artifacts(),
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
            await supervisor.snapshot(missing_id)

        healthy_entry = directory.entries[2]
        opened = await supervisor.ensure_context(healthy_entry)
        directory = acknowledge_context_ready(
            directory,
            healthy_id,
            healthy_entry.provisioning_message_id,
            opened,
        )
        state = await supervisor.snapshot(healthy_id)

    channel = parent_context_channel_id(healthy_id, parent_id)
    assert state.communication.is_member(channel, context_endpoint_id(healthy_id))
    assert state.communication.is_member(channel, context_endpoint_id(parent_id))
