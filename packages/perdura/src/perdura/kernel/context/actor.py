"""The one writer of a Context: it runs its Commands on its rows, in order."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Collection, Iterator, Mapping
from contextlib import (
    AbstractContextManager,
    asynccontextmanager,
    contextmanager,
)
from functools import partial
from typing import Protocol

import anyio
from loguru import logger
from perdura.kernel.actor.log_advance_observer import (
    CommittedLogAdvanceObserver,
    LogAdvanceObserver,
)
from perdura.kernel.actor.ref import ActorMailbox, ActorRef, ActorRequest
from perdura.kernel.context.interrupted_request import (
    OpenModelRequest,
    OpenRequestReader,
    no_open_request,
)
from perdura.kernel.context.loop_attribution import loop_work_of
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.command_refusal import CommandRefusal
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandIdReuseDetected,
    ConcurrentWriterDetected,
    MessageLogCommitRolledBack,
    StoredRowInvalid,
)
from perdura.kernel.messaging.row_commands import (
    CommandStore,
    RowCommand,
    execute_command,
)
from perdura.kernel.messaging.rows import RowStore
from perdura.kernel.operation.deadline import LocalDeadline, create_local_deadline
from perdura.kernel.operation.stop_clock import SharedStopClock
from perdura.kernel.run.change_names import committed_change_names
from perdura.primitive.identities import CommandName, ContextId, LogPosition
from returns.result import Failure


class ContextStore(CommandStore, Protocol):
    async def close(self) -> None: ...


# Told which kinds of row a commit wrote and the position it reached.
type Committed = Callable[[Collection[str], LogPosition], None]


@contextmanager
def _unwatched() -> Iterator[Committed]:
    yield lambda written, position: None


class ContextActor:
    """The one writer of a Context's store.

    It holds where its log stands and nothing of the Context: a Command reads
    the rows it needs inside its own transaction, and readers ask the store.
    """

    def __init__(
        self,
        *,
        context_id: ContextId,
        message_log: ContextStore,
        position: LogPosition,
        commands: Mapping[CommandName, RowCommand[ContextTransaction]],
        observer: LogAdvanceObserver,
        on_fault: Callable[[BaseException], None],
        mailbox_capacity: int,
        shutdown_timeout_seconds: float,
        stop_clock: SharedStopClock | None = None,
        open_request: OpenRequestReader = no_open_request,
        committing: Callable[[], AbstractContextManager[Committed]] = _unwatched,
    ) -> None:
        self._context_id = context_id
        self._message_log = message_log
        self._position = position
        self._commands = commands
        self._observer = observer
        self._on_fault = on_fault
        self._shutdown_timeout_seconds = shutdown_timeout_seconds
        self._stop_clock = stop_clock
        self._open_request = open_request
        self._committing = committing
        self._mailbox = ActorMailbox[Command, AppendReceipt](
            actor_name="ContextActor", capacity=mailbox_capacity
        )
        self._started = False
        self._stopped = anyio.Event()

    @property
    def ref(self) -> ActorRef[Command, AppendReceipt]:
        return self._mailbox.ref

    @property
    def position(self) -> LogPosition:
        """Where the log stands after the last Command that was answered."""

        return self._position

    @property
    def is_quiet(self) -> bool:
        """Whether no Command is waiting or running."""

        return not self._mailbox.has_requests

    @property
    def fault_cause(self) -> BaseException | None:
        return self._mailbox.fault_cause

    async def _process(self, request: ActorRequest[Command, AppendReceipt]) -> None:
        # Read here: the event loop writes it while the store's thread runs.
        begin = partial(self._begin, self._open_request(self._context_id))
        with self._committing() as committed_at:
            committed = await execute_command(
                self._message_log, self._commands, request.input, begin
            )
            receipt, transaction = committed
            if transaction is not None:
                self._position = receipt.last_position
                committed_at(
                    {kind for kind, _key in transaction.changes}, self._position
                )
        await request.reply(receipt)
        if transaction is not None:
            self._publish(transaction)

    def _begin(
        self,
        open_request: OpenModelRequest | None,
        rows: RowStore,
        position: LogPosition,
        command: Command,
    ) -> ContextTransaction:
        del command
        if position != self._position:
            raise ConcurrentWriterDetected(
                expected_position=self._position, actual_position=position
            )
        return ContextTransaction(rows, position, open_request=open_request)

    def _publish(self, transaction: ContextTransaction) -> None:
        """Tell who listens that the log moved. A commit stands without them."""

        try:
            published = (
                self._observer.publish_committed(
                    self._position, committed_change_names(transaction.facts)
                )
                if isinstance(self._observer, CommittedLogAdvanceObserver)
                else self._observer.publish(self._position)
            )
        except Exception as error:
            logger.warning("Context log advance observer failed: {}", error)
        else:
            if isinstance(published, Failure):
                logger.warning(
                    "Context log advance observer failed: {}", published.failure()
                )

    async def _serve(self) -> None:
        with loop_work_of(self._context_id):
            try:
                await self._serve_requests()
            finally:
                self._mailbox.end()
                self._stopped.set()

    async def _serve_requests(self) -> None:
        while True:
            try:
                request = await self._mailbox.receive()
            except (anyio.EndOfStream, anyio.ClosedResourceError):
                return
            try:
                await self._process(request)
            except (
                CommandIdReuseDetected,
                CommandRefusal,
                MessageLogCommitRolledBack,
                StoredRowInvalid,
            ) as error:
                # Nothing was written, or all of it was undone: only the request
                # fails.
                await request.fail(error)
            except Exception as error:
                try:
                    self._on_fault(error)
                except Exception as notification_error:
                    logger.error(
                        "Context quarantine observer failed: {}", notification_error
                    )
                await self._mailbox.fault(error)
                return

    def _shutdown_timeout(
        self, deadline: LocalDeadline | None
    ) -> tuple[float, LocalDeadline | None]:
        """Seconds for the next shielded shutdown step.

        Without a Host clock this keeps one local deadline so a later step
        receives only what the first step left. With a clock, each step reads
        the shared unwind allowance. A spent allowance is a zero timeout, not
        a rejected deadline.
        """

        if self._stop_clock is None:
            if deadline is None:
                deadline = create_local_deadline(self._shutdown_timeout_seconds)
            return deadline.remaining_seconds(anyio.current_time()), deadline
        return (
            max(0.0, self._stop_clock.unwind_allowance(self._shutdown_timeout_seconds)),
            deadline,
        )

    async def quiesce(self) -> None:
        await self._mailbox.close_ingress()
        timeout, _deadline = self._shutdown_timeout(None)
        with anyio.fail_after(timeout):
            await self._stopped.wait()

    @asynccontextmanager
    async def running(self) -> AsyncIterator[ContextActor]:
        if self._started:
            raise ValueError("ContextActor lifetime can only be opened once")
        self._started = True
        shutdown_deadline: LocalDeadline | None = None
        try:
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(self._serve)
                try:
                    yield self
                finally:
                    timeout, shutdown_deadline = self._shutdown_timeout(
                        shutdown_deadline
                    )
                    with anyio.fail_after(timeout, shield=True):
                        await self.quiesce()
        finally:
            timeout, _deadline = self._shutdown_timeout(shutdown_deadline)
            with anyio.fail_after(timeout, shield=True):
                try:
                    await self._mailbox.close()
                finally:
                    await self._message_log.close()


__all__ = ["ContextActor", "ContextStore"]
