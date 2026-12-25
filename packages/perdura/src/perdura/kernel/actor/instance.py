"""The sole Instance administration Actor and MessageLog writer."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Protocol

import anyio
from loguru import logger
from perdura.kernel.actor.log_advance_observer import (
    LogAdvanceObserver,
    ObserverPublishFailure,
)
from perdura.kernel.actor.ref import (
    ActorFaultedError,
    ActorMailbox,
    ActorRef,
    ActorRequest,
)
from perdura.kernel.instance.definitions import INSTANCE_COMMANDS
from perdura.kernel.instance.rows import InstanceRows, InstanceTransaction
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandIdReuseDetected,
    ConcurrentWriterDetected,
    MessageLogError,
    MessageLogValidationFailed,
)
from perdura.kernel.messaging.row_commands import CommandStore, execute_command
from perdura.kernel.messaging.rows import RowStore
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import LogPosition
from returns.result import Failure, Result


class InstanceStore(CommandStore, Protocol):
    """The store the Instance owner writes, and closes when it stops."""

    async def close(self) -> None: ...


class InstanceActorShutdownFailed(RuntimeError):
    """One or more InstanceActor-owned resources failed to close."""

    def __init__(
        self,
        *,
        mailbox_error: BaseException | None,
        message_log_error: BaseException | None,
    ) -> None:
        self.mailbox_error = mailbox_error
        self.message_log_error = message_log_error
        mailbox_context = (
            "none"
            if mailbox_error is None
            else f"{type(mailbox_error).__name__}: {mailbox_error}"
        )
        message_log_context = (
            "none"
            if message_log_error is None
            else f"{type(message_log_error).__name__}: {message_log_error}"
        )
        super().__init__(
            "instance.py:InstanceActor.running: owned resource shutdown failed; "
            f"mailbox_error={mailbox_context}; "
            f"message_log_error={message_log_context}"
        )


class InstanceActor:
    """One bounded structured Actor owning the instance Command write path."""

    def __init__(
        self,
        *,
        message_log: InstanceStore,
        initial_rows: InstanceRows,
        verify_resource: Callable[[ResourceRecord], bool],
        observer: LogAdvanceObserver,
        mailbox_capacity: int,
        on_fault: Callable[[BaseException], None] | None = None,
    ) -> None:
        self._message_log = message_log
        # What readers see: the rows of the last commit. Commands read the store.
        self._state = initial_rows
        self._verify_resource = verify_resource
        self._observer = observer
        self._on_fault = on_fault
        self._mailbox = ActorMailbox[Command, AppendReceipt](
            actor_name="InstanceActor",
            capacity=mailbox_capacity,
        )
        self._stopped = anyio.Event()

    @property
    def ref(self) -> ActorRef[Command, AppendReceipt]:
        return self._mailbox.ref

    @property
    def state(self) -> InstanceRows:
        return self._state

    @property
    def fault_cause(self) -> BaseException | None:
        """The unrecoverable error that faulted the instance control plane.

        ``None`` while healthy. `InstanceActor.running` is opened exactly once
        for the whole process and has no supervisor, so this is the only
        surface that can tell a faulted control plane apart from a healthy
        one with no committed state yet.
        """

        return self._mailbox.fault_cause

    def _publish_log_advance(
        self,
        through_position: LogPosition,
    ) -> Result[None, ObserverPublishFailure]:
        try:
            return self._observer.publish(through_position)
        except Exception as error:
            return Failure(
                ObserverPublishFailure(
                    location="instance.py:InstanceActor._publish_log_advance",
                    reason=f"{type(error).__name__}: {error}",
                    through_position=through_position,
                )
            )

    async def _process_request(
        self,
        request: ActorRequest[Command, AppendReceipt],
    ) -> None:
        receipt, committed = await self._commit(request.input)
        await request.reply(receipt)
        if committed:
            self._publish_log_advance(receipt.last_position)

    async def _commit(self, command: Command) -> tuple[AppendReceipt, bool]:
        """Run one Command in the store and show readers what it committed."""

        committed = await execute_command(
            self._message_log, INSTANCE_COMMANDS, command, self._begin
        )
        if committed.transaction is None:
            return committed.receipt, False
        self._state = self._state.after(committed.transaction)
        return committed.receipt, True

    def _begin(
        self, store: RowStore, position: LogPosition, command: Command
    ) -> InstanceTransaction:
        if position != self._state.log_position:
            raise ConcurrentWriterDetected(
                expected_position=self._state.log_position, actual_position=position
            )
        return InstanceTransaction(
            store,
            position,
            command.data,
            verify_resource=self._verify_resource,
            host_timezone=self._state.host_timezone,
        )

    async def _reject_buffered_requests(self, fault: BaseException) -> None:
        rejection = ActorFaultedError(
            "InstanceActor faulted and rejected a queued ask; "
            f"cause={type(fault).__name__}: {fault}"
        )
        while True:
            try:
                request = await self._mailbox.receive()
            except (anyio.EndOfStream, anyio.ClosedResourceError):
                return
            await request.fail(rejection)

    async def _serve(self) -> None:
        try:
            while True:
                try:
                    request = await self._mailbox.receive()
                except (anyio.EndOfStream, anyio.ClosedResourceError):
                    return
                try:
                    await self._process_request(request)
                except (CommandIdReuseDetected, MessageLogValidationFailed) as exc:
                    await request.fail(exc)
                except MessageLogError as exc:
                    # Decided once, here, at the moment the fault happens:
                    # this actor is never rebuilt in its process, so this is
                    # the only place that says why the control plane died, and
                    # the owner that opened it hears it before any caller.
                    logger.error(
                        "[kernel.actor.instance] InstanceActor faulted; the "
                        "instance control plane is now permanently unavailable "
                        "for this process; exception_type={} reason={!r}",
                        type(exc).__qualname__,
                        str(exc),
                    )
                    if self._on_fault is not None:
                        self._on_fault(exc)
                    await request.fail(exc)
                    await self._mailbox.fault(exc)
                    await self._reject_buffered_requests(exc)
                    return
                except Exception as exc:
                    await request.fail(exc)
        finally:
            self._stopped.set()

    async def quiesce(self) -> None:
        """Reject new Commands and wait for every accepted Command to finish."""

        await self._mailbox.close_ingress()
        await self._stopped.wait()

    @classmethod
    @asynccontextmanager
    async def running(
        cls,
        *,
        message_log: InstanceStore,
        initial_rows: InstanceRows,
        verify_resource: Callable[[ResourceRecord], bool],
        observer: LogAdvanceObserver,
        mailbox_capacity: int,
        on_fault: Callable[[BaseException], None] | None = None,
    ) -> AsyncIterator[InstanceActor]:
        """Own the mailbox worker, MessageLog, and shutdown ordering.

        ``on_fault`` hears, once and before any caller, the fault that makes
        the control plane unavailable for the rest of the process.
        """

        actor: InstanceActor | None = None
        try:
            actor = cls(
                message_log=message_log,
                initial_rows=initial_rows,
                verify_resource=verify_resource,
                observer=observer,
                mailbox_capacity=mailbox_capacity,
                on_fault=on_fault,
            )
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(actor._serve)
                try:
                    yield actor
                finally:
                    await actor.quiesce()
        finally:
            mailbox_error: BaseException | None = None
            message_log_error: BaseException | None = None
            with anyio.CancelScope(shield=True):
                if actor is not None:
                    try:
                        await actor._mailbox.close()
                    except BaseException as exc:
                        mailbox_error = exc
                try:
                    await message_log.close()
                except BaseException as exc:
                    message_log_error = exc
            if mailbox_error is not None or message_log_error is not None:
                shutdown_error = InstanceActorShutdownFailed(
                    mailbox_error=mailbox_error,
                    message_log_error=message_log_error,
                )
                raise shutdown_error from message_log_error or mailbox_error


__all__ = ["InstanceActor"]
