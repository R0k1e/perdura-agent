"""A Message code sent that never arrived is read by the next Inference."""

import json
from pathlib import Path

from helpers.context_store import CONTEXT
from helpers.conversation_rows import (
    AGENT,
    CHAT,
    channel_rows,
    endpoint_row,
    im_endpoint,
)
from helpers.damaged_rows import damaged_store_rows
from helpers.lived_context import LivedContext, open_lived_context
from helpers.message_sends import message_send
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.app.directory_rows import directory_facts
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    InferenceAdmission,
    InferenceExecution,
)
from perdura.kernel.context.configuration_rows import kept_configuration
from perdura.kernel.context.rows import INPUT, MESSAGE
from perdura.kernel.delivery.models import DeliveryError, DeliveryErrorCategory
from perdura.kernel.execution.inference_prompt import render_inference_prompt
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    RecordOperation,
)
from perdura.primitive.identities import ChannelId, MessageId, OccurredAt

_ROOM = ChannelId("room")
_REPORT = "report"


async def _fails_to_send(context: LivedContext) -> MessageId:
    """Code posted to a chat, and the provider refused the Message."""

    # Its request names a fact this log holds: the end is caused by it.
    send = message_send(_REPORT).model_copy(
        update={"request_message_id": MessageId("opened")}
    )
    await context.store.step(
        lambda tx: tx.put(
            endpoint_row(im_endpoint(CHAT, "slack", "team", "room")),
            *channel_rows(_ROOM, AGENT, CHAT),
            PostedCommunicationMessage(
                message_id=MessageId(_REPORT),
                channel_id=_ROOM,
                sender_endpoint_id=AGENT,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text="The report"
                ),
                occurred_at=OccurredAt(context.time),
                attachments=(),
                reply_to=None,
                origin=None,
                code_run_id=CodeRunId("r_reports"),
            ),
            send,
        )
    )
    error = DeliveryError(
        category=DeliveryErrorCategory.PROVIDER_REJECTION, detail="The chat was closed"
    )
    ended = MessageId("report:not-sent")
    await context.happens(
        RECORD_OPERATION,
        RecordOperation(
            operation_id=send.operation_id,
            occurred_at=OccurredAt(context.time + 1.0),
            end=OperationEnd(
                outcome=OperationOutcome.FAILED,
                error=SyscallError(
                    category=SyscallErrorCategory.EXTERNAL,
                    code=SyscallErrorCode(error.category.value),
                    developer=DeveloperDiagnostic(summary=error.detail),
                    agent_sentence="The Message was not sent.",
                    details=error.model_dump(mode="json"),
                ),
            ),
            end_message_id=ended,
        ),
    )
    held = await context.store.read(lambda rows: rows.get(INPUT, str(ended)))
    assert held is not None and held.claimed_by is None
    return ended


async def _input_text(context: LivedContext, admission: InferenceAdmission) -> str:
    rendered = await context.store.read(
        lambda rows: render_inference_prompt(
            rows,
            InferenceExecution(
                admission=admission,
                configuration=kept_configuration(rows, admission.configuration_ref),
            ),
            admission.origin,
        )
    )
    segments = rendered.snapshot.context_segments
    assert segments is not None
    line = segments.volatile.split("[Input]\n", 1)[1].splitlines()[0]
    json.loads(line)
    return line


async def test_older_damaged_message_does_not_hide_a_later_failure(
    tmp_path: Path,
) -> None:
    path = tmp_path / "context.db"
    context = await open_lived_context(path, context_id=CONTEXT)
    try:
        await context.store.step(
            lambda tx: tx.put(
                PostedCommunicationMessage(
                    message_id=MessageId("older"),
                    channel_id=_ROOM,
                    sender_endpoint_id=AGENT,
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text="Earlier"
                    ),
                    occurred_at=OccurredAt(context.time),
                    attachments=(),
                    reply_to=None,
                    origin=None,
                    code_run_id=CodeRunId("r_old"),
                )
            )
        )
        reader = await context.goes_on(await _fails_to_send(context))
        await context.concludes(reader)
        with damaged_store_rows(path, MESSAGE.name, keys=("older",)):
            (alert,) = await context.store.read(
                lambda rows: directory_facts(rows).alerts
            )
            assert alert.message_id == _REPORT
    finally:
        await context.close()


async def test_a_new_send_to_the_same_chat_supersedes_the_failure(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db", context_id=CONTEXT)
    try:
        reader = await context.goes_on(await _fails_to_send(context))
        await context.store.step(
            lambda tx: tx.put(
                PostedCommunicationMessage(
                    message_id=MessageId("retry"),
                    channel_id=_ROOM,
                    sender_endpoint_id=AGENT,
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text="Retry"
                    ),
                    occurred_at=OccurredAt(context.time),
                    attachments=(),
                    reply_to=None,
                    origin=None,
                    code_run_id=CodeRunId("r_retry"),
                ),
                message_send("retry", receipt="sent"),
            )
        )
        await context.concludes(reader)
        assert await context.store.read(lambda rows: directory_facts(rows).alerts) == ()
    finally:
        await context.close()


async def test_paused_personal_reports_unclaimed_failure_until_it_can_wake(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db", context_id=CONTEXT)
    try:
        await _fails_to_send(context)
        await context.pauses()
        (alert,) = await context.store.read(lambda rows: directory_facts(rows).alerts)
        assert alert.message_id == _REPORT and alert.delivery_failed
        await context.resumes()
        assert await context.store.read(lambda rows: directory_facts(rows).alerts) == ()
    finally:
        await context.close()


async def test_personal_reports_a_failed_send_after_the_agent_finishes(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db", context_id=CONTEXT)
    try:
        failed = await _fails_to_send(context)

        async def alerts():
            return await context.store.read(lambda rows: directory_facts(rows).alerts)

        assert await alerts() == ()
        reader = await context.goes_on(failed)
        assert await alerts() == ()
        await context.concludes(reader)
        (alert,) = await alerts()
        assert alert.message_id == _REPORT and alert.delivery_failed
    finally:
        await context.close()


async def test_a_failed_send_is_the_input_of_the_inference_it_wakes(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db", context_id=CONTEXT)
    try:
        failed = await _fails_to_send(context)
        text = await _input_text(context, await context.goes_on(failed))
        assert _REPORT in text and "The chat was closed" in text
        assert "call_settled" not in text
    finally:
        await context.close()


async def test_a_failed_send_is_named_beside_a_message(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "context.db", context_id=CONTEXT)
    try:
        failed = await _fails_to_send(context)
        asked = await context.hears("Did it arrive?")
        text = await _input_text(
            context, await context.answers(asked, claims=(failed,))
        )
        assert str(asked) in text and "The chat was closed" in text
    finally:
        await context.close()
