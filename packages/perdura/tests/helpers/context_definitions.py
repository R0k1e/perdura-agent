"""Compose the real Context registries for isolated command boundary tests."""

from perdura.kernel.context.definitions import (
    context_command_definitions,
    context_message_definitions,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.visibility_catalog import (
    install_context_message_visibility,
)
from perdura.kernel.execution.file_shown_messages import file_shown_message_definition
from perdura.kernel.messaging.command import CommandDefinition
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.primitive.identities import PluginName


def context_message_registry() -> EffectiveMessageDefinitionRegistry:
    """The native core definitions and presentations used by Context commands."""
    registry = MessageDefinitionRegistry()
    for definition in (*context_message_definitions(), file_shown_message_definition()):
        registry.register(definition)
    install_context_message_visibility(
        registry=registry,
        additional_registrations=(),
    )
    registry.close()
    definitions = EffectiveMessageDefinitionRegistry(registry)
    return definitions


def context_commands() -> tuple[CommandDefinition, ...]:
    return context_command_definitions(
        message_definitions=context_message_registry(),
        skill_is_effective=no_effective_skills,
    )


def no_effective_skills(
    configuration: ResolvedContext, plugin_name: PluginName, name: str
) -> bool:
    """This isolated composition has no installed package Skills."""
    del configuration, plugin_name, name
    return False
