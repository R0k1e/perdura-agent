"""Each durable Context owner receives a distinct closed command registry."""

from pathlib import Path

import pytest
from helpers.context_definitions import fixture_delivery_policy, no_effective_skills
from helpers.context_execution import responsible_descriptor
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextNotFoundError
from perdura.infra.runtime.context_supervisor import (
    ContextActorArtifacts,
    ContextSupervisor,
)
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import LogAdvanceHub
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
    def __init__(self) -> None:
        self.registries: list[CommandDefinitionRegistry] = []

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
        self.registries.append(commands)
        return ContextActorArtifacts(
            commands=commands,
            guides=MessageGuideContributionRegistry(),
            message_definitions=effective,
            publication_loader=_Publications(),
            publication_installer=installer,
        )


def _intent(
    context_id: ContextId, *, parent_context_id: ContextId | None = None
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
        operation_id=OperationId(f"create-{context_id}"),
        title=str(context_id),
        instructions="Use this Context",
    )


@pytest.mark.anyio
async def test_each_context_owns_a_distinct_closed_registry(
    tmp_path: Path,
) -> None:
    first_id, second_id = ContextId("first"), ContextId("second")
    directory = admit_context_intent(
        ContextDirectory(), _intent(first_id), MessageId("p1")
    )
    artifacts = _Artifacts()
    supervisor = ContextSupervisor(
        diagnostics=BindableRuntimeDiagnosticSink(),
        instance_root=tmp_path,
        activity=LogAdvanceHub(location="Context artifact test activity"),
        directory=lambda: directory,
        artifacts=artifacts,
        clock=lambda: OccurredAt(1),
        mailbox_capacity=4,
        command_timeout_seconds=5,
        shutdown_timeout_seconds=5,
    )

    async with supervisor.running():
        first_entry = directory.entries[0]
        opened = await supervisor.ensure_context(first_entry)
        directory = acknowledge_context_ready(
            directory, first_id, first_entry.provisioning_message_id, opened
        )
        directory = admit_context_intent(
            directory,
            _intent(second_id, parent_context_id=first_id),
            MessageId("p2"),
        )
        second_entry = directory.entries[1]
        opened = await supervisor.ensure_context(second_entry)
        directory = acknowledge_context_ready(
            directory, second_id, second_entry.provisioning_message_id, opened
        )

        first = supervisor.artifacts_for(first_id).commands
        second = supervisor.artifacts_for(second_id).commands

        assert len(artifacts.registries) == 2
        assert first is not second
        assert first is artifacts.registries[0]
        assert second is artifacts.registries[1]
        assert first.is_closed
        assert second.is_closed


@pytest.mark.anyio
async def test_unknown_context_lookup_uses_the_context_not_found_domain(
    tmp_path: Path,
) -> None:
    directory = ContextDirectory()
    supervisor = ContextSupervisor(
        diagnostics=BindableRuntimeDiagnosticSink(),
        instance_root=tmp_path,
        activity=LogAdvanceHub(location="Context missing test activity"),
        directory=lambda: directory,
        artifacts=_Artifacts(),
        clock=lambda: OccurredAt(1),
        mailbox_capacity=4,
        command_timeout_seconds=5,
        shutdown_timeout_seconds=5,
    )

    async with supervisor.running():
        with pytest.raises(ContextNotFoundError) as raised:
            await supervisor.snapshot(ContextId("missing"))

    assert raised.value.context_id == "missing"
