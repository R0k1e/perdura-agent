"""A connection of a running command outlives the code that started the command.

The command's egress server starts inside the call that spawns the command. The
call returns, its code ends or is cancelled, and the command still runs: the
answer to the card its connection raised opens that same connection.
"""

import asyncio
from pathlib import Path

import anyio
import pytest
from anyio.streams.memory import MemoryObjectSendStream
from helpers.communication_state import with_messages
from helpers.live_code_run import code_executor, with_operation
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.syscall import CodeRunOperationOrigin, OperationPhase
from perdura.abi.execution.syscall_wait import bind_code_end
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.infra.runtime.sandbox.network_egress_transport import (
    UnixEgressClient,
    UnixEgressServer,
)
from perdura.infra.runtime.sandbox.temp_root import allocate_sandbox_socket_path
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId, LogPosition, MessageId, OperationId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]

_CALL = OperationId("the-call-that-returned")
_COMMAND = OperationId("the-running-command")


class _Waiting:
    """A subscription that says which state its waiter has read before it waits."""

    def __init__(
        self, boundary: "_Boundary", inner, waits: MemoryObjectSendStream[ContextState]
    ) -> None:
        self._boundary = boundary
        self._inner = inner
        self._waits = waits

    async def receive(self) -> LogPosition:
        self._waits.send_nowait(self._boundary.state)
        return await self._inner.receive()

    async def aclose(self) -> None:
        await self._inner.aclose()


class _Boundary(NativeRunOperationBoundary):
    def __init__(self, root: Path, waits: MemoryObjectSendStream[ContextState]) -> None:
        super().__init__(root)
        self._waits = waits

    def subscribe(self, context_id: ContextId):
        return _Waiting(self, super().subscribe(context_id), self._waits)


def _without_its_code(state: ContextState, how: str) -> ContextState:
    queue = state.code_runs
    (claim,) = queue.running
    return state.model_copy(
        update={
            "code_runs": queue.model_copy(
                update={
                    "pending": tuple(
                        item.model_copy(update={"cancel_reason": "A person stopped it"})
                        for item in queue.pending
                    )
                }
                if how == "cancelled"
                else {
                    "pending": (),
                    "running": (),
                    "settled": (
                        CodeRunSettlement(
                            claim=claim, outcome=CodeRunOutcome.SUCCEEDED
                        ),
                    ),
                }
            )
        }
    )


def _allowed(state: ContextState) -> ContextState:
    (card,) = (
        message
        for message in state.communication.all_messages()
        if isinstance(message, PostedCommunicationMessage)
        and isinstance(message.content, InteractionRequestContent)
        and message.content.in_flight_operation_id == _COMMAND
    )
    answer = card.model_copy(
        update={
            "message_id": MessageId("answer"),
            "reply_to": card.message_id,
            "content": InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.APPROVE
                ),
            ),
        }
    )
    return state.model_copy(
        update={
            "communication": with_messages(
                state.communication, (*state.communication.all_messages(), answer)
            )
        }
    )


@pytest.mark.parametrize("how", ["cancelled", "ended"])
async def test_a_connection_waits_for_its_card_after_the_code_is_gone(
    tmp_path: Path, how: str
) -> None:
    waits, waiting = anyio.create_memory_object_stream[ContextState](100)
    boundary = _Boundary(tmp_path, waits)
    boundary.executor("shell.invocation", {}, operation_id=_COMMAND)
    call = code_executor(
        boundary, "shell.spawn", operation_id=_CALL, phase=OperationPhase.EXECUTING
    )
    assert isinstance(call.operation_origin, CodeRunOperationOrigin)
    boundary.state = with_operation(
        boundary.state,
        boundary.state.operations.require(_COMMAND).model_copy(
            update={
                "run_id": None,
                "origin": call.operation_origin,
                "host_handle_source_operation_id": _CALL,
            }
        ),
    )
    run = boundary.state.runs[-1]
    settings = run.configuration.settings.model_copy(update={"network": False})
    boundary.state = boundary.state.with_execution(
        run.model_copy(
            update={
                "configuration": run.configuration.model_copy(
                    update={"settings": settings}
                )
            }
        )
    )
    connections: list[bytes] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connections.append(await reader.readexactly(4))
        writer.close()

    origin = await asyncio.start_server(serve, host="127.0.0.1", port=0)
    authority = TaskEgressAuthority(admission=call.for_operation(_COMMAND))
    path = allocate_sandbox_socket_path("perdura-eg")
    server = UnixEgressServer(path=path, authority=authority)
    end = anyio.Event()
    with bind_code_end(end, _CALL):
        await server.start()

    async def connect() -> None:
        client = UnixEgressClient(socket_path=path, policy=authority.policy)
        destination = NetworkDestinationRequirement(
            host="0.0.0.0", port=origin.sockets[0].getsockname()[1]
        )
        with waits:
            async with client.open_tcp(destination) as stream:
                await stream.send(b"ping")
                await stream.send_eof()
                assert await stream.receive() == b""

    async def waits_on_the_current_state() -> None:
        async for state in waiting:
            if state is boundary.state:
                return
        raise AssertionError("The connection ended before a person answered")

    try:
        async with origin, anyio.create_task_group() as command:
            command.start_soon(connect)
            await waits_on_the_current_state()
            boundary.state = _without_its_code(boundary.state, how)
            if how == "ended":
                end.set()
            await waits_on_the_current_state()
            assert connections == []
            boundary.state = _allowed(boundary.state)
    finally:
        await server.close()
    assert connections == [b"ping"]
