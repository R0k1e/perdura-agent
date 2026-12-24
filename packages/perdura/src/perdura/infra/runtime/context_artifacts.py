"""Native Context composition through the existing definition and Resource mechanisms."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from anyio.to_thread import run_sync
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_transform import MessagePresentationRegistration
from perdura.infra.plugin.message_definition_package import (
    BuiltinPluginPackageIdentity,
    PinnedPluginMessageDefinitionPublicationLoader,
    PluginMessageDeclarationReader,
    ScopedPluginPackageReader,
)
from perdura.infra.runtime.context_supervisor import ContextActorArtifacts
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.definitions import (
    context_command_definitions,
    context_message_definitions,
)
from perdura.kernel.context.interrupted_request import (
    OpenRequestReader,
    no_open_request,
)
from perdura.kernel.context.skill.commands import SkillAvailability
from perdura.kernel.context.visibility_catalog import (
    install_context_message_visibility,
)
from perdura.kernel.delivery.definitions import DeliveryPolicyResolver
from perdura.kernel.messaging.command import CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    CommittedMessageDefinitionInstaller,
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_publication import (
    StartupMessageDefinitionLoader,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.resource.definitions import (
    ResourceCommandDependencies,
    resource_command_definitions,
)
from perdura.kernel.resource.models import ResourceScope


@dataclass(frozen=True)
class ContextMessageArtifacts:
    message_definitions: EffectiveMessageDefinitionRegistry
    publication_loader: StartupMessageDefinitionLoader
    publication_installer: CommittedMessageDefinitionInstaller


def build_context_message_artifacts(
    *,
    instance_state: Callable[[], InstanceState],
    instance_package_reader: ScopedPluginPackageReader,
    message_declarations: PluginMessageDeclarationReader,
    builtin_package_identities: frozenset[BuiltinPluginPackageIdentity],
    builtin_definitions: tuple[MessageDefinition, ...],
    builtin_presentations: tuple[MessagePresentationRegistration, ...],
) -> ContextMessageArtifacts:
    registry = MessageDefinitionRegistry()
    for definition in (*context_message_definitions(), *builtin_definitions):
        if definition.scope is not MessageScope.CONTEXT:
            raise ValueError(
                "Context bootstrap definitions require native Context scope"
            )
        registry.register(definition)
    install_context_message_visibility(
        registry=registry,
        additional_registrations=builtin_presentations,
    )
    registry.close()
    definitions, installer = compose_effective_message_definition_registry(registry)
    publications = PinnedPluginMessageDefinitionPublicationLoader(
        instance_package_reader,
        builtin_package_identities,
        instance_catalog=instance_state,
        declarations=message_declarations,
    )
    return ContextMessageArtifacts(definitions, publications, installer)


@dataclass(frozen=True)
class NativeContextArtifactsFactory:
    instance_state: Callable[[], InstanceState]
    instance_package_reader: ScopedPluginPackageReader
    message_declarations: PluginMessageDeclarationReader
    builtin_package_identities: frozenset[BuiltinPluginPackageIdentity]
    builtin_definitions: tuple[MessageDefinition, ...]
    builtin_presentations: tuple[MessagePresentationRegistration, ...]
    resource_dependencies: ResourceCommandDependencies
    execution_config: ExecutionConfig
    skill_is_effective: SkillAvailability
    delivery_policies: DeliveryPolicyResolver
    open_request: OpenRequestReader = no_open_request

    async def build(self) -> ContextActorArtifacts:
        return await run_sync(self._build)

    def _build(self) -> ContextActorArtifacts:
        messages = build_context_message_artifacts(
            instance_state=self.instance_state,
            instance_package_reader=self.instance_package_reader,
            message_declarations=self.message_declarations,
            builtin_package_identities=self.builtin_package_identities,
            builtin_definitions=self.builtin_definitions,
            builtin_presentations=self.builtin_presentations,
        )
        commands = CommandDefinitionRegistry()
        for definition in (
            *context_command_definitions(
                self.execution_config,
                message_definitions=messages.message_definitions,
                skill_is_effective=self.skill_is_effective,
                delivery_policies=self.delivery_policies,
                open_request=self.open_request,
            ),
            *resource_command_definitions(
                ResourceScope.CONTEXT, self.resource_dependencies
            ),
        ):
            commands.register(definition)
        commands.close()
        return ContextActorArtifacts(
            commands=commands,
            message_definitions=messages.message_definitions,
            publication_loader=messages.publication_loader,
            publication_installer=messages.publication_installer,
        )
