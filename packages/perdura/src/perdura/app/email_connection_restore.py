"""The Email connections an Instance holds, restored after a Host start."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from functools import partial

import anyio
from loguru import logger
from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.email import (
    EmailConnection,
    EmailConnectionLifecyclePort,
    EmailDeliveryRoute,
    EmailOperationContext,
    EmailOperationPort,
)
from perdura.abi.plugin.provider_stream_liveness import (
    HostIsStopping,
    provider_stop_marked,
    wait_for_provider_stop,
)
from perdura.app.context_runtime_queries import ContextQuestions
from perdura.app.plugin_host.runtime_config_binding import (
    InstanceRuntimeConfigState,
)
from perdura.app.source_retries import SourceNotices
from perdura.app.source_supervision import SourceNoticeRuntime, email_source
from perdura.app.startup_recovery import StartupRecovery
from perdura.primitive.identities import ContextId, OperationId
from perdura.primitive.text_redaction import sanitize_diagnostic_text


async def release_email_connections(
    *,
    context_id: ContextId,
    connections: EmailConnectionLifecyclePort,
    email: EmailOperationPort,
) -> None:
    """Idempotently release a closing Context's canonical Email leases."""
    for connection in connections.connections():
        if connection.execution.context_id != context_id:
            continue
        await connections.remove(
            connection.connection_id,
            operation_id=OperationId(f"email-release:{connection.connection_id}"),
        )
        await email.release(connection)


async def restore_email_connections(
    *,
    runtime: InstanceRuntimeConfigState,
    email: EmailOperationPort,
    configuration: Callable[[EmailDeliveryRoute], Awaitable[EmailOperationContext]],
    contexts: ContextQuestions,
    connections: EmailConnectionLifecyclePort,
    prepare_lease: Callable[
        [EmailConnection, EmailOperationContext], Awaitable[Callable[[], None]]
    ],
    source_failures: SourceNoticeRuntime,
    startup: StartupRecovery | None = None,
) -> tuple[UnrestoredEmailConnection, ...]:
    """Reconcile retained Context ownership before opening any transport.

    During startup each connection owns its attempt and retries. A caller
    without a task group receives the failures to retry itself.
    """

    unrestored: list[UnrestoredEmailConnection] = []
    stopping = False

    async def restore(connection: EmailConnection) -> None:
        nonlocal stopping
        try:
            await _restore_email_connection(
                connection,
                runtime=runtime,
                email=email,
                configuration=configuration,
                contexts=contexts,
                connections=connections,
                prepare_lease=prepare_lease,
            )
        except HostIsStopping:
            stopping = True
            return
        except Exception as error:
            if connection not in runtime.state.gateways.email_connections:
                return
            reason = sanitize_diagnostic_text(str(error))
            logger.error(
                "[email-restore] connection unavailable; connection_id={} exception_type={} reason={!r}",
                connection.connection_id,
                type(error).__qualname__,
                reason,
            )
            notices = SourceNotices(email_source(source_failures, connection))
            retry_in = await notices.failed(reason)
            failed = UnrestoredEmailConnection(connection, notices, retry_in)
            if startup is None:
                unrestored.append(failed)
            else:
                startup.tasks.start_soon(
                    partial(
                        retry_email_restores,
                        (failed,),
                        runtime=runtime,
                        email=email,
                        configuration=configuration,
                        contexts=contexts,
                        connections=connections,
                        prepare_lease=prepare_lease,
                    )
                )

    for connection in runtime.state.gateways.email_connections:
        if stopping or provider_stop_marked():
            break
        if startup is None:
            await restore(connection)
        else:
            await startup.start(
                str(connection.connection_id), partial(restore, connection)
            )
    return tuple(unrestored)


async def retry_email_restores(
    unrestored: tuple[UnrestoredEmailConnection, ...],
    *,
    runtime: InstanceRuntimeConfigState,
    email: EmailOperationPort,
    configuration: Callable[[EmailDeliveryRoute], Awaitable[EmailOperationContext]],
    contexts: ContextQuestions,
    connections: EmailConnectionLifecyclePort,
    prepare_lease: Callable[
        [EmailConnection, EmailOperationContext], Awaitable[Callable[[], None]]
    ],
) -> None:
    """Retry each unrestored connection until it is restored or gone, or the Host stops.

    The connection that works again tells its Context the end of an outage.
    """

    pending = list(unrestored)
    while pending:
        if await wait_for_provider_stop(max(failed.retry_in for failed in pending)):
            return
        retained = runtime.state.gateways.email_connections
        still: list[UnrestoredEmailConnection] = []
        for failed in pending:
            if failed.connection not in retained:
                continue
            try:
                await _restore_email_connection(
                    failed.connection,
                    runtime=runtime,
                    email=email,
                    configuration=configuration,
                    contexts=contexts,
                    connections=connections,
                    prepare_lease=prepare_lease,
                )
            except HostIsStopping:
                return
            except Exception as error:
                if failed.connection not in runtime.state.gateways.email_connections:
                    continue
                logger.warning(
                    "[email-restore] retry failed; connection_id={} exception_type={}",
                    failed.connection.connection_id,
                    type(error).__qualname__,
                )
                retry_in = await failed.notices.failed(
                    sanitize_diagnostic_text(str(error))
                )
                still.append(replace(failed, retry_in=retry_in))
        pending = still


@dataclass(frozen=True)
class UnrestoredEmailConnection:
    connection: EmailConnection
    notices: SourceNotices
    retry_in: float


async def _restore_email_connection(
    connection: EmailConnection,
    *,
    runtime: InstanceRuntimeConfigState,
    email: EmailOperationPort,
    configuration: Callable[[EmailDeliveryRoute], Awaitable[EmailOperationContext]],
    contexts: ContextQuestions,
    connections: EmailConnectionLifecyclePort,
    prepare_lease: Callable[
        [EmailConnection, EmailOperationContext], Awaitable[Callable[[], None]]
    ],
) -> None:
    if connection not in runtime.state.gateways.email_connections:
        return
    if runtime.state.contexts.entry(connection.execution.context_id) is None:
        await release_email_connections(
            context_id=connection.execution.context_id,
            connections=connections,
            email=email,
        )
        return
    state = await contexts.now(connection.execution.context_id)
    if state.record.lifecycle is not ContextLifecycle.OPEN:
        await release_email_connections(
            context_id=connection.execution.context_id,
            connections=connections,
            email=email,
        )
        return
    context = await configuration(
        EmailDeliveryRoute(
            owner=connection.owner,
            name=connection.name,
            execution=connection.execution,
        )
    )
    adopt = await prepare_lease(connection, context)
    restored = await email.connect(
        connection.name,
        context,
        acquisition_id=OperationId(f"email-restore:{connection.connection_id}"),
        retained=connection,
    )
    try:
        if restored.connection != connection:
            raise RuntimeError(
                "Restored adapter differs from retained canonical Email connection metadata"
            )
        if connection not in runtime.state.gateways.email_connections:
            raise PermissionError("Retained Email acquisition is no longer current")
        adopt()
    except BaseException:
        with anyio.CancelScope(shield=True):
            await email.release(restored.connection)
        raise


__all__ = [
    "UnrestoredEmailConnection",
    "release_email_connections",
    "restore_email_connections",
    "retry_email_restores",
]
