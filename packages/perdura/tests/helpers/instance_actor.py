"""A running Instance writer over a real store file."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.actor.instance import InstanceActor
from perdura.kernel.actor.log_advance import LogAdvanceHub, LogAdvanceObserver
from perdura.kernel.instance.definitions import build_instance_message_definitions
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID, InstanceRows
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.resource.models import ResourceRecord

from helpers.host_environment import TEST_HOST_DEFAULTS


async def open_instance_log(path: Path) -> SQLiteMessageLog:
    definitions, _installer = compose_effective_message_definition_registry(
        build_instance_message_definitions()
    )
    return await SQLiteMessageLog.open(
        path,
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId(str(LOCAL_INSTANCE_ID)),
    )


async def committed_rows(log: SQLiteMessageLog) -> InstanceRows:
    """The rows as a restart reads them, on the test Host's own zone."""

    return await log.read_rows(
        partial(InstanceRows.read, host_timezone=TEST_HOST_DEFAULTS.timezone_name)
    )


@asynccontextmanager
async def running_instance(
    store: Path | SQLiteMessageLog,
    *,
    verify_resource: Callable[[ResourceRecord], bool] = lambda _record: True,
    observer: LogAdvanceObserver | None = None,
    on_fault: Callable[[BaseException], None] | None = None,
) -> AsyncIterator[InstanceActor]:
    """Serve one Instance store; the writer closes the log it is given."""

    log = await open_instance_log(store) if isinstance(store, Path) else store
    async with InstanceActor.running(
        message_log=log,
        initial_rows=await committed_rows(log),
        verify_resource=verify_resource,
        observer=observer or LogAdvanceHub(location="Instance fixture"),
        mailbox_capacity=8,
        on_fault=on_fault,
    ) as actor:
        yield actor


__all__ = ["committed_rows", "open_instance_log", "running_instance"]
