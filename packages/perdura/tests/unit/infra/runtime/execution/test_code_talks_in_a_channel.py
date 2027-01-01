"""What code sends in a Channel, what it reads there, and what it is told."""

from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from helpers.conversation_rows import (
    AGENT,
    CHAT,
    PERSON,
    channel_rows,
    endpoint_row,
    im_endpoint,
    post,
)
from helpers.email_delivery import (
    email_delivery_account,
    email_delivery_credentials,
)
from helpers.im_delivery import prepared_im_delivery_binding
from helpers.lived_context import LivedContext, open_lived_context
from helpers.message_sends import message_send
from helpers.stored_context import StoredContext
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.syscall import CodeRunOperationOrigin, OperationPhase
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailDeliveryRoute,
    EmailExecutionOwner,
    EmailOutboundIntent,
    EmailOutboundStatus,
)
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    gateway_profile_id,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.infra.runtime.execution.run_communication_operations import (
    RunCommunicationOperations,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    DirectDeliveryTarget,
)
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    ImDeliveryTarget,
)
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.operation_source import CodeRunOperationSource
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import MESSAGE, OPERATION
from perdura.kernel.delivery.models import DeliveryError
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.messaging.rows import row_key
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    MessageId,
    OccurredAt,
)

pytestmark = pytest.mark.anyio

_ELSEWHERE = ChannelId("elsewhere")
_ACCOUNT = IMAccountPermissionIdentity(principal="bot", service="slack")


class _Call:
    """What one call of running code reaches of its Context."""

    user_timezone = "UTC"

    def __init__(self, held: LivedContext, call: NativeOperationRecord) -> None:
        self.coordinator = ContextAdmissionCoordinator()
        self._held, self._call = held, call
        self.context_id = held.store.context_id

    async def read[AnswerT](
        self, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self._held.store.read(question)

    def read_at_once[AnswerT](
        self, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        raise AssertionError("A Channel is read where the call can wait")

    async def require_recorded(self, name: str, arguments: JsonObject) -> None:
        """The recorded call is the one each test makes."""

    async def live_held(self) -> None:
        self.coordinator.require_held()

    def clock(self) -> OccurredAt:
        return OccurredAt(self._held.time)

    def command_id(self, operation: str) -> CommandId:
        return CommandId(f"{self._call.operation_id}:{operation}")

    async def submit(self, command: Command) -> AppendReceipt:
        return await StoredContext.submit(self._held, command)


class _Step:
    """The step of a call that may do what it asks and sends no files."""

    instance_id = LOCAL_INSTANCE_ID

    @property
    def live_permissions(self) -> "_Step":
        return self

    @property
    def run_owned_operations(self) -> "_Step":
        return self

    async def resolve(self, *_asked: object, **_ownership: object) -> "_Step":
        return self

    denied = ()

    async def require_permissions(self, *_asked: object, **_why: object) -> None:
        return None


class _NoFiles:
    async def stage_attachments(self, files: tuple[str, ...]) -> tuple[()]:
        assert not files
        return ()


class _NoAccounts:
    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"Unexpected use of {name}")


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[LivedContext]:
    held = await open_lived_context(tmp_path / "domain.db")
    try:
        yield held
    finally:
        await held.close()


def _channel(context: LivedContext) -> ChannelId:
    return operator_channel_id(context.store.context_id)


def _operations(
    context: LivedContext, call: NativeOperationRecord, root: Path
) -> RunCommunicationOperations:
    assert isinstance(call.origin, CodeRunOperationOrigin)
    return RunCommunicationOperations(
        _Call(context, call),
        ContextFilesystemProjection(
            context_id=context.store.context_id,
            run_id=None,
            workdir=root,
            workspace_access=FileAccess.READ_WRITE,
            shared_root=root / "shared",
            user_root=root,
            workspace_namespace=FilesystemNamespace.HOST,
            user_namespace=FilesystemNamespace.HOST,
        ),
        _NoAccounts(),
        CodeRunOperationSource(
            context_id=call.context_id,
            claim_message_id=call.origin.claim_message_id,
            operation_id=call.operation_id,
            goal_epoch=0,
        ),
    )


async def _does(
    context: LivedContext,
    call: NativeOperationRecord,
    root: Path,
    operation: ChannelOperation,
    arguments: JsonObject,
) -> JsonObject:
    prepared = await _operations(context, call, root).prepare_channel(
        operation, arguments, _Step(), files=_NoFiles(), instance_root=root
    )
    answer = await prepared.invoke(_Step())
    assert isinstance(answer, dict)
    return answer


async def _sends(
    context: LivedContext, root: Path, text: str, **more: str
) -> tuple[NativeOperationRecord, JsonObject]:
    call = await context.calls(
        await context.runs(f"code-{text}"), "communication.channel.send", {}
    )
    arguments: JsonObject = {
        "channel_id": str(_channel(context)),
        "text": text,
        **more,
    }
    return call, await _does(context, call, root, ChannelOperation.SEND, arguments)


async def test_the_person_gets_what_code_sends_once(
    context: LivedContext, tmp_path: Path
) -> None:
    call, receipt = await _sends(context, tmp_path, "forty-two")

    again = await _operations(context, call, tmp_path).accepted_channel_send_result(
        {"channel_id": str(_channel(context)), "text": "forty-two"}
    )

    assert receipt["delivery_state"] == "delivered"
    assert again == receipt
    posted = await context.store.read(
        lambda rows: rows.get(MESSAGE, str(receipt["message_id"]))
    )
    assert posted is not None
    assert isinstance(posted.content, TextMessageContent)
    assert posted.content.text == "forty-two"
    assert posted.code_run_id == "code-forty-two"


async def test_a_send_nobody_made_has_no_receipt(
    context: LivedContext, tmp_path: Path
) -> None:
    call = await context.calls(
        await context.runs("code"), "communication.channel.send", {}
    )
    operations = _operations(context, call, tmp_path)

    assert (
        await operations.accepted_channel_send_result(
            {"channel_id": str(_channel(context)), "text": "never"}
        )
        is None
    )


@pytest.mark.parametrize(
    ("receipt", "error", "state"),
    [
        (None, None, "queued"),
        ("sent-1", None, "delivered"),
        (
            None,
            DeliveryError(
                category=DeliveryErrorCategory.PROVIDER_REJECTION,
                detail="refused",
                possibly_delivered=False,
            ),
            "failed",
        ),
    ],
)
async def test_a_receipt_tells_how_the_send_to_someone_outside_fared(
    context: LivedContext,
    tmp_path: Path,
    receipt: str | None,
    error: DeliveryError | None,
    state: str,
) -> None:
    call, sent = await _sends(context, tmp_path, "hello")
    row = message_send(str(sent["message_id"]), receipt=receipt, error=error)
    await context.store.step(lambda tx: tx.put(row))

    told = await _operations(context, call, tmp_path).accepted_channel_send_result(
        {"channel_id": str(_channel(context)), "text": "hello"}
    )

    assert told is not None
    assert told["delivery_state"] == state
    assert told["delivery_id"] == row.operation_id


async def test_a_post_to_someone_outside_waits_for_its_send(
    context: LivedContext, tmp_path: Path
) -> None:
    await context.store.step(
        lambda tx: tx.put(
            endpoint_row(im_endpoint(CHAT, "slack", "team", "room")),
            *channel_rows(_ELSEWHERE, AGENT, CHAT),
        )
    )
    claim = await context.runs("code")
    call = await context.calls(claim, "communication.channel.send", {})
    operations = _operations(context, call, tmp_path)
    message_id = derive_message_id(
        operations.context.command_id(ChannelOperation.SEND.value), 0
    )
    owner = IMProfileOwner.instance()
    account = prepared_im_delivery_binding(
        owner=owner,
        platform="slack",
        name="team",
        identity=_ACCOUNT,
    )
    target = DirectDeliveryTarget(
        endpoint_id=CHAT,
        provider_target=ImDeliveryTarget(
            kind=DeliveryTargetKind.IM,
            provider="slack",
            chat_id="room",
            profile_id=gateway_profile_id(owner, "slack", "team"),
            profile_owner=owner,
            binding=account,
        ),
    )
    await context.happens(
        POST_MESSAGE,
        post(
            str(message_id),
            sender=AGENT,
            channel_id=_ELSEWHERE,
            code_run_id=claim.code_run_id,
            delivery_targets=(target,),
        ),
    )

    told = await operations.accepted_channel_send_result(
        {"channel_id": str(_ELSEWHERE), "text": str(message_id)}
    )

    assert told is not None
    assert told["delivery_state"] == "queued"
    (send,) = await context.store.read(
        lambda rows: rows.where(OPERATION, "sends_message", row_key(message_id))
    )
    assert told["delivery_id"] == send.operation_id
    assert send.delivery is not None
    assert send.delivery.provider_target == target.provider_target


async def test_an_email_is_queued_with_the_one_send_its_post_asked_for(
    context: LivedContext, tmp_path: Path
) -> None:
    call = await context.calls(await context.runs("code"), "email.send", {})
    account = email_delivery_account("sender@example.test")

    receipt = await _operations(context, call, tmp_path).submit_outbound_email(
        EmailOutboundIntent(
            account=account,
            credential_selection=email_delivery_credentials(account),
            route=EmailDeliveryRoute(
                owner=IMProfileOwner.instance(),
                name="main",
                execution=EmailExecutionOwner(
                    context_id=context.store.context_id, run_id=None
                ),
            ),
            sender=EmailAddress(address="sender@example.test"),
            to=(EmailAddress(address="to@example.test"),),
            cc=(EmailAddress(address="cc@example.test"),),
            subject="Report",
            text="Ready",
        )
    )

    (send,) = await context.store.read(
        lambda rows: rows.where(OPERATION, "sends_message", row_key(receipt.message_id))
    )
    assert receipt.status is EmailOutboundStatus.QUEUED
    assert receipt.delivery_id == send.operation_id
    assert send.outcome is None


async def test_code_reads_a_conversation_and_one_thread_of_it(
    context: LivedContext, tmp_path: Path
) -> None:
    asked = await context.hears("What is it?")
    call, answer = await _sends(
        context, tmp_path, "This.", reply_to_message_id=str(asked)
    )
    place: JsonObject = {"channel_id": str(_channel(context)), "limit": 10}

    page = await _does(context, call, tmp_path, ChannelOperation.MESSAGES, place)
    thread = await _does(
        context,
        call,
        tmp_path,
        ChannelOperation.THREAD,
        {**place, "reply_to_message_id": str(answer["message_id"])},
    )

    assert _ids(page["messages"]) == [answer["message_id"], asked]
    assert _ids([thread["root"]]) == [asked]
    assert _ids(thread["replies"]) == [answer["message_id"]]


def _ids(messages: object) -> list[object]:
    assert isinstance(messages, list)
    return [message["message_id"] for message in messages]


async def test_code_answers_only_in_the_channel_it_was_asked_in(
    context: LivedContext, tmp_path: Path
) -> None:
    await context.store.step(
        lambda tx: tx.put(*channel_rows(_ELSEWHERE, AGENT, PERSON))
    )
    await context.happens(POST_MESSAGE, post("other", channel_id=_ELSEWHERE))

    with pytest.raises(PermissionError, match="same Channel"):
        await _sends(context, tmp_path, "Here.", reply_to_message_id="other")


async def test_code_reaches_no_channel_its_agent_is_not_in(
    context: LivedContext, tmp_path: Path
) -> None:
    await context.store.step(lambda tx: tx.put(*channel_rows(_ELSEWHERE, PERSON)))
    call = await context.calls(await context.runs("code"), "channel", {})

    for operation, arguments in (
        (ChannelOperation.SEND, {"text": "Hello?"}),
        (ChannelOperation.MESSAGES, {"limit": 10}),
    ):
        with pytest.raises(PermissionError, match="not a member"):
            await _does(
                context,
                call,
                tmp_path,
                operation,
                {"channel_id": str(_ELSEWHERE), **arguments},
            )


async def test_an_approved_send_goes_out_after_its_code_ended(
    context: LivedContext, tmp_path: Path
) -> None:
    claim = await context.runs("code")
    call = await context.calls(
        claim,
        "communication.channel.send",
        {},
        phase=OperationPhase.REQUEST_COMMITTED,
    )
    await context.asks(call, MessageId("card"))
    await context.ends(claim)

    receipt = await _does(
        context,
        call,
        tmp_path,
        ChannelOperation.SEND,
        {"channel_id": str(_channel(context)), "text": "Late."},
    )

    posted = await context.store.read(
        lambda rows: rows.get(MESSAGE, str(receipt["message_id"]))
    )
    assert posted is not None
    assert posted.code_run_id == "code"
