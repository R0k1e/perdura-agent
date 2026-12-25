"""A call of code that needs approval waits for it, and sends at most once.

The end of the code ends only its waiting: the call and its card stay open, and
a later approval continues that same call. Each test runs real code on a real
Host. The chat's person has no rule, so the first message to them asks. The
scripted transport counts what really left.
"""

import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path

import anyio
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
from helpers.marked_process import IS_THE_MARKED_PROCESS, MARK_THIS_PROCESS
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from helpers.streaming_origin import StreamingOrigin
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.syscall import (
    OperationAuthorizationState,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    SyscallErrorCategory,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import ObjectPermissionRule
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.code_run_definitions import (
    CANCEL_CODE_RUN,
    CancelCodeRun,
    CodeRunCancelRequested,
)
from perdura.kernel.context.code_run_state import (
    CodeRunOutcome,
    CodeRunSettlement,
    InferenceAdmission,
    InferencePhase,
)
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import (
    IdempotencyKey,
    PublicContextControlRequest,
    PublicWorkspaceArchiveRequest,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_FROM_CODE = "Written by code"
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test"),
)
# The code that attached the chat ran first.
_ATTACHING = 1


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the canonical Channel id and a fixture file name are quoted into a fixed messaging program; no process or installer is generated.",
)
def _send(channel_id: str, *, bound: str = "", options: str = "") -> str:
    """Send one message and name how the call ended."""

    call = f"await chat.send('Written by code'{options})"
    return (
        f"import asyncio\n{MARK_THIS_PROCESS}"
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


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program interpolates a repr-quoted local fixture URL and starts one download.",
)
def _start_download(url: str) -> str:
    """Leave one download running."""

    return f"download = web.download({url!r})\nawait download.state()\n"


async def _set_sandbox(host: LaneHost, mode: str) -> None:
    changed = await host.http.patch(
        "/ui-api/v1/settings/instance",
        json={"execution": {"sandbox": mode, "approval": "on-request"}},
        headers={"Idempotency-Key": f"sandbox-{mode}"},
    )
    assert changed.status_code == 200, changed.text


def _cards(state: ContextState) -> tuple[PostedCommunicationMessage, ...]:
    return tuple(
        message
        for message in state.communication.all_messages()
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


def _reads(inference: InferenceAdmission, message_id: MessageId) -> bool:
    """Whether an Inference took this message as its input."""

    return message_id in (
        inference.origin.input_message_id,
        *inference.additional_input_ids,
    )


def _send_outcomes(settled: CodeRunSettlement) -> tuple[OperationOutcome | None, ...]:
    return tuple(
        operation.outcome
        for operation in settled.operations
        if operation.name == ChannelOperation.SEND.value
    )


def _send_call(state: ContextState) -> OperationRecord:
    """The one send the code of this Context asked for."""

    (operation,) = (
        item
        for item in state.operations.operations
        if item.request.name == ChannelOperation.SEND.value and item.run_id is None
    )
    return operation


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

    async def opens(self) -> None:
        """Have a Host that just started load the Context, as any reader does."""

        runtime = host_server_state(self.host.app).services.runtime
        await runtime.contexts.current(ContextId(self.chat.context_id))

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
            lambda current: len(current.code_runs.settled) >= _ATTACHING + count
            and not current.code_runs.pending
            and all(
                fact.phase in SETTLED_RUN_PHASES
                for fact in inference_read_facts(current)
            ),
            f"CodeRun {count} and its request to end",
        )
        return state.code_runs.settled[_ATTACHING + count - 1]

    async def answer(
        self,
        card: PostedCommunicationMessage,
        decision: str,
        *,
        termination: str | None = None,
        attempt: str = "answer",
    ) -> tuple[int, str]:
        answered = await self.host.http.post(
            f"/api/v1/contexts/{self.chat.context_id}/channels/messages/respond",
            json={
                "channel_id": str(card.channel_id),
                "reply_to_message_id": str(card.message_id),
                "response": {
                    "intent": "approval",
                    "decision": decision,
                    **({} if termination is None else {"termination": termination}),
                },
            },
            headers=headers(
                f"{attempt}-{card.message_id}", f"{attempt}-{card.message_id}"
            ),
        )
        return answered.status_code, answered.text

    async def decide(
        self,
        card: PostedCommunicationMessage,
        decision: str,
        *,
        termination: str | None = None,
    ) -> None:
        status, text = await self.answer(card, decision, termination=termination)
        assert status == 200, text

    async def card_state(self, card: PostedCommunicationMessage) -> str:
        """The state the Dashboard shows this card in."""

        shown = await self.host.http.get(
            f"/ui-api/v1/contexts/{self.chat.context_id}/channels/"
            f"{card.channel_id}/messages"
        )
        assert shown.status_code == 200, shown.text
        (message,) = (
            item
            for item in shown.json()["messages"]
            if item["message_id"] == str(card.message_id)
        )
        return message["data"]["lifecycle"]["state"]

    async def card_shown(self, card: PostedCommunicationMessage, state: str) -> None:
        """Wait until the Dashboard shows this card in `state`."""

        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while await self.card_state(card) != state:
                await anyio.sleep(0.05)

    async def call_ended(self) -> OperationRecord:
        """The send once it settled and the model was told of it."""

        runtime = host_server_state(self.host.app).services.runtime
        # A Host that just started opens the Context here.
        await runtime.contexts.snapshot(ContextId(self.chat.context_id))
        await self.wait(
            # An unsettled call is current state, which a Context that has
            # dropped its history holds as well.
            lambda current: all(
                operation.phase is OperationPhase.SETTLED
                for operation in current.current_operations.operations
                if operation.request.name == ChannelOperation.SEND.value
                and operation.run_id is None
            )
            and all(
                fact.phase in SETTLED_RUN_PHASES
                for fact in inference_read_facts(current)
            ),
            "the code's call to end",
        )
        call = _send_call(
            await runtime.contexts.snapshot(ContextId(self.chat.context_id))
        )
        assert call.phase is OperationPhase.SETTLED
        return call

    async def expect_the_model_was_told(self, call: OperationRecord) -> None:
        """One inference reads the end of a call whose code had ended before."""

        state = await self.wait(
            lambda current: any(
                _reads(item, call.terminal_message_id)
                and item.lifecycle is not None
                and item.lifecycle.phase is not InferencePhase.QUEUED
                for item in current.code_runs.admissions
            ),
            "an inference to read how the call ended",
        )
        assert (
            sum(
                _reads(item, call.terminal_message_id)
                for item in state.code_runs.admissions
            )
            == 1
        )
        told = [
            payload
            for payload in map(json.dumps, self.inference.received_payloads)
            if str(call.terminal_message_id) in payload and "code_ended" in payload
        ]
        assert told

    async def expect_the_model_read(self, sentence: str) -> None:
        """A request to the model holds this sentence, whatever carried it."""

        await self.wait(
            lambda _: any(
                sentence in json.dumps(payload)
                for payload in self.inference.received_payloads
            ),
            "the model to read the reason",
        )

    async def cancel_code(self) -> None:
        """Cancel the running CodeRun and nothing else of its Context."""

        runtime = host_server_state(self.host.app).services.runtime
        context = ContextId(self.chat.context_id)
        state = await runtime.contexts.current(context)
        (claim,) = state.code_runs.running
        command_id = CommandId(f"cancel-{claim.code_run_id}")
        await runtime.contexts.submit(
            context,
            Command(
                command_id=command_id,
                name=CANCEL_CODE_RUN,
                data=CancelCodeRun(
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=OccurredAt(time.time()),
                    source=_SOURCE,
                    cancellation=CodeRunCancelRequested(
                        code_run_id=claim.code_run_id,
                        context_id=context,
                        reason="This code is no longer needed",
                    ),
                ),
            ),
            deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
        )

    async def control(self, action: str) -> None:
        state = await self.wait(lambda _: True, "the current control revision")
        controlled = await getattr(self.host.sdk.contexts, action)(
            SdkContextId(self.chat.context_id),
            PublicContextControlRequest(
                expected_revision=state.record.control_revision
            ),
            idempotency_key=IdempotencyKey(f"{action}-this-agent"),
        )
        assert isinstance(controlled, Success), controlled

    async def expect_no_run_for_the_answer(
        self, card: PostedCommunicationMessage
    ) -> None:
        """The call reads its answer; it does not ask the model anything."""

        state = await self.wait(lambda _: True, "the answered card")
        answers = {
            message.message_id
            for message in state.communication.all_messages()
            if message.reply_to == card.message_id
        }
        assert len(answers) == 1
        origins = (item.communication_origin for item in state.code_runs.admissions)
        assert not any(
            origin is not None and origin.message_id in answers for origin in origins
        )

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
                    # The person returns to the workspace before changing its rules.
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
        inference.load(["Noted."] * 8)
        yield _Store(root, inference, transport, chat)


@asynccontextmanager
async def _chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Chat]:
    async with _store(tmp_path, monkeypatch) as store, store.opened() as chat:
        yield chat


def _rules_of_answers(state: ContextState) -> tuple[ObjectPermissionRule, ...]:
    return tuple(
        rule
        for rule in state.record.declarations.permissions.rules
        if rule.approval_message_id is not None
    )


async def test_allow_once_admits_one_call_and_stores_no_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        await chat.ask("send-it", _send(chat.chat.channel_id))
        card = await chat.asked()
        assert chat.sent() == 0
        await chat.decide(card, "approve")
        ended = await chat.settled(1)
        assert ended.value_excerpt == "'sent'", ended.traceback
        await chat.expect_no_run_for_the_answer(card)
        await chat.arrived(1)
        await chat.ask("send-again", _send(chat.chat.channel_id))
        second = await chat.asked(2)
        await chat.decide(second, "deny")
        again = await chat.settled(2)
        assert again.value_excerpt == "'refused'", again.traceback
        assert chat.sent() == 1
        state = await chat.wait(lambda _: True, "the answered cards")
        assert _rules_of_answers(state) == ()


async def test_an_answer_for_the_workspace_admits_its_later_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        await chat.ask("send-it", _send(chat.chat.channel_id))
        await chat.decide(await chat.asked(), "for_task")
        await chat.settled(1)
        await chat.ask("send-again", _send(chat.chat.channel_id))
        again = await chat.settled(2)
        assert again.value_excerpt == "'sent'", again.traceback
        await chat.arrived(2)
        assert chat.sent() == 2
        state = await chat.wait(lambda _: True, "the answered card")
        assert len(_cards(state)) == 1
        assert len(_rules_of_answers(state)) == 1


async def test_an_approval_code_asked_for_itself_admits_its_next_call_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        needed = {
            "object": chat.chat.counterpart.model_dump(mode="json"),
            "level": "read_write",
        }
        asked = [{"requirements": [needed], "reason": "Write to this person"}]
        await chat.ask(
            "ask-then-send",
            f"answer = await me.dashboard.request_approval({asked!r})\n"
            + _send(chat.chat.channel_id)
            + "\n"
            + _send(chat.chat.channel_id),
        )
        state = await chat.wait(
            lambda current: any(
                isinstance(message.content, InteractionRequestContent)
                for message in current.communication.all_messages()
            ),
            "the code's own question",
        )
        (question,) = (
            message
            for message in state.communication.all_messages()
            if isinstance(message.content, InteractionRequestContent)
        )
        await chat.decide(question, "approve")
        second = await chat.wait(
            lambda current: any(
                call.authorization.state is OperationAuthorizationState.AWAITING
                for call in _waiting(current)
            ),
            "the second send to ask for itself",
        )
        await chat.arrived(1)
        (call,) = _waiting(second)
        assert call.authorization is not None
        (card_id,) = call.authorization.request_message_ids
        assert card_id != question.message_id
        await chat.decide(second.communication.posted_message(card_id), "deny")
        ended = await chat.settled(1)
        assert ended.value_excerpt == "'refused'", ended.traceback
        assert chat.sent() == 1
        state = await chat.wait(lambda _: True, "the answered cards")
        assert _rules_of_answers(state) == ()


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


_WITHDRAWN = {"live": False, "ended": True}


@pytest.mark.parametrize("code_ended", _WITHDRAWN.values(), ids=_WITHDRAWN)
async def test_an_approval_does_not_restore_a_withdrawn_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code_ended: bool
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        await chat.ask(
            "send-it",
            _send(chat.chat.channel_id, bound="1" if code_ended else ""),
        )
        card = await chat.asked()
        if code_ended:
            await chat.settled(1)
        # The card reaches the chat before the account is withdrawn.
        await chat.card_shown(card, "awaiting_response")
        await set_rules(
            chat.host,
            chat.chat.context_id,
            {chat.chat.account: "none"},
            key="withdraw-the-account",
        )
        assert await chat.card_state(card) == "awaiting_response"
        await chat.decide(card, "approve")
        call = await chat.call_ended()
        assert call.outcome is OperationOutcome.FAILED
        assert call.error is not None
        assert call.error.category is SyscallErrorCategory.POLICY
        if code_ended:
            await chat.expect_the_model_was_told(call)
        else:
            # The Host refuses the call; the code goes on and reads why.
            ended = await chat.settled(1)
            assert ended.value_excerpt == "'refused'", ended.traceback
        assert await chat.card_state(card) == "answered"
        state = await chat.wait(lambda _: True, "the cards")
        assert len(_cards(state)) == 1
        assert chat.sent() == 0


@pytest.mark.parametrize(
    ("before", "after", "name", "bound"),
    [
        ("full-access", "workspace-write", ".aws/credentials", ""),
        ("full-access", "workspace-write", ".aws/credentials", "1"),
        ("workspace-write", "full-access", "bill.txt", ""),
    ],
    ids=["narrowed", "narrowed-after-the-code", "widened"],
)
async def test_an_approved_send_reads_its_file_under_the_sandbox_of_that_moment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    before: str,
    after: str,
    name: str,
    bound: str,
) -> None:
    file = tmp_path / "home" / name
    file.parent.mkdir(parents=True)
    file.write_text("synthetic")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    async with _chat(tmp_path, monkeypatch) as chat:
        await _set_sandbox(chat.host, before)
        await chat.ask(
            "send-it",
            _send(
                chat.chat.channel_id, bound=bound, options=f", files=[{str(file)!r}]"
            ),
        )
        card = await chat.asked()
        if bound:
            # The code stops waiting and ends; its call still waits.
            await chat.settled(1)
        await _set_sandbox(chat.host, after)
        await chat.decide(card, "approve")
        call = await chat.call_ended()
        if after == "full-access":
            assert call.outcome is OperationOutcome.SUCCEEDED, call.model_dump_json()
            await chat.arrived(1)
        else:
            assert call.outcome is OperationOutcome.FAILED, call.model_dump_json()
            assert call.error is not None
            assert call.error.category is SyscallErrorCategory.POLICY, (
                call.error.model_dump_json()
            )
            assert name in call.error.agent_sentence
            # The person reads the same reason at the call in the Dashboard, and
            # the Agent is told although the narrower sandbox ended its code.
            ended = await chat.settled(1)
            shown = await chat.host.http.get(
                f"/ui-api/v1/contexts/{chat.chat.context_id}/code-runs/"
                f"{ended.claim.code_run_id}"
            )
            assert shown.status_code == 200, shown.text
            [reason] = [
                operation["error_summary"]
                for operation in shown.json()["code_run"]["operations"]
                if operation["outcome"] == "failed"
            ]
            assert call.error.agent_sentence in reason
            await chat.expect_the_model_read(call.error.agent_sentence)
        assert await chat.card_state(card) == "answered"
        assert (await chat.answer(card, "approve", attempt="again"))[0] == 409
        state = await chat.wait(lambda _: True, "the cards")
        assert len(_cards(state)) == 1
        assert _waiting(state) == ()
        assert chat.sent() == (1 if after == "full-access" else 0)


async def _refused_for_the_account(chat: _Chat, cards: int, code_runs: int) -> None:
    """The next send is blocked: a card may name the account, and nothing leaves."""

    state = await chat.wait(
        lambda current: (
            len(_cards(current)) > cards
            or len(current.code_runs.settled) >= _ATTACHING + code_runs
        ),
        "the send to meet the blocked account",
    )
    if len(_cards(state)) > cards:
        card = _cards(state)[-1]
        assert isinstance(card.content, InteractionRequestContent)
        assert isinstance(card.content.request, ApprovalRequest)
        assert {block.object for block in card.content.request.blocks} == {
            chat.chat.account
        }
        await chat.decide(card, "deny")
    ended = await chat.settled(code_runs)
    assert ended.value_excerpt == "'refused'", ended.traceback


async def test_a_blocked_account_refuses_running_code_and_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _store(tmp_path, monkeypatch) as store:
        async with store.opened() as chat:
            send = _send(chat.chat.channel_id)
            await chat.ask(
                "send-twice",
                f"go_on = []\n{send}\nassert ended == 'sent'\n"
                "while not go_on:\n    await asyncio.sleep(0.05)\n" + send,
            )
            await chat.decide(await chat.asked(), "always")
            await chat.arrived(1)
            await set_rules(
                chat.host,
                chat.chat.context_id,
                {chat.chat.account: "none", chat.chat.counterpart: "read_write"},
                key="block-the-account",
            )
            await chat.ask("go-on", "go_on.append(True)")
            await _refused_for_the_account(chat, cards=1, code_runs=2)
            assert chat.sent() == 1
        async with store.opened(first=False) as reopened:
            await reopened.opens()
            seen = len(_cards(await reopened.wait(lambda _: True, "the cards")))
            await reopened.ask("send-after-restart", send)
            await _refused_for_the_account(reopened, cards=seen, code_runs=3)
            assert reopened.sent() == 0


async def test_a_new_goal_ends_the_wait_for_the_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        await chat.ask("send-it", _send(chat.chat.channel_id))
        card = await chat.asked()
        await chat.revise_goal("Do something else.")
        await chat.settled(1)
        call = await chat.call_ended()
        assert call.outcome is not OperationOutcome.SUCCEEDED
        assert await chat.card_state(card) == "unanswerable"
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
            lambda state: all(
                fact.phase in SETTLED_RUN_PHASES for fact in inference_read_facts(state)
            )
            and all(item.claimed_by is not None for item in state.inbox.all_entries()),
            "the operator's own message to be answered",
        )
        await chat.transport.message("ask-from-the-chat", "send-it")
        card = await chat.asked()
        assert card.channel_id == chat.chat.channel_id
        await chat.decide(card, "approve")
        ended = await chat.settled(1)
        assert ended.value_excerpt == "'sent'", ended.traceback
        await chat.arrived(1)


async def _end_the_code(chat: _Chat, how: str) -> PostedCommunicationMessage:
    """Let the code end while its call waits, and return the card it waits on."""

    ending = {"finished": "", "failed": "\nraise ValueError('not now')"}.get(how)
    await chat.ask(
        "send-it",
        _send(chat.chat.channel_id)
        if ending is None
        else _send(chat.chat.channel_id, bound="1") + ending,
    )
    card = await chat.asked()
    if how == "cancelled":
        await chat.cancel_code()
    ended = await chat.settled(1)
    assert (
        ended.outcome
        is {
            "cancelled": CodeRunOutcome.CANCELLED,
            "failed": CodeRunOutcome.FAILED,
            "finished": CodeRunOutcome.SUCCEEDED,
        }[how]
    ), ended.traceback
    # The code is over; its call is not.
    state = await chat.wait(lambda _: True, "the call the code left")
    assert _send_outcomes(ended) == (None,), str(_send_call(state))
    assert await chat.card_state(card) == "awaiting_response"
    return card


@pytest.mark.parametrize("how", ["cancelled", "failed", "finished"])
async def test_an_approval_continues_the_call_of_code_that_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        card = await _end_the_code(chat, how)
        await chat.ask("look-again", IS_THE_MARKED_PROCESS)
        same = await chat.settled(2)
        assert same.value_excerpt == "True", same.traceback
        assert chat.sent() == 0
        await chat.decide(card, "approve")
        call = await chat.call_ended()
        assert call.outcome is OperationOutcome.SUCCEEDED, call.error
        await chat.arrived(1)
        await chat.expect_the_model_was_told(call)
        await chat.expect_no_run_for_the_answer(card)
        assert await chat.card_state(card) == "answered"
        state = await chat.wait(lambda _: True, "the code that ran")
        # The model was told; it was not asked to run the code again.
        assert len(state.code_runs.settled) == _ATTACHING + 2
        assert chat.sent() == 1


@pytest.mark.parametrize("termination", [None, "cancel", "keep_blocked"])
async def test_a_refusal_ends_the_call_of_code_that_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, termination: str | None
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        card = await _end_the_code(chat, "cancelled")
        await chat.decide(card, "deny", termination=termination)
        call = await chat.call_ended()
        assert call.outcome is (
            OperationOutcome.CANCELLED
            if termination == "cancel"
            else OperationOutcome.FAILED
        )
        await chat.expect_the_model_was_told(call)
        assert await chat.card_state(card) == "answered"
        assert chat.sent() == 0


@pytest.mark.parametrize("action", ["cancel", "pause"])
@pytest.mark.parametrize("code_ended", [False, True], ids=["live", "ended"])
async def test_a_stopped_agent_does_not_continue_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str, code_ended: bool
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        if code_ended:
            card = await _end_the_code(chat, "finished")
        else:
            await chat.ask("send-it", _send(chat.chat.channel_id))
            card = await chat.asked()
        await chat.control(action)
        call = await chat.call_ended()
        assert call.outcome is not OperationOutcome.SUCCEEDED
        assert await chat.card_state(card) == "unanswerable"
        assert (await chat.answer(card, "approve"))[0] == 409
        assert chat.sent() == 0


@pytest.mark.parametrize("code_ended", [False, True], ids=["live", "ended"])
async def test_a_closed_workspace_does_not_continue_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code_ended: bool
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        if code_ended:
            card = await _end_the_code(chat, "finished")
        else:
            await chat.ask("send-it", _send(chat.chat.channel_id))
            card = await chat.asked()
        current = await chat.wait(lambda _: True, "the current revision")
        archived = await chat.host.sdk.workspaces.archive(
            SdkContextId(chat.chat.context_id),
            PublicWorkspaceArchiveRequest(expected_revision=current.record.revision),
            wait_for_archived=True,
            idempotency_key=IdempotencyKey("archive-this-workspace"),
        )
        assert isinstance(archived, Success), archived
        state = await chat.wait(
            lambda current: current.record.lifecycle is ContextLifecycle.CLOSED,
            "the workspace to close",
        )
        assert _send_call(state).outcome in {
            OperationOutcome.CANCELLED,
            OperationOutcome.FAILED,
        }
        assert (await chat.answer(card, "approve"))[0] >= 400
        assert chat.sent() == 0


async def test_an_approval_does_not_send_what_rests_on_a_changed_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        await chat.ask(
            "send-it",
            "from pathlib import Path\nbill = Path('bill.txt')\n"
            "bill.write_text('total 100')\nbill.read_text()\n"
            + _send(
                chat.chat.channel_id,
                bound="1",
                options=", files=['bill.txt'], based_on=['bill.txt']",
            ),
        )
        card = await chat.asked()
        await chat.settled(1)
        await chat.ask("correct-it", "bill.write_text('total 150')\nNone")
        await chat.settled(2)
        await chat.decide(card, "approve")
        call = await chat.call_ended()
        assert call.outcome is OperationOutcome.FAILED
        assert call.error is not None
        assert call.error.code == "stale_source"
        assert chat.sent() == 0


async def test_an_approval_sends_the_file_the_ended_code_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _chat(tmp_path, monkeypatch) as chat:
        await chat.ask(
            "send-it",
            "from pathlib import Path\nbill = Path('bill.txt')\n"
            "bill.write_text('total 100')\nbill.read_text()\n"
            + _send(
                chat.chat.channel_id,
                bound="1",
                options=", files=['bill.txt'], based_on=['bill.txt']",
            ),
        )
        card = await chat.asked()
        await chat.settled(1)
        await chat.decide(card, "approve")
        call = await chat.call_ended()
        assert call.outcome is OperationOutcome.SUCCEEDED, call.error
        await chat.arrived(1)
        state = await chat.wait(lambda _: True, "the message")
        (sent,) = (
            message
            for message in state.communication.all_messages()
            if getattr(message.content, "text", None) == _FROM_CODE
        )
        (attached,) = sent.attachments
        assert attached.name == "bill.txt"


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
                for message in state.communication.all_messages()
            ),
            "the code to go on without the call",
        )
        await chat.decide(card, "approve")
        await chat.arrived(1)
        await chat.ask("go-on", "go_on.append(True)")
        ended = await chat.settled(2)
        assert ended.outcome is CodeRunOutcome.SUCCEEDED, ended.traceback
        assert chat.sent() == 1


@pytest.mark.parametrize("decision", ["approve", "deny"])
@pytest.mark.parametrize("restarts", [1, 2])
async def test_a_restarted_host_waits_on_for_the_same_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str, restarts: int
) -> None:
    async with _store(tmp_path, monkeypatch) as store:
        async with store.opened() as chat:
            await chat.ask("send-it", _send(chat.chat.channel_id))
            card = await chat.asked()
        for _ in range(restarts - 1):
            async with store.opened(first=False) as reopened:
                await reopened.opens()
                await reopened.settled(1)
        async with store.opened(first=False) as reopened:
            if restarts == 1:
                await reopened.opens()
                ended = await reopened.settled(1)
                assert ended.outcome is CodeRunOutcome.INTERRUPTED
                assert _send_outcomes(ended) == (None,)
            assert await reopened.card_state(card) == "awaiting_response"
            await reopened.decide(card, decision)
            call = await reopened.call_ended()
            await reopened.expect_the_model_was_told(call)
            if decision == "approve":
                assert call.outcome is OperationOutcome.SUCCEEDED, call.error
                await reopened.arrived(1)
            else:
                assert call.outcome is OperationOutcome.FAILED
            assert await reopened.card_state(card) == "answered"
            assert reopened.sent() == (1 if decision == "approve" else 0)
        async with store.opened(first=False) as again:
            # The store holds the end of the call, so nothing continues it.
            assert (await again.call_ended()).outcome is call.outcome
            assert again.sent() == 0


async def test_an_unknown_effect_of_the_interrupted_code_ends_its_waiting_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with StreamingOrigin() as origin:
        async with _store(tmp_path, monkeypatch) as store:
            async with store.opened() as chat:
                await chat.ask(
                    "send-it",
                    _start_download(origin.url("/gated?count=2&size=65536"))
                    + _send(chat.chat.channel_id),
                )
                card = await chat.asked()
            async with store.opened(first=False) as reopened:
                call = await reopened.call_ended()
                assert call.outcome is OperationOutcome.CANCELLED
                assert await reopened.card_state(card) == "unanswerable"
                assert (await reopened.answer(card, "approve"))[0] == 409
                assert reopened.sent() == 0


@pytest.mark.parametrize("decision", ["approve", "for_task"])
async def test_each_waiting_call_has_its_own_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    """Allow once lets one call go on; an answer for the workspace lets both."""

    async with _chat(tmp_path, monkeypatch) as chat:
        await chat.ask("send-it", _send(chat.chat.channel_id))
        card = await chat.asked()
        await chat.ask("send-another", _send(chat.chat.channel_id))
        state = await chat.wait(
            lambda current: len(_waiting(current)) == 2,
            "both calls to wait",
        )
        assert len(_cards(state)) == 2
        await chat.decide(card, decision)
        await chat.arrived(1)
        if decision == "approve":
            state = await chat.wait(
                lambda current: len(_waiting(current)) == 1, "one call to go on"
            )
            assert chat.sent() == 1
            await chat.decide(_cards(state)[1], "approve")
        await chat.settled(2)
        await chat.arrived(2)
        assert chat.sent() == 2
