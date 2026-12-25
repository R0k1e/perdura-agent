"""An Instance that holds Always allow entries and changes them as Settings does."""

from __future__ import annotations

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.settings import decide_always_allow_change
from perdura.kernel.instance.settings_models import (
    ChangeAlwaysAllow,
    InstanceSettingsState,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import CommandId, LogPosition, MessageId, OccurredAt

from helpers.instance_state import (
    build_empty_instance_settings,
    build_empty_instance_state,
)


class InstanceWithEntries:
    """Keeps the entries, and applies a Command identity once as a store does."""

    def __init__(self, *entries: AlwaysAllowEntry) -> None:
        self.entries = entries
        self._times = iter(range(1, 100))
        self._stored: set[CommandId] = set()

    @property
    def state(self) -> InstanceState:
        settings = build_empty_instance_settings().model_copy(
            update={"always_allow": self.entries}
        )
        return build_empty_instance_state().model_copy(update={"settings": settings})

    def command_time(self) -> OccurredAt:
        return OccurredAt(float(next(self._times)))

    async def submit_instance(self, command: Command) -> AppendReceipt:
        if command.command_id not in self._stored:
            self._stored.add(command.command_id)
            change = ChangeAlwaysAllow.model_validate(command.data)
            decided = decide_always_allow_change(
                change, InstanceSettingsState(always_allow=self.entries)
            )
            assert decided.patch.always_allow is not None
            self.entries = decided.patch.always_allow
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=(MessageId("changed"),),
        )


__all__ = ["InstanceWithEntries"]
