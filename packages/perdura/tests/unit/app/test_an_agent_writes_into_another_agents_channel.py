"""An Agent's message goes into the store of the Context that owns the Channel."""

from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
from helpers.context_store import CONTEXT, SOURCE
from helpers.conversation_rows import post
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.sandbox_policy import RequestFlags, SandboxMode
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.channel import ChannelSendIntent
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_agent_messages import ContextAgentMessages
from perdura.app.context_execution_port import ContextExecutionAccess
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.kernel.communication.channel_rows import channel_members, channel_row
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.message_migrations import context_message_version
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.received_message import (
    RECEIVE_CONTEXT_MESSAGE,
    ContextMessageReceived,
    ReceiveContextMessage,
)
from perdura.kernel.context.rows import INPUT, MESSAGE
from perdura.kernel.inbox.frame import inbox_frame
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

CHILD = ContextId("child")
SHARED = parent_context_channel_id(CHILD, CONTEXT)
READ_ONLY = RequestFlags(sandbox=SandboxMode.READ_ONLY)


class _Admitted:
    """Admits every call; what it answers comes from the two real stores."""

    def __init__(self, *contexts: LivedContext) -> None:
        self._contexts = {item.store.context_id: item for item in contexts}

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self._contexts[context_id].store.read(question)

    async def _caller(self, caller: ContextCaller, *_asked: object) -> ContextNow:
        return await self._contexts[caller.context_id].now()

    validate_call = validate_preparation = _caller
    validate_channel_send = validate_channel_send_preparation = _caller

    async def target(
        self, _caller: ContextCaller, context_id: ContextId, _access: object
    ) -> ContextNow:
        return await self._contexts[context_id].now()

    preparation_target = target

    async def read_target_command_receipt(
        self, _caller: ContextCaller, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        return await self._contexts[context_id].read_command_receipt(command_id)

    async def submit_target(
        self, _caller: ContextCaller, context_id: ContextId, command: Command
    ) -> AppendReceipt:
        return await self._contexts[context_id].submit(command)


def _no_resources(_context_id: ContextId) -> ResourceApplicationService:
    raise AssertionError("No file is attached")


def _messages(
    *contexts: LivedContext, copies: list[tuple[ContextId, ContextId]] | None = None
) -> ContextAgentMessages:
    handed = [] if copies is None else copies

    async def hand_over(source: ContextId, receiver: ContextId) -> None:
        handed.append((source, receiver))

    return ContextAgentMessages(
        access=cast("ContextExecutionAccess", _Admitted(*contexts)),
        coordinator=ContextAdmissionCoordinator(),
        resources=_no_resources,
        clock=lambda: OccurredAt(50.0),
        hand_over=hand_over,
    )


async def _calls(context: LivedContext, name: str) -> ContextCaller:
    inference = await context.answers(await context.hears(f"Ask {name}"))
    await _limits(context, inference)
    call = await context.calls(await context.runs(name, inference), "agent.send", {})
    return ContextCaller(
        context_id=context.store.context_id,
        run_id=None,
        operation_id=call.operation_id,
    )


async def _limits(context: LivedContext, inference: InferenceAdmission) -> None:
    limited = inference.model_copy(update={"request_flags": READ_ONLY})
    await context.store.step(lambda tx: tx.put(limited))


async def _receives_a_reply(parent: LivedContext, child: LivedContext) -> None:
    """The child writes in the Channel its store owns; the parent gets a copy."""

    await child.happens(
        POST_MESSAGE,
        post(
            "Done",
            sender=context_endpoint_id(CHILD),
            at=child.time,
            channel_id=SHARED,
        ),
    )
    posted = await child.message(MessageId("Done"))
    channel, endpoints = await child.read(
        lambda rows: (channel_row(rows, SHARED), channel_members(rows, SHARED))
    )
    await parent.happens(
        RECEIVE_CONTEXT_MESSAGE,
        ReceiveContextMessage(
            payload=ContextMessageReceived(
                context_id=CONTEXT,
                source_context_id=CHILD,
                source_message_id=posted.meta.id,
                source_frame=inbox_frame(
                    posted, context_message_version(MESSAGE_POSTED)
                ),
                channel=channel.definition,
                endpoints=endpoints,
                members=tuple(item.endpoint_id for item in endpoints),
                attachments=(),
            ),
            message_id=MessageId("received"),
            occurred_at=OccurredAt(parent.time),
            source=SOURCE,
        ),
    )


async def test_a_message_lands_once_with_the_flags_of_the_work_that_sent_it(
    tmp_path: Path,
) -> None:
    parent = await open_lived_context(tmp_path / "parent.db")
    child = await open_lived_context(
        tmp_path / "child.db", context_id=CHILD, parent=CONTEXT
    )
    copies: list[tuple[ContextId, ContextId]] = []
    messages = _messages(parent, child, copies=copies)
    caller = await _calls(parent, "a")
    members = tuple(sorted((context_endpoint_id(CONTEXT), context_endpoint_id(CHILD))))

    async def send(expected: tuple[object, ...]) -> object:
        return await messages.send(
            caller,
            context_id=CHILD,
            message="Look again",
            files=(),
            delivery_targets=(),
            expected_members=cast("tuple", expected),
        )

    with pytest.raises(PermissionError, match="membership changed"):
        await send(members[:1])
    first, again = await send(members), await send(members)

    assert first == again
    # Its code may name the Message next, so the sender's own rows get it first.
    assert copies == [(CHILD, CONTEXT)] * 2
    (held,) = await child.read(lambda rows: rows.where(MESSAGE, "channel", str(SHARED)))
    assert held.sender_endpoint_id == context_endpoint_id(CONTEXT)
    assert held.request_flags == READ_ONLY
    await parent.close()
    await child.close()


async def test_a_received_message_says_who_owns_its_channel(tmp_path: Path) -> None:
    parent = await open_lived_context(tmp_path / "parent.db")
    child = await open_lived_context(
        tmp_path / "child.db", context_id=CHILD, parent=CONTEXT
    )
    messages, caller = _messages(parent, child), await _calls(parent, "a")
    await _receives_a_reply(parent, child)
    # An input that ended still tells whose Channel it came from.
    received = await parent.read(lambda rows: rows.get(INPUT, "received"))
    assert received is not None
    ended = received.model_copy(update={"ended": True})
    await parent.store.step(lambda tx: tx.put(ended))

    def asks(channel_id: ChannelId, reply_to: str = "") -> ChannelSendIntent:
        return ChannelSendIntent(
            channel_id=channel_id, text="Thanks", reply_to_message_id=reply_to
        )

    async def sends(intent: ChannelSendIntent) -> object:
        return await messages.send_channel(
            caller,
            intent,
            expected_owner=CHILD,
            delivery_targets=(),
            expected_members=tuple(
                sorted(item.endpoint_id for item in target.endpoints)
            ),
        )

    target = await messages.inspect_channel(
        caller, asks(SHARED, "Done"), expected_owner=CHILD
    )
    assert target.sender_endpoint_id == context_endpoint_id(CONTEXT)
    assert {item.endpoint_id for item in target.endpoints} == {
        context_endpoint_id(CONTEXT),
        context_endpoint_id(CHILD),
    }
    with pytest.raises(PermissionError, match="same Channel"):
        await messages.inspect_channel(
            caller, asks(SHARED, "elsewhere"), expected_owner=CHILD
        )
    with pytest.raises(ValueError, match="canonical owner"):
        await messages.inspect_channel(
            caller, asks(operator_channel_id(CONTEXT)), expected_owner=CHILD
        )

    # The Agent's own Channel is not sent through another Context.
    assert await sends(asks(operator_channel_id(CONTEXT))) is None
    assert await sends(asks(SHARED, "Done")) is not None
    held = await child.read(lambda rows: rows.where(MESSAGE, "reply_to", "Done"))
    assert [item.sender_endpoint_id for item in held] == [context_endpoint_id(CONTEXT)]
    await parent.close()
    await child.close()
