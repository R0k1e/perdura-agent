"""Own the local CLI run interval for a resident Host open."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from perdura.app.application_services import ApplicationServices
from perdura.infra.telemetry.startup import startup_session


@asynccontextmanager
async def open_local_cli_application(
    inner: AbstractAsyncContextManager[ApplicationServices],
) -> AsyncIterator[ApplicationServices]:
    with startup_session() as startup:
        startup.mark_cli_run_start()
        async with inner as services:
            yield services
