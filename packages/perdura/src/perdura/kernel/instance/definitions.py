"""Sole composition authority for instance Command and Message registries."""

from __future__ import annotations

from perdura.abi.notice.message_definition import MessageDefinition
from perdura.kernel.instance.definition_core import (
    core_command_definitions,
    core_message_definitions,
)
from perdura.kernel.instance.definition_dashboard_seen import (
    dashboard_seen_command_definitions,
    dashboard_seen_message_definitions,
)
from perdura.kernel.instance.definition_delivery import (
    delivery_command_definitions,
    delivery_message_definitions,
)
from perdura.kernel.instance.definition_state import (
    refuse_instance_object_fact_reducer,
    select_plugins,
    select_resources,
)
from perdura.kernel.instance.plugin_definitions import (
    InstancePluginCommandDependencies,
    instance_plugin_command_definitions,
    instance_plugin_message_definitions,
)
from perdura.kernel.messaging.command import CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.resource.definitions import (
    ResourceCommandDependencies,
    ResourceIntegrityValidator,
    resource_command_definitions,
    resource_message_definitions,
)
from perdura.kernel.resource.models import ResourceScope


def build_instance_command_definitions(
    *,
    message_definitions: EffectiveMessageDefinitionRegistry,
    resource_integrity_validator: ResourceIntegrityValidator,
) -> CommandDefinitionRegistry:
    """Build and close the exact instance Command registry."""

    registry = CommandDefinitionRegistry()
    for definition in core_command_definitions():
        registry.register(definition)
    for definition in instance_plugin_command_definitions(
        InstancePluginCommandDependencies(
            state_selector=select_plugins,
            package_validator=resource_integrity_validator,
            message_definitions=message_definitions,
        )
    ):
        registry.register(definition)
    for definition in resource_command_definitions(
        ResourceScope.INSTANCE,
        ResourceCommandDependencies(
            state_selector=select_resources,
            integrity_validator=resource_integrity_validator,
        ),
    ):
        registry.register(definition)
    for definition in delivery_command_definitions():
        registry.register(definition)
    for definition in dashboard_seen_command_definitions():
        registry.register(definition)
    registry.close()
    return registry


def instance_message_definitions() -> tuple[MessageDefinition, ...]:
    """Every core instance-scope Message definition, with no registry side effect.

    The sole enumeration of the core instance Message catalog: both
    `build_instance_message_definitions` and the persisted-structure audit
    (`perdura.infra.persistence.contract_catalog.validate_persisted_structures`)
    call this instead of hand-maintaining a second list.
    """

    return (
        *core_message_definitions(),
        *delivery_message_definitions(),
        *dashboard_seen_message_definitions(),
        *instance_plugin_message_definitions(refuse_instance_object_fact_reducer),
        *resource_message_definitions(
            ResourceScope.INSTANCE,
            refuse_instance_object_fact_reducer,
        ),
    )


def build_instance_message_definitions() -> MessageDefinitionRegistry:
    """Build and close the exact instance Message registry."""

    registry = MessageDefinitionRegistry()
    for definition in instance_message_definitions():
        registry.register(definition)
    registry.close()
    return registry


__all__ = [
    "build_instance_command_definitions",
    "build_instance_message_definitions",
    "instance_message_definitions",
]
