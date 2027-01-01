"""Native Context composition through the existing definition and Resource mechanisms."""

from __future__ import annotations

from collections.abc import Callable

from perdura.infra.runtime.context_packages import require_context_packages
from perdura.infra.runtime.context_supervisor import ContextActorArtifacts
from perdura.kernel.context.command_table import context_commands
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.interrupted_request import (
    OpenRequestReader,
    no_open_request,
)
from perdura.kernel.context.skill.commands import SkillAvailability
from perdura.kernel.execution.file_shown_messages import file_shown_message_definition
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import ContextId, PluginName


def build_context_message_definitions() -> EffectiveMessageDefinitionRegistry:
    """Every Message a Context log holds; the core owns all of them."""

    registry = MessageDefinitionRegistry()
    for definition in (*context_message_definitions(), file_shown_message_definition()):
        registry.register(definition)
    registry.close()
    return EffectiveMessageDefinitionRegistry(registry)


def context_actor_artifacts(
    *,
    instance_state: Callable[[], InstanceRows],
    builtin_names: frozenset[PluginName],
    skill_is_effective: SkillAvailability,
    bytes_match: Callable[[ContextId, ResourceRecord], bool],
    open_request: OpenRequestReader = no_open_request,
) -> ContextActorArtifacts:
    """What every Context owner of one Host works with."""

    return ContextActorArtifacts(
        commands=context_commands(
            skill_is_effective=skill_is_effective,
            bytes_match=bytes_match,
        ),
        message_definitions=build_context_message_definitions(),
        require_packages=lambda rows: require_context_packages(
            rows, instance_state().plugins, builtin_names=builtin_names
        ),
        open_request=open_request,
    )
