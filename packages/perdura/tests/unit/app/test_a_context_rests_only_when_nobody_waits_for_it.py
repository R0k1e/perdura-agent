"""A Context rests when it has nothing to do and no other one is owed by it."""

from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, ContextStore
from helpers.conversation_rows import (
    AGENT,
    CONVERSATION,
    CONVERSATION_ROWS,
    agent_endpoint,
    channel_rows,
    endpoint_row,
    post,
)
from helpers.instance_rows import with_views
from helpers.several_contexts import (
    PERSONAL,
    ContextStores,
    RestJudge,
    directory_entry,
    instance_of,
)
from helpers.work_rows import queued_inference, work_item
from perdura.abi.context import ContextLifecycle, ContextRevision
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.gateway import gateway_profile_id
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.tool.availability import AgentRole
from perdura.app.resting_contexts import ContextRest
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.communication.shared_channels import (
    answered_request,
    delegated_reply_command_id,
    owed_messages,
    shown_under,
)
from perdura.kernel.context.delegation_records import (
    DelegationOutcome,
    DelegationRecord,
)
from perdura.kernel.context.rows import context_of
from perdura.kernel.context.work.records import (
    WorkClock,
    WorkDelegation,
    WorkItemRecord,
    WorkPhase,
)
from perdura.kernel.instance.gateways import InstanceGatewayState
from perdura.kernel.instance.im_discovery_models import (
    IMDiscoveryHeader,
    IMDiscoveryRecord,
    im_discovery_source_key,
)
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    ResourceId,
    WorkItemId,
)
from pydantic import BaseModel

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.recovery")]

_OTHER = ContextId("context-2")
_SHARED = ChannelId("shared")


def _judge(
    contexts: ContextStores, *discoveries: IMDiscoveryRecord
) -> Callable[[ContextId], Awaitable[bool]]:
    judge = RestJudge(
        contexts,
        with_views(
            instance_of(
                directory_entry(PERSONAL, None),
                directory_entry(CONTEXT, PERSONAL),
                directory_entry(_OTHER, PERSONAL),
            ),
            gateways=InstanceGatewayState(im_discoveries=discoveries),
        ),
    )

    async def rests(context_id: ContextId) -> bool:
        return await judge(context_id) is ContextRest.RESTS

    return rests


async def _post(store: ContextStore, message: str, channel: ChannelId) -> None:
    await store.run(
        MESSAGE_COMMANDS,
        POST_MESSAGE,
        post(message, sender=AGENT, channel_id=channel),
        command_id=f"post-{message}",
    )


async def test_an_idle_workspace_rests_and_personal_never_does(tmp_path: Path) -> None:
    contexts = ContextStores()
    await contexts.open(tmp_path, CONTEXT)
    rests = _judge(contexts)
    assert await rests(CONTEXT)
    # Personal is not even asked: it has no store here.
    assert not await rests(PERSONAL)
    await contexts.stores[CONTEXT].step(lambda tx: tx.put(queued_inference("one")))
    assert not await rests(CONTEXT)
    await contexts.close()


def _discovery(owner: IMProfileOwner) -> IMDiscoveryRecord:
    """A first message of a stranger that waits for the person's answer."""

    account = MessagingAccountPermissionObject(
        instance_id="local",
        owner=owner,
        platform="telegram",
        profile_name="main",
        account_identity="bot",
        service_identity="https://im.example.test",
    )
    source = {
        "account": account,
        "profile_id": gateway_profile_id(owner, "telegram", "main"),
        "chat_id": "chat",
        "sender_id": "person",
        "provider_key": "one",
    }
    header = IMDiscoveryHeader.model_validate(
        {
            **source,
            "source_key": im_discovery_source_key(**source),
            "occurred_at": 1.0,
            "reserved_bytes": 30,
            "packet_digest": "a" * 64,
        }
    )
    owned = owner.scope is OwnerScopeKind.CONTEXT
    return IMDiscoveryRecord(
        header=header,
        packet_resource_id=ResourceId("packet"),
        context_profile_revision=ContextRevision(
            context_id=ContextId(owner.owner_id), revision=0
        )
        if owned
        else None,
    )


async def test_a_waiting_first_contact_keeps_the_account_owner_open(
    tmp_path: Path,
) -> None:
    contexts = ContextStores()
    await contexts.open(tmp_path, CONTEXT)
    await contexts.open(tmp_path, _OTHER)
    # The Instance's own account waits at the Host, for no Context.
    assert await _judge(contexts, _discovery(IMProfileOwner.instance()))(CONTEXT)
    waits = _judge(contexts, _discovery(IMProfileOwner.context(CONTEXT)))
    assert not await waits(CONTEXT)
    assert await waits(_OTHER)
    await contexts.close()


async def test_a_message_the_other_agent_has_not_got_keeps_its_sender_open(
    tmp_path: Path,
) -> None:
    contexts = ContextStores()
    shared = (
        *CONVERSATION_ROWS,
        endpoint_row(agent_endpoint(_OTHER)),
        *channel_rows(_SHARED, AGENT, context_endpoint_id(_OTHER)),
    )
    await contexts.open(tmp_path, CONTEXT, *shared)
    await contexts.open(tmp_path, _OTHER, *shared)
    sender, receiver = contexts.stores[CONTEXT], contexts.stores[_OTHER]
    rests = _judge(contexts)
    assert await rests(CONTEXT)
    await _post(sender, "first", _SHARED)
    assert not await rests(CONTEXT)
    await _post(receiver, "first", _SHARED)
    assert await rests(CONTEXT)
    # One that closed is handed nothing, so nothing waits for it.
    await _post(sender, "second", _SHARED)
    assert not await rests(CONTEXT)
    await receiver.step(
        lambda tx: tx.put(
            context_of(tx).model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
        )
    )
    assert await rests(CONTEXT)
    await contexts.close()


async def test_a_reply_is_owed_although_a_newer_task_came_from_its_receiver(
    tmp_path: Path,
) -> None:
    contexts = ContextStores()
    shared = (
        *CONVERSATION_ROWS,
        endpoint_row(agent_endpoint(_OTHER)),
        *channel_rows(_SHARED, AGENT, context_endpoint_id(_OTHER)),
    )
    await contexts.open(tmp_path, CONTEXT, *shared)
    await contexts.open(tmp_path, _OTHER, *shared, _task("next-task"))
    sender, receiver = contexts.stores[CONTEXT], contexts.stores[_OTHER]
    rests = _judge(contexts)
    for message in ("one", "two"):
        await _post(sender, message, _SHARED)
        await _post(receiver, message, _SHARED)
    await _post(sender, "reply", _SHARED)
    await sender.run(
        MESSAGE_COMMANDS,
        POST_MESSAGE,
        post("next-task", sender=context_endpoint_id(_OTHER), channel_id=_SHARED),
        command_id="post-next-task",
    )

    async def owed() -> list[str]:
        found = await owed_messages(contexts, CONTEXT, _SHARED, _OTHER)
        return [str(posted.message_id) for posted in found]

    assert await owed() == ["reply"]
    assert not await rests(CONTEXT)
    # Personal shows a reply in its own conversation under another id.
    shown = delegated_reply_command_id(CONTEXT, MessageId("reply"), _OTHER)
    await _post(receiver, str(derive_message_id(shown, 0)), CONVERSATION)
    assert await owed() == []
    assert await rests(CONTEXT)
    # A long way behind, it still gets everything, oldest first.
    names = [f"m{number:02}" for number in range(45)]
    for name in names:
        await _post(sender, name, _SHARED)
    assert await owed() == names
    await contexts.close()


async def test_a_task_that_ended_twice_keeps_its_agent_open_until_both_are_told(
    tmp_path: Path,
) -> None:
    contexts = ContextStores()
    item = _ended_twice()
    await contexts.open(tmp_path, CONTEXT, item)
    rests = _judge(contexts)
    # Nobody can tell what an unreadable delegator knows.
    assert not await rests(CONTEXT)

    def heard(terminal: MessageId) -> DelegationRecord:
        assert item.delegation is not None
        return DelegationRecord(
            delegation_id=item.delegation.delegation_id,
            receiver_context_id=CONTEXT,
            work_item_id=WorkItemId("task"),
            request_message_id=MessageId("asked"),
            task="Do it",
            sent_at=OccurredAt(1.0),
            outcome=DelegationOutcome(
                terminal_message_id=terminal, phase=WorkPhase.COMPLETED
            ),
        )

    await contexts.open(tmp_path, _OTHER, heard(MessageId("first-end")))
    assert not await rests(CONTEXT)
    assert item.terminal_message_id is not None
    told = heard(item.terminal_message_id)
    await contexts.stores[_OTHER].step(lambda tx: tx.put(told))
    assert await rests(CONTEXT)
    await contexts.close()


async def test_a_reply_is_shown_under_what_the_person_asked(tmp_path: Path) -> None:
    contexts = ContextStores()
    channel = parent_context_channel_id(CONTEXT, PERSONAL)
    await contexts.open(tmp_path, PERSONAL, layer=AgentRole.PERSONAL)
    await contexts.open(
        tmp_path,
        CONTEXT,
        work_item(
            "task",
            delegation=WorkDelegation(
                delegation_id=MessageId("delegated"),
                delegator_context_id=PERSONAL,
                request_message_id=MessageId("asked"),
                anchor_message_id=MessageId("wanted"),
            ),
        ),
    )

    def message(
        name: str, reply_to: str | None = None, channel_id: ChannelId = channel
    ) -> PostedCommunicationMessage:
        data = post(name, sender=AGENT, channel_id=channel_id, reply_to=reply_to)
        return PostedCommunicationMessage(
            **data.model_dump(
                include={
                    "channel_id",
                    "sender_endpoint_id",
                    "content",
                    "attachments",
                    "message_id",
                    "occurred_at",
                    "reply_to",
                    "origin",
                }
            )
        )

    async def shown(posted: PostedCommunicationMessage) -> str | None:
        answered = await contexts.read(
            CONTEXT, lambda rows: answered_request(rows, posted, PERSONAL)
        )
        if answered is None:
            return None
        return await contexts.read(PERSONAL, lambda rows: shown_under(rows, answered))

    async def holds(context_id: ContextId, *rows: BaseModel) -> None:
        for row in rows:
            await contexts.stores[context_id].step(lambda tx, held=row: tx.put(held))

    await holds(CONTEXT, message("first", "asked"), message("other"))
    # Personal does not hold what the task was made for yet.
    assert await shown(message("reply", "first")) is None
    await holds(PERSONAL, message("wanted"))
    assert await shown(message("reply", "first")) == "wanted"
    assert await shown(message("reply", "other")) is None
    assert await shown(message("reply")) is None
    elsewhere = message("reply", "first", channel_id=_SHARED)
    assert await shown(elsewhere) is None
    # A message the person routed here is nearer than the task behind it.
    routed = message("first").model_copy(
        update={"channel_id": operator_channel_id(PERSONAL)}
    )
    await holds(PERSONAL, routed)
    assert await shown(message("reply", "first")) == "first"
    await contexts.close()


def _task(request: str) -> DelegationRecord:
    return DelegationRecord(
        delegation_id=MessageId(f"{request}-sent"),
        receiver_context_id=CONTEXT,
        work_item_id=WorkItemId(request),
        request_message_id=MessageId(request),
        task="Do it",
        sent_at=OccurredAt(1.0),
    )


def _ended_twice() -> WorkItemRecord:
    return work_item(
        "task",
        phase=WorkPhase.COMPLETED,
        delegation=WorkDelegation(
            delegation_id=MessageId("delegated"),
            delegator_context_id=_OTHER,
            request_message_id=MessageId("asked"),
        ),
        terminal_message_id=MessageId("second-end"),
        clock=WorkClock(events=tuple(OccurredAt(float(at)) for at in range(1, 5))),
    )
