"""How a list over several Contexts names one that cannot open."""

from typing import Protocol

from perdura.abi.observability import ContextUnavailableCause
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.contracts.public.context_list import PublicUnavailableContext
from perdura.kernel.instance.context_provisioning import ContextDirectoryEntry
from perdura.primitive.identities import ContextId


class StoredTitleReads(Protocol):
    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None: ...


async def unavailable_context(
    reads: StoredTitleReads,
    call: BoundaryCallContext,
    entry: ContextDirectoryEntry,
    error: ContextRuntimeUnavailableError,
) -> PublicUnavailableContext:
    intent = entry.intent
    cause, failure, plugins = error.seen_from(intent.context_id)
    title = await reads.stored_title(call, intent.context_id)
    return PublicUnavailableContext(
        context_id=intent.context_id,
        parent_context_id=intent.parent_context_id,
        layer=intent.layer,
        # Its own record may be unreadable; then the name it was created with.
        title=title or intent.title,
        unavailable_context_id=error.context_id,
        cause=cause,
        failure=failure,
        plugins=plugins,
    )


def context_being_created(entry: ContextDirectoryEntry) -> PublicUnavailableContext:
    """Name a Context whose creation is not finished; it has no owner to ask."""

    intent = entry.intent
    return PublicUnavailableContext(
        context_id=intent.context_id,
        parent_context_id=intent.parent_context_id,
        layer=intent.layer,
        title=intent.title,
        unavailable_context_id=intent.context_id,
        cause=ContextUnavailableCause.BEING_CREATED,
        failure=None,
        plugins=(),
    )


__all__ = ["StoredTitleReads", "context_being_created", "unavailable_context"]
