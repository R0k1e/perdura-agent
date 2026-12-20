"""One lifecycle owner for asynchronous Handle work and terminal completion.

The Context owns each completion, keyed by its durable Operation identity.
Context release stops work and suppresses late commits; execution stops do not
end the Context's asynchronous work.
"""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass

from loguru import logger
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_owned_operations import HandleCompletionPort
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithError,
    HandlePublicIdentity,
)
from perdura.primitive.identities import ContextId, OperationId, RunId

__all__ = [
    "HANDLE_COMPLETION_FAILED",
    "CompletionSettlement",
    "ContextScopedWorkCloser",
    "HandleCompletionTasks",
    "HandleOperationCancelled",
    "await_operation_outcome",
    "this_completion_was_cancelled",
]

ContextScopedWorkCloser = Callable[[], Awaitable[None]]
"""Stop the in-flight work one submitted Handle operation owns.

Each driver already has exactly one of these -- ``WebDownloadTransfer.close``,
``_OneShotInvocation.cancel``, a pending call future's
own cancellation -- so releasing its owning Context reuses
the cancellation path that Handle's own ``cancel()`` uses rather than
introducing a second one.
"""


HANDLE_COMPLETION_FAILED = SyscallErrorCode("handle_completion_failed")


@dataclass(frozen=True)
class CompletionSettlement:
    """What settles one operation as failed when its completion raises.

    The scheduling call site is the only place that holds the operation's own
    port and the identity its ``handle.ready`` names, so it states them here.
    """

    operations: HandleCompletionPort
    identity: HandlePublicIdentity
    operation: str

    async def settle_failed(
        self, operation_id: OperationId, cause: BaseException
    ) -> bool:
        """Commit the failed terminal, unless the operation is already settled.

        A completion can raise after its own terminal was committed, and a
        second terminal for a settled operation is refused by the Command
        pipeline, so the record is read first.
        """

        record = self.operations.handle_operation_record(operation_id)
        if record is None or record.phase is OperationPhase.SETTLED:
            return False
        stated = f"{type(cause).__name__}: {cause}"
        await self.operations.complete_handle_operation(
            HandleCompletionWithError(
                operation_id=operation_id,
                identity=self.identity,
                operation=self.operation,
                status=OperationOutcome.FAILED,
                error=SyscallError(
                    category=SyscallErrorCategory.INTERNAL,
                    code=HANDLE_COMPLETION_FAILED,
                    developer=DeveloperDiagnostic(
                        summary=(
                            f"The result of {self.operation} could not be recorded: "
                            f"{stated}"
                        )
                    ),
                    agent_sentence=stated_text_sentence(
                        None,
                        f"The result of {self.operation} could not be recorded: "
                        f"{stated}",
                        FailureClause.DID_NOT_COMPLETE,
                        subject="This call",
                    ),
                    details={"exception_type": type(cause).__name__},
                ),
            )
        )
        return True


class HandleOperationCancelled(Exception):
    """The Handle operation's own future was cancelled.

    Distinct from the ``asyncio.CancelledError`` a completion task receives
    when *that task* is cancelled. The two arrive at the same ``await`` and
    mean opposite things: this one is the operation's terminal outcome and is
    committed like any other, while a cancellation of the completion task
    means its Context or its owner is going away and it must commit nothing.
    """


def this_completion_was_cancelled() -> bool:
    """Whether the running completion task itself was asked to stop.

    The one discriminator between the two cancellations that arrive as the
    same ``CancelledError``. A completion task that answers this wrongly
    commits a Command against a Context that is being released -- which is
    exactly what cancelling it was meant to prevent.
    """

    current = asyncio.current_task()
    return current is not None and current.cancelling() > 0


async def await_operation_outcome[ResultT](
    future: asyncio.Future[ResultT],
) -> ResultT:
    """Await one Handle operation's own outcome, keeping the two cancellations apart.

    ``asyncio.shield`` reports both a cancelled operation and a cancelled
    completion task as ``CancelledError``. A cancellation this task itself was
    asked for propagates; only the future's own cancellation comes back as an
    outcome the caller may commit.
    """

    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        if this_completion_was_cancelled():
            raise
        if future.cancelled():
            raise HandleOperationCancelled from None
        raise


class HandleCompletionTasks:
    """Track each completion by its Context and Operation."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[None]] = set()
        self._by_operation: dict[tuple[ContextId, OperationId], asyncio.Task[None]] = {}
        self._by_context: dict[ContextId, set[asyncio.Task[None]]] = {}
        self._work_by_context: dict[
            ContextId, dict[OperationId, tuple[RunId | None, ContextScopedWorkCloser]]
        ] = {}
        self._released_contexts: set[ContextId] = set()

    def register_context_work(
        self,
        operation_id: OperationId,
        *,
        context_id: ContextId,
        run_id: RunId | None,
        close: ContextScopedWorkCloser,
    ) -> None:
        self._work_by_context.setdefault(context_id, {})[operation_id] = (run_id, close)

    def forget_work(self, operation_id: OperationId, *, context_id: ContextId) -> None:
        owned = self._work_by_context.get(context_id)
        if owned is not None:
            owned.pop(operation_id, None)
            if not owned:
                self._work_by_context.pop(context_id, None)

    def owns(self, operation_id: OperationId, *, context_id: ContextId) -> bool:
        """Whether this Operation's work, or the commit of its end, still runs here."""

        return (
            operation_id in self._work_by_context.get(context_id, {})
            or (context_id, operation_id) in self._by_operation
        )

    def schedule(
        self,
        operation_id: OperationId,
        coro_factory: Callable[[], Coroutine[object, object, None]],
        *,
        context_id: ContextId,
        run_id: RunId | None,
        settlement: CompletionSettlement | None = None,
        on_finished: Callable[[], None] | None = None,
    ) -> None:
        self.forget_work(operation_id, context_id=context_id)
        if context_id in self._released_contexts:
            if on_finished is not None:
                on_finished()
            return
        identity = (context_id, operation_id)
        if identity in self._by_operation:
            if on_finished is not None:
                on_finished()
            return
        task = asyncio.create_task(
            self._complete(operation_id, coro_factory, context_id, run_id, settlement)
        )
        self._tasks.add(task)
        self._by_operation[identity] = task
        self._by_context.setdefault(context_id, set()).add(task)

        def untrack(finished: asyncio.Task[None]) -> None:
            self._tasks.discard(finished)
            self._by_operation.pop(identity, None)
            owned = self._by_context.get(context_id)
            if owned is not None:
                owned.discard(finished)
                if not owned:
                    self._by_context.pop(context_id, None)
            if not finished.cancelled():
                error = finished.exception()
                if error is not None:
                    logger.warning(
                        "[handle-completion] completion did not commit; context_id={} run_id={} operation_id={} exception_type={} reason={!r}",
                        context_id,
                        run_id,
                        operation_id,
                        type(error).__qualname__,
                        str(error),
                    )
            if on_finished is not None:
                on_finished()

        task.add_done_callback(untrack)

    async def _complete(
        self,
        operation_id: OperationId,
        coro_factory: Callable[[], Coroutine[object, object, None]],
        context_id: ContextId,
        run_id: RunId | None,
        settlement: CompletionSettlement | None,
    ) -> None:
        try:
            await coro_factory()
        except Exception as error:
            if settlement is None or context_id in self._released_contexts:
                raise
            if not await settlement.settle_failed(operation_id, error):
                raise
            logger.warning(
                "[handle-completion] completion failed and operation settled; context_id={} run_id={} operation_id={} exception_type={} reason={!r}",
                context_id,
                run_id,
                operation_id,
                type(error).__qualname__,
                str(error),
            )

    async def open_context(self, context_id: ContextId) -> None:
        self._released_contexts.discard(context_id)

    async def release_context(self, context_id: ContextId) -> None:
        self._released_contexts.add(context_id)
        registered = dict(self._work_by_context.pop(context_id, {}))
        await self._close_work(context_id, tuple(registered.items()))
        await self._cancel_and_await(tuple(self._by_context.get(context_id, ())))
        self._by_context.pop(context_id, None)

    @staticmethod
    async def _close_work(
        context_id: ContextId,
        registered: tuple[
            tuple[OperationId, tuple[RunId | None, ContextScopedWorkCloser]], ...
        ],
    ) -> None:
        for operation_id, (run_id, close) in registered:
            try:
                await close()
            except Exception as error:
                logger.warning(
                    "[handle-completion] work did not stop; context_id={} run_id={} operation_id={} exception_type={} reason={!r}",
                    context_id,
                    run_id,
                    operation_id,
                    type(error).__qualname__,
                    str(error),
                )

    async def shutdown(self) -> None:
        for context_id in tuple(set(self._work_by_context) | set(self._by_context)):
            await self.release_context(context_id)
        await self._cancel_and_await(tuple(self._tasks))
        self._tasks.clear()
        self._by_operation.clear()
        self._by_context.clear()
        self._work_by_context.clear()
        self._released_contexts.clear()

    @staticmethod
    async def _cancel_and_await(tasks: tuple[asyncio.Task[None], ...]) -> None:
        pending = tuple(task for task in tasks if not task.done())
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
