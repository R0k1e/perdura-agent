"""An Instance that holds Always allow entries and changes them as Settings does."""

from __future__ import annotations

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import CommandId, LogPosition, MessageId, OccurredAt

from helpers.instance_rows import instance_rows, run_command, with_views


class InstanceWithEntries:
    """Keeps the entries, and applies a Command identity once as a store does."""

    def __init__(self, *entries: AlwaysAllowEntry) -> None:
        self.state: InstanceRows = instance_rows()
        self.entries = entries
        self._times = iter(range(1, 100))
        self._stored: set[CommandId] = set()

    @property
    def entries(self) -> tuple[AlwaysAllowEntry, ...]:
        return self.state.settings.always_allow

    @entries.setter
    def entries(self, entries: tuple[AlwaysAllowEntry, ...]) -> None:
        self.state = with_views(
            self.state,
            settings=self.state.settings.model_copy(update={"always_allow": entries}),
        )

    def command_time(self) -> OccurredAt:
        return OccurredAt(float(next(self._times)))

    async def submit_instance(self, command: Command) -> AppendReceipt:
        if command.command_id not in self._stored:
            self._stored.add(command.command_id)
            self.state, _ = run_command(self.state, command.data)
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=(MessageId("changed"),),
        )


__all__ = ["InstanceWithEntries"]
