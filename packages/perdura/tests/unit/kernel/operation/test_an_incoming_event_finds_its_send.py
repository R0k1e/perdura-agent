"""A reply finds the Message it answers, and a first message its activation."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.conversation_rows import CHAT, code_call
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    MessageOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.gateway import GatewayProfileId, IMAccountPermissionIdentity
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.delivery.models import (
    GreetedActivation,
    OutboundDelivery,
    ProviderReceipt,
)
from perdura.kernel.operation.outbound_rows import (
    Activation,
    AwaitedPerson,
    activation_awaiting_person,
    delivered_message,
    latest_activation,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import (
    ChannelId,
    EndpointId,
    InstanceId,
    MessageId,
    OccurredAt,
    OperationId,
)

PROFILE = GatewayProfileId("profile")
OWNER = IMProfileOwner(scope=OwnerScopeKind.INSTANCE, owner_id="instance")
ACCOUNT = IMAccountPermissionIdentity(principal="bot", service="slack.example")
ROOM = ChannelId("room")
ELSEWHERE = ChannelId("elsewhere")


def _target(*, person: str = "", account: str = "bot") -> ImDeliveryTarget:
    return ImDeliveryTarget(
        kind=DeliveryTargetKind.IM,
        provider="slack",
        chat_id=None if person else "chat",
        setup_person=person,
        profile_id=PROFILE,
        profile_owner=OWNER,
        binding=PreparedAccountDeliveryBinding(
            account=MessagingAccountPermissionObject(
                instance_id=InstanceId("instance"),
                owner=OWNER,
                platform="slack",
                profile_name="work",
                account_identity=account,
                service_identity=ACCOUNT.service,
            )
        ),
    )


def _send(
    message: str,
    *,
    target: ImDeliveryTarget | None = None,
    activation: str | None = None,
    channel_id: ChannelId = ROOM,
    receipt: str | None = None,
) -> NativeOperationRecord:
    """The send of one Message, delivered once it has a receipt."""

    return NativeOperationRecord(
        operation_id=OperationId(f"send-{message}"),
        context_id=CONTEXT,
        run_id=None,
        origin=MessageOperationOrigin(message_id=MessageId(message)),
        request=SyscallRequest(
            name=SyscallName("message.deliver"),
            arguments={},
            result_authority=MessageAuthority.RUNTIME,
        ),
        request_message_id=MessageId(f"send-{message}:requested"),
        requested_at=OccurredAt(1.0),
        deadline_at=None,
        phase=OperationPhase.REQUEST_COMMITTED
        if receipt is None
        else OperationPhase.SETTLED,
        outcome=None if receipt is None else OperationOutcome.SUCCEEDED,
        result=None
        if receipt is None
        else SyscallResult(
            value=ProviderReceipt(receipt_id=receipt).model_dump(mode="json")
        ),
        terminal_message_id=None
        if receipt is None
        else MessageId(f"send-{message}:settled"),
        terminal_at=None if receipt is None else OccurredAt(2.0),
        host_handle_source_operation_id=None,
        delivery=OutboundDelivery(
            endpoint_id=CHAT,
            provider_target=target or _target(),
            activation=None
            if activation is None
            else GreetedActivation(
                operation_id=OperationId(f"call-{activation}"),
                profile_name="work",
                channel_id=channel_id,
            ),
        ),
    )


def _activate(name: str, *, cancelled: bool = False) -> NativeOperationRecord:
    call = code_call(name, "im.activate_for_context", {})
    if not cancelled:
        return call
    return NativeOperationRecord.model_validate(
        {
            **call.model_dump(),
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.CANCELLED,
            "error": SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode("cancelled"),
                developer=DeveloperDiagnostic(summary="cancelled"),
                agent_sentence="The activation was cancelled.",
                details={},
            ),
            "terminal_message_id": MessageId(f"call-{name}:settled"),
            "terminal_at": OccurredAt(2.0),
        }
    )


async def _latest(
    store: ContextStore, *, channel_id: ChannelId = ROOM, sender_id: str = "stranger"
) -> Activation | None:
    return await store.read(
        lambda rows: latest_activation(
            rows,
            platform="slack",
            name="work",
            channel_id=channel_id,
            sender_id=sender_id,
        )
    )


async def _awaited(
    store: ContextStore, *, account: IMAccountPermissionIdentity = ACCOUNT
) -> AwaitedPerson | None:
    return await store.read(
        lambda rows: activation_awaiting_person(
            rows,
            profile_id=PROFILE,
            profile_owner=OWNER,
            platform="slack",
            account=account,
            person_id="ada",
        )
    )


async def test_a_reply_finds_the_message_its_provider_accepted(tmp_path: Path) -> None:
    store = await open_context_store(
        tmp_path / "context.sqlite3", _send("said", receipt="42"), _send("waiting")
    )

    def asked(endpoint_id: EndpointId, receipt_id: str):
        return store.read(lambda rows: delivered_message(rows, endpoint_id, receipt_id))

    assert await asked(CHAT, "42") == "said"
    assert await asked(CHAT, "43") is None
    assert await asked(EndpointId("another"), "42") is None
    await store.step(lambda tx: tx.put(_send("again", receipt="42")))
    with pytest.raises(RuntimeError, match="names two sends"):
        await asked(CHAT, "42")


async def test_the_newest_activation_answers_for_a_channel_or_its_person(
    tmp_path: Path,
) -> None:
    store = await open_context_store(
        tmp_path / "context.sqlite3",
        _activate("first"),
        _send("hello", activation="first"),
        _activate("second", cancelled=True),
        _send(
            "hello-ada",
            target=_target(person="ada"),
            activation="second",
            channel_id=ELSEWHERE,
        ),
    )

    first = Activation(OperationId("call-first"), None)
    second = Activation(OperationId("call-second"), OperationOutcome.CANCELLED)
    assert await _latest(store) == first
    assert await _latest(store, sender_id="ada") == second
    assert await _latest(store, channel_id=ELSEWHERE) == second
    assert await _latest(store, channel_id=ChannelId("unknown")) is None


async def test_an_open_activation_waits_for_its_person(tmp_path: Path) -> None:
    ada = _target(person="ada")
    store = await open_context_store(
        tmp_path / "context.sqlite3",
        _activate("ended", cancelled=True),
        _send("hello-before", target=ada, activation="ended"),
        _send("not-a-greeting", target=ada),
    )
    assert await _awaited(store) is None

    await store.step(
        lambda tx: tx.put(
            _activate("open"), _send("hello", target=ada, activation="open")
        )
    )

    assert await _awaited(store) == AwaitedPerson(
        OperationId("call-open"), MessageId("hello"), ada
    )
    assert (
        await _awaited(
            store,
            account=IMAccountPermissionIdentity(
                principal="another", service=ACCOUNT.service
            ),
        )
        is None
    )


async def test_a_greeting_whose_activation_was_lost_finds_none(tmp_path: Path) -> None:
    store = await open_context_store(
        tmp_path / "context.sqlite3",
        _send("hello", target=_target(person="ada"), activation="lost"),
    )

    assert await _latest(store, sender_id="ada") is None
    assert await _awaited(store) is None
