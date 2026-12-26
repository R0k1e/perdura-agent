"""An input is claimed by one consumer, given back unread, and then ended."""

from functools import partial
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, SOURCE, ContextStore, open_context_store
from helpers.rows_read import record_rows_read
from helpers.work_rows import queued_inference
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import Message, MessageAuthority, MessageMeta
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.abi.tool.communication_message import AWAIT_MESSAGE_REPLY
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunId,
    InferencePhase,
)
from perdura.kernel.context.inference_commands import end_lifecycle
from perdura.kernel.context.rows import (
    CODE_RUN_CLAIM,
    INPUT,
    OPERATION,
    ContextTransaction,
)
from perdura.kernel.execution.current_state_rows import (
    StateReading,
    current_state_entries,
)
from perdura.kernel.inbox.claims import (
    claimed_answer,
    end_inputs,
    receive_input,
    release_answer,
    take_awaited_input,
    take_past_agent,
)
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.inbox.request_source import RequestSource, RequestSourceKind
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import (
    ChannelId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    SchemaVersion,
)

_CHANNEL = ChannelId("channel-1")
_SUBSCRIPTION = InputClaim(kind=InputClaimKind.SUBSCRIPTION, consumer_id="rule-1")
_YES = TextMessageContent(kind=MessageContentKind.TEXT, text="yes")
_QUESTION = MessageId("question")


def _claim(name: str) -> CodeRunClaim:
    return CodeRunClaim(
        code_run_id=CodeRunId(f"run-{name}"),
        context_id=CONTEXT,
        claim_id=MessageId(f"claim-{name}"),
    )


def _wait(name: str) -> NativeOperationRecord:
    """Code that awaits the reply to one sent message."""

    return NativeOperationRecord(
        operation_id=OperationId(f"wait-{name}"),
        context_id=CONTEXT,
        run_id=None,
        origin=CodeRunOperationOrigin(claim_message_id=MessageId(f"claim-{name}")),
        request=SyscallRequest(
            name=SyscallName(AWAIT_MESSAGE_REPLY),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"message_id": "question"},
        ),
        request_message_id=MessageId(f"wait-{name}:requested"),
        requested_at=OccurredAt(1.0),
        deadline_at=None,
        phase=OperationPhase.EXECUTING,
        host_handle_source_operation_id=None,
    )


def _receive(
    tx: ContextTransaction,
    name: str,
    *,
    content: TextMessageContent | InteractionResponseContent = _YES,
    reply_to: MessageId = _QUESTION,
) -> None:
    posted = PostedCommunicationMessage(
        message_id=MessageId(name),
        channel_id=_CHANNEL,
        sender_endpoint_id=dashboard_endpoint_id(CONTEXT),
        content=content,
        attachments=(),
        reply_to=reply_to,
        occurred_at=OccurredAt(2.0),
        origin=None,
    )
    tx.put(posted)
    receive_input(
        tx,
        Message(
            meta=MessageMeta(
                id=posted.message_id,
                name=MESSAGE_POSTED,
                source=SOURCE,
                at=posted.occurred_at,
            ),
            data=posted,
        ),
        position=LogPosition(9),
        schema_version=SchemaVersion(1),
        goes_on_from=RequestSource(kind=RequestSourceKind.MESSAGE, key=name),
        channel_id=_CHANNEL,
    )


async def _entry(store: ContextStore, name: str) -> InboxEntry:
    entry = await store.read(lambda rows: rows.get(INPUT, name))
    assert entry is not None
    return entry


def _failed(wait: NativeOperationRecord) -> NativeOperationRecord:
    return wait.model_copy(
        update={
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.CANCELLED,
            "terminal_message_id": MessageId(f"{wait.operation_id}:ended"),
            "terminal_at": OccurredAt(3.0),
            "error": SyscallError(
                category=SyscallErrorCategory.VALIDATION,
                code=SyscallErrorCode("cancelled"),
                developer=DeveloperDiagnostic(summary="cancelled"),
                agent_sentence="cancelled",
                details={},
            ),
        }
    )


async def test_waiting_code_takes_an_answer_whichever_comes_first(tmp_path) -> None:
    store = await open_context_store(
        tmp_path / "domain.db", _claim("a"), _claim("b"), _wait("a")
    )

    await store.step(lambda tx: _receive(tx, "first"))
    first = await _entry(store, "first")
    assert first.claimed_by == InputClaim(
        kind=InputClaimKind.CODE, consumer_id="wait-a"
    )

    # The only wait has its answer, so the next one waits for a consumer.
    await store.step(lambda tx: _receive(tx, "second"))
    assert (await _entry(store, "second")).claimed_by is None

    def begins(tx: ContextTransaction) -> None:
        tx.put(_wait("b"))
        take_awaited_input(tx, _wait("b"))

    await store.step(begins)
    second = await _entry(store, "second")
    assert second.claimed_by is not None
    assert second.claimed_by.consumer_id == "wait-b"
    await store.log.close()


async def test_an_answer_nobody_read_goes_to_the_next_wait(tmp_path) -> None:
    store = await open_context_store(
        tmp_path / "domain.db", _claim("a"), _claim("b"), _wait("a")
    )
    await store.step(lambda tx: _receive(tx, "answer"))

    def moves(tx: ContextTransaction) -> None:
        tx.put(_wait("b"))
        tx.put(_failed(_wait("a")))
        release_answer(tx, _wait("a"))

    await store.step(moves)

    answer = await store.read(lambda rows: rows.where(INPUT, "claimed_by", "wait-b"))
    assert [entry.message_id for entry in answer] == ["answer"]
    await store.log.close()


async def test_an_input_ends_with_the_code_that_read_it(tmp_path) -> None:
    store = await open_context_store(tmp_path / "domain.db", _claim("a"), _wait("a"))
    await store.step(lambda tx: _receive(tx, "answer"))
    found: list[PostedCommunicationMessage | None] = []

    def call_ends(tx: ContextTransaction) -> None:
        found.append(claimed_answer(tx, OperationId("wait-a")))
        tx.put(_failed(_wait("a")))
        end_inputs(tx)

    await store.step(call_ends)
    assert found[0] is not None and found[0].message_id == "answer"
    # Its code still runs, so its settlement can still give the answer back.
    assert not (await _entry(store, "answer")).ended

    def code_ends(tx: ContextTransaction) -> None:
        tx.delete(tx.get(CODE_RUN_CLAIM, "claim-a"))
        end_inputs(tx)

    await store.step(code_ends)
    assert (await _entry(store, "answer")).ended
    assert await store.read(lambda rows: rows.where(INPUT, "live", "1")) == ()
    assert await store.read(lambda rows: rows.where(OPERATION, "open", "1")) == ()
    await store.log.close()


async def test_the_next_turn_tells_what_was_taken_past_the_agent(tmp_path) -> None:
    """One turn's prompt was written without what was taken while it was open."""

    store = await open_context_store(tmp_path / "domain.db")
    await store.step(lambda tx: _receive(tx, "mail"))

    def take(tx: ContextTransaction) -> None:
        tx.put(queued_inference("open"))
        entry = tx.get(INPUT, "mail")
        assert entry is not None
        take_past_agent(tx, entry, _SUBSCRIPTION)

    def end(tx: ContextTransaction, name: str, phase: InferencePhase) -> None:
        end_lifecycle(
            tx,
            queued_inference(name),
            phase,
            fact_id=MessageId(f"{name}-ended"),
            at=OccurredAt(50.0),
        )

    async def told() -> tuple[str, ...]:
        shown = await store.read(lambda rows: current_state_entries(StateReading(rows)))
        return tuple(
            name for entry in shown if entry.id == "routed" for name in entry.sources
        )

    await store.step(take)
    taken = await _entry(store, "mail")
    assert taken.claimed_by == _SUBSCRIPTION
    assert taken.ended
    for name, phase in (
        ("open", InferencePhase.SUCCEEDED),
        ("paused", InferencePhase.PAUSED),
    ):
        await store.step(partial(end, name=name, phase=phase))
        assert await told() == ("mail",)
    await store.step(partial(end, name="next", phase=InferencePhase.SUCCEEDED))
    assert await told() == ()
    await store.log.close()


async def test_a_long_mailbox_is_taken_and_told_by_what_is_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A subscription may take thousands of mails between two turns."""

    path = tmp_path / "domain.db"
    store = await open_context_store(path)
    seen = record_rows_read(monkeypatch)

    def take(tx: ContextTransaction, name: str) -> None:
        entry = tx.get(INPUT, name)
        assert entry is not None
        take_past_agent(tx, entry, _SUBSCRIPTION)

    async def takes(number: int) -> tuple[dict[str, int], dict[str, int], str]:
        name = f"mail-{number}"
        await store.step(partial(_receive, name=name))
        seen.take(path)
        await store.step(partial(take, name=name))
        taking = seen.take(path)
        shown = await store.read(lambda rows: current_state_entries(StateReading(rows)))
        (told,) = (entry.text for entry in shown if entry.id == "routed")
        return taking, seen.take(path), told

    first = await takes(0)
    for number in range(1, 40):
        last = await takes(number)
    assert last[0] == first[0]
    assert last[1][INPUT.name] == 5
    assert "subscription rule-1: 40" in last[2]
    assert "mail-39" in last[2]
    assert "mail-34" not in last[2]
    await store.log.close()


def _command(name: str) -> NativeOperationRecord:
    """A command in flight that the code of `name` started."""

    wait = _wait(name)
    return wait.model_copy(
        update={
            "operation_id": OperationId("command"),
            "request": wait.request.model_copy(
                update={"name": SyscallName("shell.invocation"), "arguments": {}}
            ),
            "request_message_id": MessageId("command:requested"),
        }
    )


def _read(name: str) -> NativeOperationRecord:
    """Code that awaits the command by reading its result."""

    wait = _wait(name)
    return wait.model_copy(
        update={
            "request": wait.request.model_copy(
                update={
                    "name": SyscallName("operation.result.read"),
                    "arguments": {"operation_id": "command"},
                }
            )
        }
    )


def _answer_card(tx: ContextTransaction, card_id: str, answer_id: str) -> None:
    """The person answers a card that names the command."""

    card = PostedCommunicationMessage(
        message_id=MessageId(card_id),
        channel_id=_CHANNEL,
        sender_endpoint_id=context_endpoint_id(CONTEXT),
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=CONTEXT,
            run_id=None,
            request=ApprovalRequest(
                goal_epoch=1,
                intent=InteractionIntent.APPROVAL,
                title="Reach a host",
                permissions=(
                    PermissionRequest(
                        requirements=(
                            PermissionRequirement(
                                object=ContextPermissionObject(
                                    instance_id=LOCAL_INSTANCE_ID, context_id=CONTEXT
                                ),
                                level=PermissionLevel.READ,
                            ),
                        ),
                        reason="Reach a host",
                    ),
                ),
            ),
            in_flight_operation_id=OperationId("command"),
        ),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(1.5),
        origin=None,
    )
    answer = InteractionResponseContent(
        kind=MessageContentKind.INTERACTION_RESPONSE,
        response=ApprovalResponse(
            intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.APPROVE
        ),
    )
    tx.put(card)
    _receive(tx, answer_id, content=answer, reply_to=card.message_id)


async def test_a_command_in_flight_takes_the_answers_to_its_cards(tmp_path) -> None:
    """Its code lives, so no answer goes to the model, even if the command fails."""

    store = await open_context_store(tmp_path / "domain.db", _claim("a"), _command("a"))

    def answered(tx: ContextTransaction) -> None:
        _answer_card(tx, "card-1", "first")
        _answer_card(tx, "card-2", "second")
        tx.put(_failed(_command("a")))
        release_answer(tx, _command("a"))

    await store.step(answered)
    taken = await store.read(lambda rows: rows.where(INPUT, "claimed_by", "command"))
    assert {str(entry.message_id) for entry in taken} == {"first", "second"}
    await store.log.close()


async def test_code_that_reads_a_command_takes_the_answer_to_its_card(tmp_path) -> None:
    """The code that started it ended; when the reader leaves, the model has it."""

    store = await open_context_store(
        tmp_path / "domain.db", _claim("b"), _command("a"), _read("b")
    )
    await store.step(lambda tx: _answer_card(tx, "card-1", "answer"))
    claimed = (await _entry(store, "answer")).claimed_by
    assert claimed is not None and claimed.consumer_id == "wait-b"

    def leaves(tx: ContextTransaction) -> None:
        tx.put(_failed(_read("b")))
        release_answer(tx, _read("b"))

    await store.step(leaves)
    assert (await _entry(store, "answer")).claimed_by is None
    await store.log.close()
