"""Starlette lifespan adapter for the resident HTTP host state."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress

from loguru import logger
from perdura.api.http.deps import SERVER_STATE_KEY, HostServerState
from starlette.applications import Starlette


@asynccontextmanager
async def host_http_lifespan(
    app: Starlette,
    *,
    open_server_state: Callable[[], AbstractAsyncContextManager[HostServerState]],
    after_open: Callable[[HostServerState], Awaitable[None]] | None = None,
    on_ready: Callable[[], None] | None = None,
) -> AsyncGenerator[None]:
    """Install one already-composed host state for the Starlette lifespan.

    `after_open` runs on the opened state before the Host reports ready;
    `on_ready` hears it before the ready line is written, so whoever acts on
    that line finds the supervisor already told.
    """

    logger.debug("[api] starting resident ApplicationServices")
    async with open_server_state() as server_state:
        setattr(app.state, SERVER_STATE_KEY, server_state)
        try:
            if after_open is not None:
                await after_open(server_state)
            if on_ready is not None:
                on_ready()
            logger.info("[api] resident ApplicationServices ready")
            yield
        finally:
            logger.info("[api] shutting down resident ApplicationServices")
            with suppress(AttributeError):
                delattr(app.state, SERVER_STATE_KEY)
            logger.info("[api] shutdown complete")


__all__ = ["host_http_lifespan"]
