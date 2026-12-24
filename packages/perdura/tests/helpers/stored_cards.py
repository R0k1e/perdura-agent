"""Stored Contexts as the person at the Dashboard answers their cards."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.plugin.interaction_protocol import InteractionRequest
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
    authorize_operator_call,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    PositionedMessage,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PrincipalId,
    RequestId,
)
from pydantic import BaseModel

from helpers.context_store import CONTEXT, open_context_store
from helpers.conversation_rows import AGENT, CONVERSATION_ROWS, code_call, post
from helpers.lived_context import CONTEXT_COMMANDS
from helpers.stored_context import StoredContext


def operator_call(key: str, *, operator: bool = True) -> MutationCallContext:
    """One request from the Dashboard; without `operator` it names nobody."""

    return MutationCallContext(
        call=BoundaryCallContext(
            principal_id=PrincipalId("operator") if operator else None,
            capabilities=frozenset(),
            source_plane=BoundarySourcePlane.DASHBOARD,
            request_id=RequestId("request"),
            trace_context=BoundaryTraceContext(),
        ),
        idempotency_key=IdempotencyKey(key),
    )


class StoredCards:
    """Commits every Command on its Context, and notes them in `submitted`.

    `context-1` asks the cards; other Contexts are there for the rules they hold.
    """

    def __init__(self, contexts: dict[ContextId, StoredContext]) -> None:
        self.contexts = contexts
        self.submitted: list[tuple[ContextId, Command]] = []
        # The Host stops before it writes this Context, once.
        self.stops_before: ContextId | None = None
        self._coordinator = ContextAdmissionCoordinator()

    @property
    def asking(self) -> StoredContext:
        return self.contexts[CONTEXT]

    def hold(self) -> AbstractAsyncContextManager[None]:
        return self._coordinator.hold()

    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT:
        authorize_operator_call(call)
        return await self.contexts[context_id].store.read(question)

    async def require_context_access_held(self, context_id: ContextId) -> None:
        self._coordinator.require_held()
        now = await self.contexts[context_id].now()
        if now.record.lifecycle is not ContextLifecycle.OPEN:
            raise ContextAccessDenied("Context is closed to writes")

    async def submit(
        self, call_context: MutationCallContext, context_id: ContextId, command: Command
    ) -> AppendReceipt:
        authorize_operator_call(call_context.call)
        if self.stops_before == context_id:
            self.stops_before = None
            raise RuntimeError("The Host stopped")
        receipt = await self.contexts[context_id].submit(command)
        self.submitted.append((context_id, command))
        return receipt

    def command_time(self) -> OccurredAt:
        return OccurredAt(10.0)

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        return await self.contexts[context_id].get_message(message_id)

    async def read_command_receipt(
        self, call: BoundaryCallContext, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        authorize_operator_call(call)
        return await self.contexts[context_id].read_command_receipt(command_id)

    async def asks(
        self,
        name: str,
        request: InteractionRequest,
        *,
        call: OperationId | None = None,
    ) -> MessageId:
        """The Agent posts one card; `call` is the call of code that waits on it."""

        await self.asking.store.run(
            dict(CONTEXT_COMMANDS),
            POST_MESSAGE,
            post(
                name,
                sender=AGENT,
                content=InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=CONTEXT,
                    run_id=None,
                    request=request,
                    in_flight_operation_id=call,
                ),
            ),
            command_id=name,
        )
        return MessageId(name)

    async def call_ends(self, name: str) -> None:
        """The call `calling` opened ends without its effect."""

        ended = code_call(name, "account.read", {}).model_copy(
            update={
                "phase": OperationPhase.SETTLED,
                "outcome": OperationOutcome.CANCELLED,
                "terminal_message_id": MessageId(f"call-{name}:ended"),
                "terminal_at": OccurredAt(2.5),
                "error": SyscallError(
                    category=SyscallErrorCategory.VALIDATION,
                    code=SyscallErrorCode("cancelled"),
                    developer=DeveloperDiagnostic(summary="cancelled"),
                    agent_sentence="cancelled",
                    details={},
                ),
            }
        )
        await self.asking.store.step(lambda tx: tx.put(ended))

    async def aclose(self) -> None:
        for context in self.contexts.values():
            await context.store.log.close()


async def open_cards(
    folder: Path,
    *rows: BaseModel,
    others: dict[ContextId, tuple[BaseModel, ...]] | None = None,
) -> StoredCards:
    """An Agent with its own conversation, whose code `a` made one open call."""

    stated = {
        CONTEXT: (*CONVERSATION_ROWS, code_call("a", "account.read", {}), *rows),
        **(others or {}),
    }
    return StoredCards(
        {
            context_id: StoredContext(
                await open_context_store(
                    folder / f"{context_id}.db", *held, context_id=context_id
                ),
                commands=CONTEXT_COMMANDS,
            )
            for context_id, held in stated.items()
        }
    )
