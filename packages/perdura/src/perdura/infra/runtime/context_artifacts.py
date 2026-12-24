"""Native Context composition through the existing definition and Resource mechanisms."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from anyio.to_thread import run_sync
from perdura.abi.plugin.file_shown import FILE_SHOWN
from perdura.infra.runtime.context_packages import require_context_packages
from perdura.infra.runtime.context_supervisor import ContextActorArtifacts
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
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.visibility_catalog import (
    install_context_message_visibility,
)
from perdura.kernel.delivery.definitions import DeliveryPolicyResolver
from perdura.kernel.execution.file_shown_messages import (
    FILE_SHOWN_VISIBILITY,
    file_shown_message_definition,
)
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.command import CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.resource.definitions import (
    ResourceCommandDependencies,
    resource_command_definitions,
)
from perdura.kernel.resource.models import ResourceScope
from perdura.primitive.identities import PluginName


def build_context_message_definitions() -> EffectiveMessageDefinitionRegistry:
    """Every Message a Context log holds; the core owns all of them."""

    registry = MessageDefinitionRegistry()
    for definition in (*context_message_definitions(), file_shown_message_definition()):
        registry.register(definition)
    install_context_message_visibility(registry=registry, additional_registrations=())
    registry.register_visibility(
        FILE_SHOWN, owner="core.file-shown", visibility=FILE_SHOWN_VISIBILITY
    )
    registry.close()
    return EffectiveMessageDefinitionRegistry(registry)


@dataclass(frozen=True)
class NativeContextArtifactsFactory:
    instance_state: Callable[[], InstanceRows]
    builtin_names: frozenset[PluginName]
    resource_dependencies: ResourceCommandDependencies
    execution_config: ExecutionConfig
    skill_is_effective: SkillAvailability
    delivery_policies: DeliveryPolicyResolver
    open_request: OpenRequestReader = no_open_request

    async def build(self) -> ContextActorArtifacts:
        return await run_sync(self._build)

    def _build(self) -> ContextActorArtifacts:
        messages = build_context_message_definitions()
        commands = CommandDefinitionRegistry()
        for definition in (
            *context_command_definitions(
                self.execution_config,
                message_definitions=messages,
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
            message_definitions=messages,
            require_packages=self._require_packages,
        )

    def _require_packages(self, state: ContextState) -> None:
        require_context_packages(
            state, self.instance_state().plugins, builtin_names=self.builtin_names
        )
