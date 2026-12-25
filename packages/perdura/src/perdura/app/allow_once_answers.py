"""Hold an Allow once grant together with the answer that gives it."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import anyio
from loguru import logger
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.primitive.identities import ContextId, MessageId


@asynccontextmanager
async def allowed_once_with_the_answer(
    grants: HostApprovalGrants,
    context_id: ContextId,
    goal_epoch: int,
    *,
    request_message_id: MessageId,
    entries: tuple[AlwaysAllowEntry, ...],
    recorded: Callable[[], Awaitable[bool]],
) -> AsyncIterator[None]:
    """Give ``entries`` to the first call that needs them once the body records
    their answer.

    The record and the grant are one step for a cancelled request: either both
    happen or neither does. An answer recorded before the body gives nothing,
    because this Host, or one before it, already gave its grant and a call may
    have spent it.
    """

    if not entries:
        yield
        return
    with anyio.CancelScope(shield=True):
        if await recorded():
            yield
            return

        async def hold_if_recorded() -> None:
            if await recorded():
                grants.grant_once(
                    str(context_id), goal_epoch, str(request_message_id), entries
                )

        try:
            yield
        except BaseException:
            try:
                await hold_if_recorded()
            except Exception as error:
                # Whether the answer was recorded is unknown, so nothing is
                # allowed and a later call asks again.
                logger.warning(
                    "An Allow once is not held after a failed answer; "
                    "error_type={!r} error={!r}",
                    type(error).__name__,
                    str(error),
                )
            raise
        await hold_if_recorded()


__all__ = ["allowed_once_with_the_answer"]
