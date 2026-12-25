"""A connection of running work outlives the code that started the work.

The egress server of the work starts inside the call that starts it. The call
gives its Handle, its code ends or is cancelled, and the work still runs: the
answer to the card its connection raised opens that same connection.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import anyio
import pytest
from anyio.streams.memory import MemoryObjectSendStream
from helpers.actor_deadline import actor_test_deadline
from helpers.context_store import SOURCE
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.execution.syscall_wait import bind_code_end
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.secret_operations import SecretOperationPort
from perdura.infra.runtime.context_call_questions import UNSETTLED, live_call
from perdura.infra.runtime.execution.operation_executor import (
    RunOperationAdmission,
    RunOperationCommands,
    RunOperationContexts,
    RunOperationServices,
    RunOwnedOperationExecutor,
)
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.infra.runtime.sandbox.network_egress_transport import (
    UnixEgressClient,
    UnixEgressServer,
)
from perdura.infra.runtime.sandbox.temp_root import allocate_sandbox_socket_path
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.interaction_commands import (
    RESOLVE_INTERACTION,
    ResolveInteraction,
)
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_definitions import (
    CANCEL_CODE_RUN,
    CancelCodeRun,
    CodeRunCancelRequested,
)
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.rows import MESSAGE, context_record
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    RecordOperation,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]


class _Unused:
    """A seam that a connection of running work never reaches."""

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"Unexpected use of {name}")


class _Host:
    """One stored Context, and who has read which of its commits and waits."""

    def __init__(self, held: LivedContext, waits: MemoryObjectSendStream[int]) -> None:
        self.held = held
        self.commits = 0
        self.waits = waits
        self._changed = anyio.Event()

    def tell(self) -> None:
        self.commits += 1
        self._changed.set()
        self._changed = anyio.Event()

    async def read[AnswerT](
        self, _context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self.held.store.read(question)

    async def now(self, _context_id: ContextId) -> ContextNow:
        return await self.held.store.read(context_now)

    async def preparation_state(self, caller: ContextCaller) -> ContextNow:
        return await self.held.store.read(
            lambda rows: (context_now(rows), live_call(rows, caller, UNSETTLED))[0]
        )

    async def submit(self, _caller: ContextCaller, command: Command) -> AppendReceipt:
        receipt = await self.held.submit(command)
        self.tell()
        return receipt

    async def lineage(self, _context_id: ContextId) -> ContextLineage:
        return ContextLineage(
            nodes=(await self.held.store.read(context_record),),
            sandbox=SandboxMode.WORKSPACE_WRITE,
            approval=ApprovalPolicy.ON_REQUEST,
            network=False,
        )

    def subscribe(self, _context_id: ContextId) -> "_Waiter":
        return _Waiter(self)

    async def after(self, seen: int) -> int:
        while self.commits == seen:
            self.waits.send_nowait(seen)
            await self._changed.wait()
        return self.commits


class _Waiter:
    def __init__(self, host: _Host) -> None:
        self._host = host
        self._seen = host.commits

    async def receive(self) -> LogPosition:
        self._seen = await self._host.after(self._seen)
        return LogPosition(self._seen)

    async def aclose(self) -> None:
        return None


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[LivedContext]:
    held = await open_lived_context(tmp_path / "domain.db")
    try:
        yield held
    finally:
        await held.close()


async def _gives_its_handle(
    context: LivedContext, call: NativeOperationRecord
) -> OperationId:
    """The call is the work: it starts and answers its code with a Handle."""

    at = OccurredAt(context.time + 1.0)
    await context.happens(
        RECORD_OPERATION,
        RecordOperation(
            operation_id=call.operation_id,
            occurred_at=at,
            started=RecordSyscallExecutionStarted(
                operation_id=call.operation_id,
                message_id=MessageId(f"{call.operation_id}:started"),
                occurred_at=at,
                returned_handle=True,
            ),
        ),
    )
    return call.operation_id


async def _starts_other_work(
    context: LivedContext, call: NativeOperationRecord
) -> OperationId:
    """The call starts work that has a record of its own."""

    at = OccurredAt(context.time + 1.0)
    work = OperationId("the-running-work")
    await context.happens(
        RECORD_OPERATION,
        RecordOperation(
            operation_id=call.operation_id,
            occurred_at=at,
            started=RecordSyscallExecutionStarted(
                operation_id=call.operation_id,
                message_id=MessageId(f"{call.operation_id}:started"),
                occurred_at=at,
            ),
        ),
    )
    await context.happens(
        RECORD_OPERATION,
        RecordOperation(
            operation_id=work,
            occurred_at=at,
            request=RecordSyscallRequest(
                operation_id=work,
                context_id=call.context_id,
                run_id=None,
                origin=call.origin,
                request=call.request,
                message_id=MessageId(f"{work}:requested"),
                occurred_at=at,
                deadline_at=None,
                host_handle_source_operation_id=call.operation_id,
            ),
            started=RecordSyscallExecutionStarted(
                operation_id=work,
                message_id=MessageId(f"{work}:started"),
                occurred_at=at,
            ),
        ),
    )
    await context.returns(await context.call(call.operation_id))
    return work


async def _allow(context: LivedContext, work: OperationId) -> None:
    (card,) = (
        message.message_id
        for message in await context.store.read(lambda rows: tuple(rows.all(MESSAGE)))
        if isinstance(message.content, InteractionRequestContent)
        and message.content.in_flight_operation_id == work
    )
    context_id = context.store.context_id
    await context.happens(
        RESOLVE_INTERACTION,
        ResolveInteraction(
            context_id=context_id,
            run_id=None,
            channel_id=operator_channel_id(context_id),
            sender_endpoint_id=dashboard_endpoint_id(context_id),
            request_message_id=card,
            response_message_id=MessageId("answer"),
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.APPROVE
            ),
            policy_message_ids=(MessageId("policy"),),
            secret_bindings=(),
            occurred_at=OccurredAt(context.time),
        ),
    )


def _executor(host: _Host, call: NativeOperationRecord, root: Path):
    context_id = host.held.store.context_id
    return RunOwnedOperationExecutor(
        contexts=cast("RunOperationContexts", host),
        access=cast("RunOperationAdmission", host),
        commands=cast("RunOperationCommands", _Unused()),
        coordinator=ContextAdmissionCoordinator(),
        context_id=context_id,
        operation_id=call.operation_id,
        operation_origin=call.origin,
        instance_root=root,
        clock=lambda: OccurredAt(host.held.time),
        deadline_factory=actor_test_deadline,
        user_timezone="UTC",
        secret_backend=cast("SecretOperationPort", _Unused()),
        services=cast(
            "RunOperationServices",
            SimpleNamespace(
                configurations=None,
                filesystem_projection=_Unused(),
                im_admission=_Unused(),
                interaction_support=_Unused(),
                live_permissions=ContextLivePermissions(context_id, host),
                requester_targets=_Unused(),
            ),
        ),
    )


@pytest.mark.parametrize("starts", [_gives_its_handle, _starts_other_work])
@pytest.mark.parametrize("how", ["cancelled", "ended"])
async def test_a_connection_waits_for_its_card_after_the_code_is_gone(
    context: LivedContext, tmp_path: Path, how: str, starts
) -> None:
    waits, waiting = anyio.create_memory_object_stream[int](100)
    host = _Host(context, waits)
    code = await context.runs("code")
    call = await context.calls(
        code, "shell.spawn", {}, phase=OperationPhase.REQUEST_COMMITTED
    )
    work = await starts(context, call)
    connections: list[bytes] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connections.append(await reader.readexactly(4))
        writer.close()

    origin = await asyncio.start_server(serve, host="127.0.0.1", port=0)
    authority = TaskEgressAuthority(
        admission=_executor(host, call, tmp_path).for_operation(work)
    )
    path = allocate_sandbox_socket_path("perdura-eg")
    server = UnixEgressServer(path=path, authority=authority)
    end = anyio.Event()
    with bind_code_end(end, call.operation_id):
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

    async def waits_on_what_is_stored() -> None:
        async for seen in waiting:
            if seen == host.commits:
                return
        raise AssertionError("The connection ended before a person answered")

    try:
        async with origin, anyio.create_task_group() as running:
            running.start_soon(connect)
            await waits_on_what_is_stored()
            if how == "cancelled":
                await context.happens(
                    CANCEL_CODE_RUN,
                    CancelCodeRun(
                        cancellation=CodeRunCancelRequested(
                            context_id=code.context_id,
                            code_run_id=code.code_run_id,
                            reason="A person stopped it",
                        ),
                        message_id=MessageId("cancelled"),
                        occurred_at=OccurredAt(context.time),
                        source=SOURCE,
                    ),
                )
            else:
                await context.ends(code)
                end.set()
            host.tell()
            await waits_on_what_is_stored()
            assert connections == []
            await _allow(context, work)
            host.tell()
    finally:
        await server.close()
    assert connections == [b"ping"]
