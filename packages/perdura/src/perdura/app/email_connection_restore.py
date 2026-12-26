"""The Email connections an Instance holds, restored after a Host start."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import uuid4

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
from perdura.app.context_runtime_queries import ContextQuestions
from perdura.app.plugin_host.runtime_config_binding import (
    InstanceRuntimeConfigState,
)
from perdura.app.source_supervision import (
    SourceFailureRuntime,
    state_source_failure,
)
from perdura.kernel.context.events.source_failure import (
    SourceHandling,
    SourceIdentity,
    SourceKind,
)
from perdura.primitive.backoff import SOURCE_RETRY_BACKOFF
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
    source_failures: SourceFailureRuntime,
) -> tuple[UnrestoredEmailConnection, ...]:
    """Reconcile retained Context ownership before opening any transport.

    A connection that cannot be restored is unavailable as a whole: its
    Context is told why, and it is returned for `retry_email_restores`, which
    retries it in the background.
    """

    unrestored: list[UnrestoredEmailConnection] = []
    for connection in runtime.state.gateways.email_connections:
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
        except Exception as error:
            reason = sanitize_diagnostic_text(str(error))
            logger.error(
                "[email-restore] connection unavailable; connection_id={} exception_type={} reason={!r}",
                connection.connection_id,
                type(error).__qualname__,
                reason,
            )
            failed = UnrestoredEmailConnection(connection, uuid4().hex, reason)
            failed.told = await _state_email_source(
                source_failures, failed, SourceHandling.UNAVAILABLE
            )
            unrestored.append(failed)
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
    source_failures: SourceFailureRuntime,
) -> None:
    """Retry each unrestored connection with backoff until it is restored or gone.

    Its Context is told what it could not be told before, on the same retries.
    """

    pending = list(unrestored)
    failures = 0
    while pending:
        failures += 1
        await anyio.sleep(SOURCE_RETRY_BACKOFF.delay(failures))
        retained = runtime.state.gateways.email_connections
        still: list[UnrestoredEmailConnection] = []
        for failed in pending:
            if failed.connection not in retained:
                continue
            try:
                if not failed.restored:
                    await _restore_email_connection(
                        failed.connection,
                        runtime=runtime,
                        email=email,
                        configuration=configuration,
                        contexts=contexts,
                        connections=connections,
                        prepare_lease=prepare_lease,
                    )
            except Exception as error:
                logger.warning(
                    "[email-restore] retry failed; connection_id={} exception_type={}",
                    failed.connection.connection_id,
                    type(error).__qualname__,
                )
                failed.told = failed.told or await _state_email_source(
                    source_failures, failed, SourceHandling.UNAVAILABLE
                )
                still.append(failed)
                continue
            failed.restored = True
            if failed.told and not await _state_email_source(
                source_failures, failed, SourceHandling.RESTORED
            ):
                still.append(failed)
        pending = still


@dataclass
class UnrestoredEmailConnection:
    connection: EmailConnection
    episode: str
    reason: str
    # Whether its Context was told that it is unavailable.
    told: bool = False
    restored: bool = False


async def _state_email_source(
    source_failures: SourceFailureRuntime,
    failed: UnrestoredEmailConnection,
    handling: SourceHandling,
) -> bool:
    """Whether the Context was told."""

    connection = failed.connection
    try:
        await state_source_failure(
            source_failures,
            context_id=connection.execution.context_id,
            source=SourceIdentity(kind=SourceKind.EMAIL, name=connection.name),
            handling=handling,
            occurrence=f"{connection.connection_id}:{failed.episode}",
            reason=failed.reason,
        )
    except Exception:
        logger.exception(
            "[email-restore] source fact not committed; connection_id={}",
            connection.connection_id,
        )
        return False
    return True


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
