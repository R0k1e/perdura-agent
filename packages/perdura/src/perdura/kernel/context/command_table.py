"""Every Command a Context runs, in one table."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from perdura.kernel.communication.channel_rows import CHANNEL_COMMANDS
from perdura.kernel.communication.interaction_rows import INTERACTION_COMMANDS
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.context.admission_commands import admission_commands
from perdura.kernel.context.code_run_commands import CODE_RUN_COMMANDS
from perdura.kernel.context.control_commands import CONTROL_COMMANDS
from perdura.kernel.context.creation_rows import CREATION_COMMANDS
from perdura.kernel.context.declaration_commands import DECLARATION_COMMANDS
from perdura.kernel.context.events.firing_rows import FIRING_COMMANDS
from perdura.kernel.context.events.subscription_rows import SUBSCRIPTION_COMMANDS
from perdura.kernel.context.inference_commands import INFERENCE_COMMANDS
from perdura.kernel.context.lifecycle_rows import LIFECYCLE_COMMANDS
from perdura.kernel.context.plugin_rows import PLUGIN_COMMANDS
from perdura.kernel.context.received_rows import RECEIVED_COMMANDS
from perdura.kernel.context.result_delivered_rows import RESULT_DELIVERED_COMMANDS
from perdura.kernel.context.routing_rows import ROUTING_COMMANDS
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.context.shown_rows import SHOWN_COMMANDS
from perdura.kernel.context.skill.commands import SkillAvailability
from perdura.kernel.context.skill_rows import skill_commands
from perdura.kernel.context.value_rows import VALUE_COMMANDS
from perdura.kernel.context.work.delegation_rows import DELEGATION_COMMANDS
from perdura.kernel.context.work.item_rows import WORK_COMMANDS
from perdura.kernel.inbox.lost_input_notice import LOST_INPUT_COMMANDS
from perdura.kernel.messaging.row_commands import RowCommand
from perdura.kernel.resource.context_rows import context_resource_commands
from perdura.kernel.resource.models import ResourceRecord
from perdura.kernel.syscall.operation_rows import OPERATION_COMMANDS
from perdura.primitive.identities import CommandName, ContextId

type ContextCommands = Mapping[CommandName, RowCommand[ContextTransaction]]


def context_commands(
    *,
    skill_is_effective: SkillAvailability,
    bytes_match: Callable[[ContextId, ResourceRecord], bool],
) -> ContextCommands:
    """The one table, given what a Command must ask the Host."""

    table: dict[CommandName, RowCommand[ContextTransaction]] = {}
    for group in (
        CREATION_COMMANDS,
        LIFECYCLE_COMMANDS,
        ROUTING_COMMANDS,
        RESULT_DELIVERED_COMMANDS,
        DECLARATION_COMMANDS,
        PLUGIN_COMMANDS,
        CONTROL_COMMANDS,
        CHANNEL_COMMANDS,
        MESSAGE_COMMANDS,
        INTERACTION_COMMANDS,
        RECEIVED_COMMANDS,
        SUBSCRIPTION_COMMANDS,
        FIRING_COMMANDS,
        admission_commands(skill_is_effective),
        skill_commands(skill_is_effective),
        INFERENCE_COMMANDS,
        CODE_RUN_COMMANDS,
        SHOWN_COMMANDS,
        WORK_COMMANDS,
        DELEGATION_COMMANDS,
        LOST_INPUT_COMMANDS,
        VALUE_COMMANDS,
        OPERATION_COMMANDS,
        context_resource_commands(bytes_match),
    ):
        if repeated := table.keys() & group.keys():
            raise ValueError(f"Two Commands share a name: {sorted(repeated)}")
        table.update(group)
    return table


__all__ = ["ContextCommands", "context_commands"]
