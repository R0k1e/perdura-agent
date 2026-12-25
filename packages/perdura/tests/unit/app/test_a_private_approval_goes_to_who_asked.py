"""An approval leaves the Dashboard only for the one conversation that asked for the work."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT
from helpers.conversation_rows import AGENT, channel_rows, endpoint_row, post
from helpers.inbox_entries import inbox_entry
from helpers.lived_context import LivedContext, open_lived_context
from helpers.message_sends import message_send
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.abi.plugin.endpoint import EndpointKind, im_session_endpoint_id
from perdura.abi.plugin.gateway import gateway_profile_id
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.app.outside_conversations import (
    RequesterConversation,
    chats_sharing_a_request,
    requester_conversation,
    setup_person_for_conversation,
)
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunId,
    CodeRunOrigin,
    CodeRunOutcome,
    CodeRunRecord,
    CodeRunSettlement,
    CodeRunStillRunning,
    InferenceAdmission,
    InferenceContextFull,
)
from perdura.kernel.context.rows import (
    CHANNEL,
    INFERENCE,
    MEMBERSHIP,
    MESSAGE,
    ContextTransaction,
)
from perdura.kernel.delivery.models import DeliveryError
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import ChannelId, InstanceId, MessageId, OccurredAt
from pydantic import BaseModel

pytestmark = pytest.mark.contract_family("runtime.communication")

_OWNER = IMProfileOwner.instance()
_CHAT = ChannelId("chat")
_ELSEWHERE = ChannelId("elsewhere")
_ACCOUNT = MessagingAccountPermissionObject(
    instance_id=InstanceId("local"),
    owner=_OWNER,
    platform="feishu",
    profile_name="main",
    account_identity="bot",
    service_identity="feishu.example",
)
_PERSON = CommunicationEndpoint(
    endpoint_id=im_session_endpoint_id("feishu", "main", "exact-chat"),
    descriptor=ImEndpointDescriptor(
        kind=EndpointKind.IM,
        platform="feishu",
        connection="main",
        session="exact-chat",
        name="Requesting person",
        owner_context_id=CONTEXT,
        profile_id=gateway_profile_id(_OWNER, "feishu", "main"),
        profile_owner=_OWNER,
        setup_person="ou_person",
        setup_account=_ACCOUNT,
    ),
)
_THERE = RequesterConversation(_CHAT, _PERSON, (AGENT, _PERSON.endpoint_id))
_FAILURE = RunFailure(
    category=ErrorCategory.EXECUTION_FAILED,
    developer=DeveloperDiagnostic(summary="provider refused"),
    agent_sentence="provider refused",
    exit_code=1,
)


async def _asked(tmp_path: Path) -> tuple[LivedContext, InferenceAdmission]:
    """A person asks in an outside chat, and an Inference answers there."""

    context = await open_lived_context(tmp_path / "context.db")
    await context.store.step(
        lambda tx: tx.put(
            endpoint_row(_PERSON),
            *channel_rows(_CHAT, AGENT, _PERSON.endpoint_id),
            *channel_rows(_ELSEWHERE, AGENT),
        )
    )
    await context.happens(
        POST_MESSAGE,
        post(
            "Read my file",
            sender=_PERSON.endpoint_id,
            at=context.time,
            channel_id=_CHAT,
        ),
    )
    return context, await context.answers(MessageId("Read my file"), channel_id=_CHAT)


async def test_the_person_who_asked_is_found(tmp_path: Path) -> None:
    context, inference = await _asked(tmp_path)
    try:
        assert (
            await context.store.read(
                lambda rows: requester_conversation(rows, inference.origin)
            )
            == _THERE
        )
        found = await context.store.read(
            lambda rows: (
                setup_person_for_conversation(rows, _ACCOUNT, "exact-chat"),
                setup_person_for_conversation(rows, _ACCOUNT, "another-chat"),
                setup_person_for_conversation(
                    rows,
                    _ACCOUNT.model_copy(update={"account_identity": "another-bot"}),
                    "exact-chat",
                ),
            )
        )
        assert found == ("ou_person", None, None)
    finally:
        await context.close()


async def test_an_inference_that_goes_on_still_answers_who_asked(
    tmp_path: Path,
) -> None:
    context, failed = await _asked(tmp_path)
    try:
        await context.fails(failed, _FAILURE)
        # What went on with it took no input of its own yet.
        going_on = failed.model_copy(
            update={
                "origin": failed.origin.model_copy(update={"operation_id": "going-on"}),
                "continued_from": failed.origin.operation_id,
            }
        )
        await context.store.step(lambda tx: tx.put(going_on))
        found = await context.store.read(
            lambda rows: requester_conversation(rows, going_on.origin)
        )
        assert found is not None
        assert found.person == _PERSON
    finally:
        await context.close()


def _no_origin(tx: ContextTransaction, inference: InferenceAdmission) -> None:
    tx.put(inference.model_copy(update={"communication_origin": None}))


def _agent_sender(tx: ContextTransaction, _inference: InferenceAdmission) -> None:
    (message,) = tx.all(MESSAGE)
    tx.put(message.model_copy(update={"sender_endpoint_id": AGENT}))


def _detached(tx: ContextTransaction, _inference: InferenceAdmission) -> None:
    tx.delete(tx.get(MEMBERSHIP, _CHAT, _PERSON.endpoint_id))


def _in_two_channels(tx: ContextTransaction, _inference: InferenceAdmission) -> None:
    tx.put(channel_rows(_ELSEWHERE, _PERSON.endpoint_id)[1])


def _agent_left(tx: ContextTransaction, _inference: InferenceAdmission) -> None:
    tx.delete(tx.get(MEMBERSHIP, _CHAT, AGENT))


def _closed(tx: ContextTransaction, _inference: InferenceAdmission) -> None:
    channel = tx.get(CHANNEL, _CHAT)
    assert channel is not None
    tx.put(channel.model_copy(update={"is_open": False}))


def _took_another_input(tx: ContextTransaction, inference: InferenceAdmission) -> None:
    tx.put(
        inbox_entry(
            MessageId("another"),
            source_context_id=CONTEXT,
            channel_id=_ELSEWHERE,
            claimed_by=InputClaim(
                kind=InputClaimKind.INFERENCE,
                consumer_id=str(inference.origin.operation_id),
            ),
        )
    )


def _went_on_with_other_work(
    tx: ContextTransaction, inference: InferenceAdmission
) -> None:
    held = tx.get(INFERENCE, inference.origin.operation_id)
    assert held is not None
    other = held.model_copy(
        update={
            "origin": held.origin.model_copy(
                update={"operation_id": "other", "input_message_id": "other-input"}
            )
        }
    )
    tx.put(other, held.model_copy(update={"continued_from": "other"}))


@pytest.mark.parametrize(
    "change",
    [
        _no_origin,
        _agent_sender,
        _detached,
        _in_two_channels,
        _agent_left,
        _closed,
        _took_another_input,
        _went_on_with_other_work,
    ],
)
async def test_an_unproven_requester_gets_no_private_approval(
    tmp_path: Path, change
) -> None:
    context, inference = await _asked(tmp_path)
    try:
        await context.store.step(lambda tx: change(tx, inference))
        assert (
            await context.store.read(
                lambda rows: requester_conversation(rows, inference.origin)
            )
            is None
        )
    finally:
        await context.close()


def _taken(
    name: str,
    by: InferenceAdmission,
    *,
    channel_id: ChannelId | None = None,
    kind: str = "communication.message_posted",
    body: BaseModel | None = None,
) -> InboxEntry:
    """One input this Inference took."""

    return inbox_entry(
        MessageId(name),
        source_context_id=CONTEXT,
        channel_id=channel_id,
        claimed_by=InputClaim(
            kind=InputClaimKind.INFERENCE, consumer_id=str(by.origin.operation_id)
        ),
        name=kind,
        payload=None if body is None else body.model_dump(mode="json"),
    )


async def _who_is_asked(
    context: LivedContext, asker: InferenceAdmission
) -> tuple[RequesterConversation | None, tuple[RequesterConversation, ...]]:
    return await context.store.read(
        lambda rows: (
            requester_conversation(rows, asker.origin),
            chats_sharing_a_request(rows, asker.origin),
        )
    )


@pytest.mark.parametrize("name", ["syscall.succeeded", "syscall.failed"])
async def test_the_notice_of_an_earlier_send_leaves_one_requester(
    tmp_path: Path, name: str
) -> None:
    context, inference = await _asked(tmp_path)
    try:
        operation = (
            message_send("earlier", receipt="accepted")
            if name == "syscall.succeeded"
            else message_send(
                "earlier",
                error=DeliveryError(
                    category=DeliveryErrorCategory.PROVIDER_REJECTION, detail="refused"
                ),
            )
        )
        notice = inbox_entry(
            MessageId("earlier-ended"),
            source_context_id=CONTEXT,
            claimed_by=InputClaim(
                kind=InputClaimKind.INFERENCE,
                consumer_id=str(inference.origin.operation_id),
            ),
            name=name,
            payload={"operation_id": str(operation.operation_id)},
        )
        await context.store.step(lambda tx: tx.put(operation, notice))
        assert await _who_is_asked(context, inference) == (_THERE, ())
    finally:
        await context.close()


@pytest.mark.parametrize("carried_by", ["settlement", "reminder", "full context"])
@pytest.mark.parametrize(
    "opened_by",
    [
        "report",
        "report of two requests",
        "message beside the report",
        "message beside a report of other work",
    ],
)
async def test_a_report_of_earlier_work_is_asked_for_by_whoever_began_the_work(
    tmp_path: Path, carried_by: str, opened_by: str
) -> None:
    context, asked = await _asked(tmp_path)
    try:
        led = opened_by.startswith("message")
        other = asked.model_copy(
            update={
                "origin": asked.origin.model_copy(
                    update={"operation_id": "other", "input_message_id": "a-report"}
                ),
                "admission_message_id": MessageId("other-admitted"),
                "communication_origin": None,
            }
        )
        # The first Inference began the work, and the later one reads its report.
        first, later = (other, asked) if led else (asked, other)
        code, claim = CodeRunId("asked-code"), MessageId("asked-claim")
        kind, body = {
            "settlement": (
                "code_run.settled",
                CodeRunSettlement(
                    claim=CodeRunClaim(
                        code_run_id=code, context_id=CONTEXT, claim_id=claim
                    ),
                    outcome=CodeRunOutcome.SUCCEEDED,
                ),
            ),
            "reminder": (
                "code_run.still_running",
                CodeRunStillRunning(
                    code_run_id=code,
                    context_id=CONTEXT,
                    claim_id=claim,
                    ordinal=1,
                    elapsed_seconds=600,
                ),
            ),
            "full context": (
                "inference.context_full",
                InferenceContextFull(
                    context_id=CONTEXT,
                    inference_origin=first.origin,
                    input_message_id=first.origin.input_message_id,
                    progress_chain="first",
                    maintenance_request_id=MessageId("maintenance"),
                    reason="The context is full.",
                ),
            ),
        }[carried_by]
        elsewhere = opened_by == "message beside a report of other work"
        inputs = [_taken("a-report", later, kind=kind, body=body)]
        if led:
            inputs.append(
                _taken("before", first, channel_id=_ELSEWHERE if elsewhere else _CHAT)
            )
        if opened_by == "report of two requests":
            inputs.append(_taken("another", first, channel_id=_ELSEWHERE))
        record = CodeRunRecord(
            seq=0,
            code_run_id=code,
            submitted_message_id=MessageId("asked-code-sent"),
            submitted_at=OccurredAt(1),
            origin=CodeRunOrigin.INFERENCE,
            inference_id=first.origin.operation_id,
            claim_id=claim,
        )
        await context.store.step(lambda tx: tx.put(other, record, *inputs))

        alone = opened_by in {"report", "message beside the report"}
        # Work that others may have asked for too waits on the Dashboard, and
        # the chat among them is told.
        assert await _who_is_asked(context, later) == (
            (_THERE, ()) if alone else (None, (_THERE,))
        )
    finally:
        await context.close()
