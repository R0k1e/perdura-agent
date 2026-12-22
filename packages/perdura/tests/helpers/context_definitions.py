"""Compose the real Context registries for isolated command boundary tests."""

from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.definitions import (
    context_command_definitions,
    context_message_definitions,
)
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.messaging.command import CommandDefinition
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.primitive.identities import PluginName
from pydantic import BaseModel

from helpers.historical_step_commands import historical_context_command_definitions


def context_message_registry() -> EffectiveMessageDefinitionRegistry:
    """The native core definitions and presentations used by Context commands."""
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    install_context_message_presentations(
        registry=registry,
        guide_registry=MessageGuideContributionRegistry(),
        additional_presentations=(),
    )
    registry.close()
    definitions, _installer = compose_effective_message_definition_registry(registry)
    return definitions


def context_commands(
    execution_config: ExecutionConfig,
) -> tuple[CommandDefinition, ...]:
    return context_command_definitions(
        execution_config,
        message_definitions=context_message_registry(),
        skill_is_effective=no_effective_skills,
        delivery_policies=fixture_delivery_policy,
    )


def historical_context_commands(
    execution_config: ExecutionConfig,
) -> tuple[CommandDefinition, ...]:
    return historical_context_command_definitions(
        execution_config,
        message_definitions=context_message_registry(),
        skill_is_effective=no_effective_skills,
        delivery_policies=fixture_delivery_policy,
    )


def no_effective_skills(
    configuration: ResolvedContext, plugin_name: PluginName, name: str
) -> bool:
    """This isolated composition has no installed package Skills."""
    del configuration, plugin_name, name
    return False


def fixture_delivery_policy(provider: str, *, state: BaseModel, target):
    """Explicit provider policy for isolated native Actor compositions."""

    if provider != "dashboard":
        raise ValueError(f"No fixture provider is installed: {provider}")
    # product-budget: the delivery policy the fixture provider declares to the product
    return DeliveryPolicy(timeout_seconds=5, max_attempts=1, backoff_seconds=())
