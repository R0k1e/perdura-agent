"""Native Context composition through the existing definition and Resource mechanisms."""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.plugin.file_shown import FILE_SHOWN
from perdura.infra.runtime.context_packages import require_context_packages
from perdura.infra.runtime.context_supervisor import ContextActorArtifacts
from perdura.kernel.context.command_table import context_commands
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.interrupted_request import (
    OpenRequestReader,
    no_open_request,
)
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.context.skill.commands import SkillAvailability
from perdura.kernel.context.visibility_catalog import (
    install_context_message_visibility,
)
from perdura.kernel.execution.file_shown_messages import (
    FILE_SHOWN_VISIBILITY,
    file_shown_message_definition,
)
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.resource.models import ResourceRecord
from perdura.kernel.syscall.commands import RecordSyscallSuccess
from perdura.primitive.identities import ContextId, PluginName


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


def context_actor_artifacts(
    *,
    instance_state: Callable[[], InstanceRows],
    builtin_names: frozenset[PluginName],
    skill_is_effective: SkillAvailability,
    bytes_match: Callable[[ContextId, ResourceRecord], bool],
    record_success: Callable[[ContextTransaction, RecordSyscallSuccess], None],
    open_request: OpenRequestReader = no_open_request,
) -> ContextActorArtifacts:
    """What every Context owner of one Host works with."""

    return ContextActorArtifacts(
        commands=context_commands(
            skill_is_effective=skill_is_effective,
            bytes_match=bytes_match,
            record_success=record_success,
        ),
        message_definitions=build_context_message_definitions(),
        require_packages=lambda rows: require_context_packages(
            rows, instance_state().plugins, builtin_names=builtin_names
        ),
        open_request=open_request,
    )
