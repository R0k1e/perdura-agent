"""Contexts that keep in memory the notices a source sends them, and read them back."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import partial

import anyio
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.gateway import GatewayProfile
from perdura.app.source_supervision import SupervisedSource
from perdura.kernel.context.events.source_failure import (
    RecordSourceFailure,
    SourceHandling,
    SourceIdentity,
    SourceKind,
    decide_record_source_failure,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import MessageLogPage, PositionedMessage
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    OccurredAt,
    SchemaVersion,
)

from helpers.actor_deadline import actor_test_deadline


@dataclass
class NotedContexts:
    """What each Context was told, in the order it was told."""

    routed: tuple[ContextId, ...] = ()
    commands: list[tuple[ContextId, Command]] = field(default_factory=list)
    # Contexts that can neither be read nor told now.
    unreadable: set[ContextId] = field(default_factory=set)
    changed: anyio.Event = field(default_factory=anyio.Event)
    _messages: dict[ContextId, list[PositionedMessage]] = field(default_factory=dict)

    def source(self, profile: GatewayProfile) -> SupervisedSource:
        async def routed() -> tuple[ContextId, ...]:
            return self.routed

        return SupervisedSource(
            self,
            SourceIdentity(
                kind=SourceKind.IM,
                platform=profile.platform,
                name=profile.connection_name,
            ),
            routed=routed,
            possible=partial(tuple, self.routed),
        )

    @property
    def facts(self) -> list[tuple[ContextId, RecordSourceFailure]]:
        return [
            (context_id, RecordSourceFailure.model_validate(command.data))
            for context_id, command in self.commands
        ]

    def heard(self, context_id: ContextId) -> list[SourceHandling]:
        return [fact.handling for told, fact in self.facts if told == context_id]

    def handlings(self) -> list[SourceHandling]:
        return [fact.handling for _context, fact in self.facts]

    async def until(self, count: int) -> None:
        while len(self.commands) < count:
            await self.changed.wait()

    def command_time(self) -> OccurredAt:
        return OccurredAt(1.0)

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> None:
        del deadline
        self._require_readable(context_id)
        if any(command.command_id == told.command_id for _, told in self.commands):
            return
        self.commands.append((context_id, command))
        log = self._messages.setdefault(context_id, [])
        log.extend(
            (LogPosition(len(log) + 1), SchemaVersion(1), message)
            for message in decide_record_source_failure(
                RecordSourceFailure.model_validate(command.data)
            )
        )
        self.changed.set()
        self.changed = anyio.Event()

    async def read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage:
        self._require_readable(context_id)
        return tuple(
            entry
            for entry in self._messages.get(context_id, ())
            if entry[0] > after and entry[2].meta.name == name
        )[:limit]

    def _require_readable(self, context_id: ContextId) -> None:
        if context_id in self.unreadable:
            raise OSError("the Context cannot be read")


__all__ = ["NotedContexts"]
