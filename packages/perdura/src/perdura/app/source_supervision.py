"""The one supervision contract every event source and inbound channel follows.

A source failure is handled exactly one of three ways:

1. One item deterministically refused (an attachment over the ingress limit,
   a file the provider will not serve, an item naming no content): the item is
   skipped, the source's cursor advances past it, and the Context it was for
   receives `event.source_item_refused`.
2. A transient failure (network, rate limit): the same work is retried with
   `SOURCE_RETRY_BACKOFF`; nothing reaches the Agent.
3. The source unavailable as a whole (a watch quota spent, a consumer dead, a
   restore that failed): the source is retried in the background with
   `SOURCE_RETRY_BACKOFF` until it starts. Once it has been away for a minute,
   the Contexts subscribed to it receive `event.source_unavailable`, and
   `event.source_restored` when it starts (`perdura.app.source_retries`). A
   shorter outage reaches no Agent.

This module holds the one submission of a source fact, and the one reading of
what a Context was told: its notices are Messages of its own log, so a Host that
starts again knows whom to tell of the end. The backoff every
source waits by is `perdura.primitive.backoff.SOURCE_RETRY_BACKOFF`. Each source decides which handling a failure is,
because only it knows what its errors mean.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.email import EmailConnection
from perdura.abi.plugin.provider_stream_liveness import provider_stop_marked
from perdura.kernel.context.events.source_failure import (
    EVENT_SOURCE_RESTORED,
    EVENT_SOURCE_UNAVAILABLE,
    MAX_SOURCE_ITEM_CHARS,
    RECORD_SOURCE_FAILURE,
    RecordSourceFailure,
    SourceHandling,
    SourceIdentity,
    SourceKind,
    SourceRestored,
    SourceUnavailable,
    bounded_source_text,
    derive_source_failure_command_id,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import (
    MessageLogDecodeFailed,
    MessageLogPage,
    PositionedMessage,
)
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
)

_NOTICE_PAGE = 256


class SourceFailureRuntime(Protocol):
    def command_time(self) -> OccurredAt: ...

    def new_deadline(self) -> LocalDeadline: ...

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> object: ...


class SourceNoticeRuntime(SourceFailureRuntime, Protocol):
    """Writes the notices of a source to a Context, and reads what it was told."""

    async def read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage: ...


async def _notices(
    runtime: SourceNoticeRuntime,
    context_id: ContextId,
    name: MessageName,
    after: LogPosition,
) -> AsyncIterator[PositionedMessage]:
    """The notices of one name that can be read; a damaged one hides no other."""

    limit = _NOTICE_PAGE
    while True:
        try:
            page = await runtime.read_by_name(
                context_id, name, after=after, limit=limit
            )
        except MessageLogDecodeFailed as damaged:
            # A page fails as a whole: go up to the damaged row one by one.
            if limit == 1:
                after, limit = damaged.position, _NOTICE_PAGE
            else:
                limit = 1
            continue
        if not page:
            return
        for notice in page:
            yield notice
        after, _, _ = page[-1]


async def _outage_told(
    runtime: SourceNoticeRuntime, context_id: ContextId, source: SourceIdentity
) -> MessageId | None:
    """The notice by which a Context still believes this source to be away."""

    told: MessageId | None = None
    told_at = LogPosition(0)
    async for position, _, message in _notices(
        runtime, context_id, EVENT_SOURCE_UNAVAILABLE, told_at
    ):
        fact = message.data
        if isinstance(fact, SourceUnavailable) and fact.source == source:
            told, told_at = message.meta.id, position
    if told is not None:
        async for _, _, message in _notices(
            runtime, context_id, EVENT_SOURCE_RESTORED, told_at
        ):
            fact = message.data
            if isinstance(fact, SourceRestored) and fact.source == source:
                return None
    return told


async def tell_unavailable(
    runtime: SourceNoticeRuntime,
    context_id: ContextId,
    source: SourceIdentity,
    *,
    reason: str,
) -> None:
    """Tell a Context of an outage, unless it knows the source to be away.

    What a stopping Host loses is no outage: the next one tells what stays away.
    """

    told = await _outage_told(runtime, context_id, source)
    if told is None and not provider_stop_marked():
        await state_source_failure(
            runtime,
            context_id=context_id,
            source=source,
            handling=SourceHandling.UNAVAILABLE,
            occurrence=uuid4().hex,
            reason=reason,
        )


@dataclass(frozen=True)
class SupervisedSource:
    """One source, and the Contexts that hear when it goes away and comes back."""

    runtime: SourceNoticeRuntime
    identity: SourceIdentity
    # Those to tell of an outage, as far as they can be read now.
    routed: Callable[[], Awaitable[tuple[ContextId, ...]]]
    # Those that may have been told of one, also by an earlier Host.
    possible: Callable[[], tuple[ContextId, ...]]

    async def tell_restored(self, context_id: ContextId) -> None:
        """Tell a Context the end of the outage it knows of, if it knows one."""

        told = await _outage_told(self.runtime, context_id, self.identity)
        if told is None:
            return
        await state_source_failure(
            self.runtime,
            context_id=context_id,
            source=self.identity,
            handling=SourceHandling.RESTORED,
            occurrence=str(told),
        )


def email_source(
    runtime: SourceNoticeRuntime, connection: EmailConnection
) -> SupervisedSource:
    """An email connection as the one Context it serves hears of it."""

    context_ids = (connection.execution.context_id,)

    async def routed() -> tuple[ContextId, ...]:
        return context_ids

    return SupervisedSource(
        runtime,
        SourceIdentity(kind=SourceKind.EMAIL, name=connection.name),
        routed=routed,
        possible=lambda: context_ids,
    )


async def state_source_failure(
    runtime: SourceFailureRuntime,
    *,
    context_id: ContextId,
    source: SourceIdentity,
    handling: SourceHandling,
    occurrence: str,
    item: str = "",
    reason: str = "",
) -> None:
    """Commit one source fact to one Context.

    `occurrence` names what is being stated -- a refused item's provider
    identity, or one unavailability episode -- so a retried submission states
    it once.
    """

    command_id = derive_source_failure_command_id(
        str(context_id),
        source.kind.value,
        source.platform,
        source.name,
        handling.value,
        occurrence,
    )
    await runtime.submit(
        context_id,
        Command(
            command_id=command_id,
            name=RECORD_SOURCE_FAILURE,
            data=RecordSourceFailure(
                owner_context_id=context_id,
                source=source,
                handling=handling,
                item=bounded_source_text(item, MAX_SOURCE_ITEM_CHARS) if item else "",
                reason=(
                    ""
                    if handling is SourceHandling.RESTORED
                    else bounded_source_text(reason)
                ),
                message_id=derive_message_id(command_id, 0),
                occurred_at=runtime.command_time(),
            ),
        ),
        deadline=runtime.new_deadline(),
    )


__all__ = [
    "SourceFailureRuntime",
    "SourceNoticeRuntime",
    "SupervisedSource",
    "email_source",
    "state_source_failure",
    "tell_unavailable",
]
