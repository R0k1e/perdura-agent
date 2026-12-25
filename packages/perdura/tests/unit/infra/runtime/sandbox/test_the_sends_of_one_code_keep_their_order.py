"""What one code sends to a Channel is admitted in the order of its calls.

The calls arrive over the sandbox protocol. Each waits for its place, as the
Host does before it prepares one, and is prepared for as long as the case says.
"""

from __future__ import annotations

import asyncio

import anyio
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.execution.sandbox_submission import (
    SandboxSubmission,
    SandboxSubmissionKind,
    SubmissionToken,
)
from perdura.abi.execution.syscall import (
    RecordedSyscallSuccess,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    SyscallResult,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.channel import ChannelOperation
from perdura.infra.runtime.sandbox import process_ipc
from perdura.infra.runtime.sandbox.send_places import (
    SendPlaces,
    bound_send_place,
    channel_of_send,
)
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.primitive.identities import ContextId

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.sandbox"),
]

_SEND = ChannelOperation.SEND.value
_SENDER = ContextId("context-1")


class _Host:
    """A sandbox's peer that prepares each call until the case lets it go."""

    def __init__(self, *codes: str) -> None:
        self._runtime_identity = "runtime-1"
        self._context_id = _SENDER
        self._run_id = None
        self._closing = False
        self._abandoned_waits: dict[str, anyio.Event] = {}
        self._code_run_ends: dict[str, anyio.Event] = {}
        self._code_run_syscalls: dict[str, set[asyncio.Task[None]]] = {}
        self._code_run_send_places = {code: SendPlaces() for code in codes}
        self._code_run_submissions = {
            code: SandboxSubmission(
                kind=SandboxSubmissionKind.CODE_RESOURCE,
                token=SubmissionToken(code),
                ordinal=0,
            )
            for code in codes
        }
        self._syscall_tasks: set[asyncio.Task[None]] = set()
        self.prepared: dict[str, anyio.Event] = {}
        self.refused: set[str] = set()
        self.asks_a_person: set[str] = set()
        self.approved = anyio.Event()
        self.admitted: list[str] = []

    async def project_syscall_reply(
        self, request: SandboxSyscallRequest, reply: SandboxSyscallReply
    ) -> tuple[SandboxSyscallReply, tuple[()]]:
        del request
        return reply, ()

    async def _on_syscall(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
        name = str(request.operation_id)
        place = bound_send_place()
        if place is not None:
            await place.reached()
        await self.prepared[name].wait()
        if name in self.refused:
            raise PermissionError("This send is refused")
        if place is not None and name in self.asks_a_person:
            place.give_up()
            await self.approved.wait()
        self.admitted.append(name)
        return SandboxSyscallReply(
            operation_id=request.operation_id,
            outcome=RecordedSyscallSuccess(result=SyscallResult(value={})),
        )

    def calls(
        self,
        name: str,
        *,
        channel: str = "channel-1",
        code: str = "code-1",
        operation: str = _SEND,
    ) -> None:
        self.prepared[name] = anyio.Event()
        process_ipc.dispatch_message(
            self,
            {
                "type": "syscall_request",
                "operation_id": name,
                "step_id": code,
                "name": operation,
                "arguments": {"channel_id": channel, "text": name},
            },
        )

    async def prepares(self, *names: str) -> None:
        """Finish these preparations one after another."""

        for name in names:
            self.prepared[name].set()
            await anyio.wait_all_tasks_blocked()

    async def admits(self, count: int) -> list[str]:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while len(self.admitted) < count:
                await anyio.lowlevel.checkpoint()
        return self.admitted


@pytest.fixture
def _no_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    async def send(proc: object, message: JsonObject) -> None:
        del proc, message

    monkeypatch.setattr(process_ipc, "send", send)


@pytest.mark.usefixtures("_no_replies")
async def test_sends_prepared_in_reverse_go_in_the_order_of_their_calls() -> None:
    host = _Host("code-1")
    names = [str(number) for number in range(1, 8)]
    for name in names:
        host.calls(name)

    await host.prepares(*reversed(names[1:]))
    assert host.admitted == []
    await host.prepares("1")

    assert await host.admits(7) == names


@pytest.mark.usefixtures("_no_replies")
async def test_a_refused_send_lets_the_later_ones_go() -> None:
    host = _Host("code-1")
    host.refused = {"2"}
    for name in ("1", "2", "3"):
        host.calls(name)

    await host.prepares("2", "3")
    assert host.admitted == []
    await host.prepares("1")

    assert await host.admits(2) == ["1", "3"]


@pytest.mark.usefixtures("_no_replies")
async def test_a_send_that_asks_a_person_does_not_hold_back_the_later_ones() -> None:
    host = _Host("code-1")
    host.asks_a_person = {"1"}
    for name in ("1", "2"):
        host.calls(name)

    await host.prepares("2", "1")
    assert await host.admits(1) == ["2"]
    host.approved.set()

    assert await host.admits(2) == ["2", "1"]


@pytest.mark.usefixtures("_no_replies")
async def test_only_the_sends_of_one_code_to_one_channel_wait_for_each_other() -> None:
    host = _Host("code-1", "code-2")
    host.calls("first")
    host.calls("another channel", channel="channel-2")
    host.calls("another code", code="code-2")
    host.calls("a read", operation=ChannelOperation.MESSAGES.value)
    host.calls("a card", operation=InteractionOperation.CHOOSE_ONE.value)

    others = ["another channel", "another code", "a read"]
    await host.prepares("a card", *others)
    assert await host.admits(3) == others
    await host.prepares("first")

    assert await host.admits(5) == [*others, "first", "a card"]


async def test_each_kind_of_send_names_its_channel() -> None:
    receiver = ContextId("context-2")
    assert channel_of_send(
        ContextHostOperation.SEND.value, {"context_id": receiver}, _SENDER
    ) == parent_context_channel_id(receiver, _SENDER)
    assert {
        channel_of_send(name, {}, _SENDER) for name in ("email.send", "email.reply")
    } == {operator_channel_id(_SENDER)}
    assert channel_of_send(_SEND, {"text": "no channel"}, _SENDER) is None
