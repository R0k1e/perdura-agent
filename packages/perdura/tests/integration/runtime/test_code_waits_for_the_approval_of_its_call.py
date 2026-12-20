"""A call of code that needs approval waits for it, and sends at most once.

Each test runs real code on a real Host. The chat's person has no rule, so the
first message to them asks. The scripted transport counts what really left.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from helpers.attached_im_chat import (
    AttachedChat,
    attach_chat,
    chat_activation_turns,
    set_rules,
)
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    scripted_inference,
)
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import IdempotencyKey, PublicContextControlRequest
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_FROM_CODE = "Written by code"
_SAME_PROCESS = "import os\nos.getpid() == first_pid"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the canonical Channel id is quoted into a fixed messaging program; no process or installer is generated.",
)
def _send(channel_id: str, *, bound: str = "") -> str:
    """Send one message and name how the call ended."""

    call = "await chat.send('Written by code')"
    return (
        "import asyncio, os\n"
        "first_pid = os.getpid()\n"
        f"chat = me.get({channel_id!r})\n"
        "try:\n"
        + (
            f"    {call}\n"
            if not bound
            else f"    async with asyncio.timeout({bound}):\n        {call}\n"
        )
        + "    ended = 'sent'\n"
        "except TimeoutError:\n"
        "    ended = 'stopped waiting'\n"
        "except (OperationFailed, PermissionError):\n"
        "    ended = 'refused'\n"
        "ended"
    )


def _cards(state: ContextState) -> tuple[PostedCommunicationMessage, ...]:
    return tuple(
        message
        for message in state.communication.messages
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
        and message.content.request.waits_for_decision
    )


def _waiting(state: ContextState):
    """The unsettled sends of code that asked for their approval."""

    return tuple(
        operation
        for operation in state.current_operations.operations
        if operation.request.name == ChannelOperation.SEND.value
        and operation.run_id is None
        and operation.phase is OperationPhase.REQUEST_COMMITTED
        and operation.authorization is not None
    )


def _send_outcomes(settled: CodeRunSettlement) -> tuple[OperationOutcome | None, ...]:
    return tuple(
        operation.outcome
        for operation in settled.operations
        if operation.name == ChannelOperation.SEND.value
    )


@dataclass(frozen=True)
class _Chat:
    """One workspace whose code may use the account but must ask for the person."""

    host: LaneHost
    inference: QueuedInferenceServer
    transport: ScriptedFeishuTransport
    chat: AttachedChat
    delivered: int

    def sent(self) -> int:
        return sum(
            _FROM_CODE in str(content)
            for _, content in self.transport.messages[self.delivered :]
        )

    async def ask(self, marker: str, code: str) -> None:
        self.inference.answer_when(marker, execute_python_turn("Run it.", code))
        await post_directed_message(self.host, self.chat.context_id, marker)

    async def wait(self, predicate, what: str) -> ContextState:
        return await wait_for_context_state(
            host_server_state(self.host.app),
            context_id=self.chat.context_id,
            predicate=predicate,
            what=what,
        )

    async def asked(self, count: int = 1) -> PostedCommunicationMessage:
        state = await self.wait(
            lambda current: len(_cards(current)) >= count and bool(_waiting(current)),
            "the code's call to wait for its card",
        )
        return _cards(state)[count - 1]

    async def settled(self, count: int) -> CodeRunSettlement:
        state = await self.wait(
            lambda current: len(current.code_runs.settled) >= count
            and not current.code_runs.pending
            and all(run.phase in SETTLED_RUN_PHASES for run in current.runs),
            f"CodeRun {count} and its request to end",
        )
        return state.code_runs.settled[count - 1]

    async def answer(
        self, card: PostedCommunicationMessage, decision: str
    ) -> tuple[int, str]:
        answered = await self.host.http.post(
            f"/api/v1/contexts/{self.chat.context_id}/channels/messages/respond",
            json={
                "channel_id": str(card.channel_id),
                "reply_to_message_id": str(card.message_id),
                "response": {"intent": "approval", "decision": decision},
            },
            headers=headers(f"answer-{card.message_id}", f"answer-{card.message_id}"),
        )
        return answered.status_code, answered.text

    async def decide(self, card: PostedCommunicationMessage, decision: str) -> None:
        status, text = await self.answer(card, decision)
        assert status == 200, text

    async def expect_no_run_for_the_answer(
        self, card: PostedCommunicationMessage
    ) -> None:
        """The call reads its answer; it does not ask the model anything."""

        state = await self.wait(lambda _: True, "the answered card")
        answers = {
            message.message_id
            for message in state.communication.messages
            if message.reply_to == card.message_id
        }
        assert len(answers) == 1
        origins = (run.invocation.communication_origin for run in state.runs)
        assert not any(
            origin is not None and origin.message_id in answers for origin in origins
        )

    async def cancel(self) -> None:
        state = await self.wait(lambda _: True, "the current control revision")
        cancelled = await self.host.sdk.contexts.cancel(
            SdkContextId(self.chat.context_id),
            PublicContextControlRequest(
                expected_revision=state.record.control_revision
            ),
            idempotency_key=IdempotencyKey("stop-this-code"),
        )
        assert isinstance(cancelled, Success), cancelled

    async def revise_goal(self, instructions: str) -> None:
        path = f"/ui-api/v1/contexts/{self.chat.context_id}"
        current = await self.host.http.get(path)
        assert current.status_code == 200, current.text
        changed = await self.host.http.patch(
            path,
            json={
                "expected_revision": current.json()["revision"],
                "instructions": instructions,
            },
            headers={"Idempotency-Key": "revise-the-goal"},
        )
        assert changed.status_code == 200, changed.text

    async def arrived(self, count: int) -> None:
        await self.wait(
            lambda _: self.sent() >= count, f"the chat to receive {count} messages"
        )


@dataclass(frozen=True)
class _Store:
    """The attached chat on disk, opened by one Host after another."""

    root: Path
    inference: QueuedInferenceServer
    transport: ScriptedFeishuTransport
    chat: AttachedChat

    @asynccontextmanager
    async def opened(self, *, first: bool = True) -> AsyncIterator[_Chat]:
        async with open_lane_host(self.root) as host:
            try:
                opened = _Chat(
                    host,
                    self.inference,
                    self.transport,
                    self.chat,
                    len(self.transport.messages),
                )
                if first:
                    # A closed workspace has no rules to change; a message opens it.
                    await post_directed_message(
                        host, self.chat.context_id, "Open again"
                    )
                    await set_rules(
                        host,
                        self.chat.context_id,
                        {self.chat.account: "read_write"},
                        key="ask-for-the-person",
                    )
                    opened = replace(opened, delivered=len(self.transport.messages))
                yield opened
            finally:
                self.transport.close()


@asynccontextmanager
async def _store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Store]:
    root = tmp_path / "instance"
    transport = ScriptedFeishuTransport(monkeypatch)
    async with scripted_inference(
        root, monkeypatch, chat_activation_turns(transport.chat_id)
    ) as inference:
        async with open_lane_host(root) as host:
            try:
                chat = await attach_chat(host, inference, transport)
            finally:
                inference.release_first_response()
                transport.close()
        monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
        inference.load(["Noted."] * 8)
        yield _Store(root, inference, transport, chat)


@asynccontextmanager
async def _chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Chat]:
    async with _store(tmp_path, monkeypatch) as store, store.opened() as chat:
        yield chat


@pytest.mark.parametrize("decision", ["approve", "for_task"])
async def test_an_allowed_call_sends_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        await chat.ask("send-it", _send(chat.chat.channel_id))
        card = await chat.asked()
        assert chat.sent() == 0
        await chat.decide(card, decision)
        ended = await chat.settled(1)
        assert ended.value_excerpt == "'sent'", ended.traceback
        await chat.expect_no_run_for_the_answer(card)
        await chat.arrived(1)
        await chat.ask("send-again", _send(chat.chat.channel_id))
        again = await chat.settled(2)
        assert again.value_excerpt == "'sent'", again.traceback
        await chat.arrived(2)
        assert chat.sent() == 2
        state = await chat.wait(lambda _: True, "the answered card")
        assert len(_cards(state)) == 1


async def test_a_denied_call_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        await chat.ask("send-it", _send(chat.chat.channel_id))
        card = await chat.asked()
        await chat.decide(card, "deny")
        ended = await chat.settled(1)
        await chat.expect_no_run_for_the_answer(card)
        assert ended.value_excerpt == "'refused'", ended.traceback
        assert chat.sent() == 0


async def test_withdrawing_the_account_ends_the_wait_for_the_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        await chat.ask("send-it", _send(chat.chat.channel_id))
        card = await chat.asked()
        await set_rules(
            chat.host,
            chat.chat.context_id,
            {chat.chat.account: "none"},
            key="withdraw-the-account",
        )
        ended = await chat.settled(1)
        assert _send_outcomes(ended) == (OperationOutcome.CANCELLED,)
        assert (await chat.answer(card, "approve"))[0] == 409
        assert chat.sent() == 0


async def test_a_new_goal_ends_the_wait_for_the_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        await chat.ask("send-it", _send(chat.chat.channel_id))
        card = await chat.asked()
        await chat.revise_goal("Do something else.")
        ended = await chat.settled(1)
        assert OperationOutcome.SUCCEEDED not in _send_outcomes(ended)
        assert (await chat.answer(card, "approve"))[0] == 409
        assert chat.sent() == 0


async def test_the_person_who_asked_in_the_chat_is_asked_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        chat.inference.answer_when(
            "send-it",
            execute_python_turn("Run it.", _send(chat.chat.channel_id)),
        )
        # An inference that answers two people names no single requester.
        await chat.wait(
            lambda state: all(run.phase in SETTLED_RUN_PHASES for run in state.runs)
            and all(
                item.assigned_run_id is not None or item.claimed_by is not None
                for item in state.conversation_inputs
            ),
            "the operator's own message to be answered",
        )
        await chat.transport.message("ask-from-the-chat", "send-it")
        card = await chat.asked()
        assert card.channel_id == chat.chat.channel_id
        await chat.decide(card, "approve")
        ended = await chat.settled(1)
        assert ended.value_excerpt == "'sent'", ended.traceback
        await chat.arrived(1)


async def test_cancelling_waiting_code_ends_its_call_and_keeps_its_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        await chat.ask("note-the-process", "import os\nfirst_pid = os.getpid()")
        assert (await chat.settled(1)).outcome is CodeRunOutcome.SUCCEEDED
        await chat.ask("send-it", f"chat = me.get({chat.chat.channel_id!r})\n" + _WAIT)
        card = await chat.asked()
        await chat.cancel()
        stopped = await chat.settled(2)
        assert stopped.outcome is CodeRunOutcome.CANCELLED
        assert _send_outcomes(stopped) == (OperationOutcome.CANCELLED,)
        assert (await chat.answer(card, "approve"))[0] == 409
        await chat.ask("look-again", _SAME_PROCESS)
        same = await chat.settled(3)
        assert same.value_excerpt == "True", same.traceback
        assert chat.sent() == 0


_WAIT = "await chat.send('Written by code')"


async def test_a_call_still_sends_when_only_its_await_was_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        await chat.ask(
            "send-it",
            f"go_on = []\n{_send(chat.chat.channel_id, bound='1')}\n"
            "await me.dashboard.send(ended)\n"
            # The code lives on until the test has seen the message leave.
            "while not go_on:\n    await asyncio.sleep(0.05)\n"
            "ended",
        )
        card = await chat.asked()
        await chat.wait(
            lambda state: any(
                getattr(message.content, "text", None) == "stopped waiting"
                for message in state.communication.messages
            ),
            "the code to go on without the call",
        )
        await chat.decide(card, "approve")
        await chat.arrived(1)
        await chat.ask("go-on", "go_on.append(True)")
        ended = await chat.settled(2)
        assert ended.outcome is CodeRunOutcome.SUCCEEDED, ended.traceback
        assert chat.sent() == 1


async def test_a_host_stop_ends_the_waiting_call_without_sending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _store(tmp_path, monkeypatch) as store:
        async with store.opened() as chat:
            await chat.ask("send-it", _send(chat.chat.channel_id))
            card = await chat.asked()
        async with store.opened(first=False) as reopened:
            ended = await reopened.settled(1)
            assert ended.outcome is CodeRunOutcome.INTERRUPTED
            assert _send_outcomes(ended) == (OperationOutcome.CANCELLED,)
            assert (await reopened.answer(card, "approve"))[0] == 409
            await reopened.ask("look-again", "'still here'")
            assert (await reopened.settled(2)).value_excerpt == "'still here'"
            assert reopened.sent() == 0


async def test_two_waiting_calls_share_one_card_and_each_sends_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        await chat.ask("send-it", _send(chat.chat.channel_id))
        card = await chat.asked()
        await chat.ask("send-another", _send(chat.chat.channel_id))
        state = await chat.wait(
            lambda current: len(_waiting(current)) == 2,
            "both calls to wait",
        )
        assert len(_cards(state)) == 1
        await chat.decide(card, "approve")
        await chat.settled(2)
        await chat.arrived(2)
        assert chat.sent() == 2
