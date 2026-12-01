"""The one supervision contract every event source and inbound channel follows.

A source failure is handled exactly one of three ways:

1. One item deterministically refused (an attachment over the ingress limit,
   a file the provider will not serve, an item naming no content): the item is
   skipped, the source's cursor advances past it, and the Context it was for
   receives `event.source_item_refused`.
2. A transient failure (network, rate limit): the same work is retried with
   `SOURCE_RETRY_BACKOFF`; nothing reaches the Agent.
3. The source unavailable as a whole (a watch quota spent, a consumer dead, a
   restore that failed): the Contexts subscribed to it receive
   `event.source_unavailable`, and the source is retried in the background with
   `SOURCE_RETRY_BACKOFF` until it starts, when they receive
   `event.source_restored`.

This module holds the one submission of a source fact; the backoff every
source waits by is `perdura.primitive.backoff.SOURCE_RETRY_BACKOFF`. Each source decides which handling a failure is,
because only it knows what its errors mean.
"""

from __future__ import annotations

from typing import Protocol

from perdura.abi.execution.deadline import LocalDeadline
from perdura.kernel.context.events.source_failure import (
    MAX_SOURCE_ITEM_CHARS,
    RECORD_SOURCE_FAILURE,
    RecordSourceFailure,
    SourceHandling,
    SourceIdentity,
    bounded_source_text,
    derive_source_failure_command_id,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.primitive.identities import ContextId, OccurredAt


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
    "state_source_failure",
]
