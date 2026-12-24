"""A Context needs an owner while something in it runs, waits or is due."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CONVERSATION_ROWS,
    agent_endpoint,
    channel_rows,
    code_call,
    endpoint_row,
    post,
    running_code,
)
from helpers.row_commands import commit
from helpers.work_rows import queued_inference, subscribes, work_item
from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import FireOrdinal
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.communication.models import MessageAddressing
from perdura.kernel.communication.shared_channels import (
    delegated_reply_command_id,
    newest_shared_messages,
    was_handed,
)
from perdura.kernel.context.code_run_state import (
    InferenceLifecycle,
    InferencePhase,
)
from perdura.kernel.context.context_sections import (
    ContextEntry,
    ContextSectionsHead,
    ContextSegment,
    MaintenanceRequest,
    StoredContextEntry,
)
from perdura.kernel.context.delegation_records import (
    DelegationOutcome,
    DelegationRecord,
)
from perdura.kernel.context.idle_rows import work_at_hand
from perdura.kernel.context.maintenance_rows import idle_maintenance
from perdura.kernel.context.rows import context_of
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
    SchedulePhase,
    SchedulePurpose,
    ScheduleRecord,
)
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.maintenance_round import idle_maintenance_inference_id
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    WorkItemId,
)
from pydantic import BaseModel

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.recovery")]

_OTHER = ContextId("context-2")


def _ended(name: str, phase: InferencePhase = InferencePhase.SUCCEEDED, **fields):
    return queued_inference(
        name,
        lifecycle=InferenceLifecycle(
            phase=phase,
            terminal_message_id=MessageId(f"{name}-ended"),
            settled_at=OccurredAt(5.0),
            failure=RunFailure(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="No answer."),
                exit_code=1,
                agent_sentence="The model did not answer.",
            )
            if phase is InferencePhase.FAILED
            else None,
        ),
        **fields,
    )


def _settled_call(name: str) -> NativeOperationRecord:
    return code_call(name, "web.fetch", {}).model_copy(
        update={
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.CANCELLED,
            "terminal_message_id": MessageId(f"{name}:ended"),
            "terminal_at": OccurredAt(2.0),
            "error": SyscallError(
                category=SyscallErrorCategory.VALIDATION,
                code=SyscallErrorCode("cancelled"),
                developer=DeveloperDiagnostic(summary="cancelled"),
                agent_sentence="cancelled",
                details={},
            ),
        }
    )


def _timer(**fields: object) -> ScheduleRecord:
    subscription = subscribes("rule", "item").subscription
    return ScheduleRecord.model_validate(
        {
            "schedule_id": "timer",
            "purpose": SchedulePurpose.EVENT_TIMER,
            "due_at": OccurredAt(9.0),
            "target": EventTimerTarget(
                purpose=SchedulePurpose.EVENT_TIMER,
                subscription_id=subscription.subscription_id,
                fire_ordinal=FireOrdinal(1),
            ),
            **fields,
        }
    )


def _delegation(outcome: DelegationOutcome | None = None) -> DelegationRecord:
    return DelegationRecord(
        delegation_id=MessageId("delegated"),
        receiver_context_id=_OTHER,
        work_item_id=WorkItemId("task"),
        request_message_id=MessageId("asked"),
        task="Do it",
        sent_at=OccurredAt(1.0),
        outcome=outcome,
    )


async def _posts(store: ContextStore, *posts: PostCommunicationMessage) -> None:
    for data in posts:
        await commit(
            store,
            MESSAGE_COMMANDS,
            POST_MESSAGE,
            data,
            command_id=f"post-{data.message_id}",
        )


async def _open(path: Path, *rows: BaseModel, **context: object) -> ContextStore:
    store = await open_context_store(path / "context.sqlite", *rows)
    if context:
        await store.step(lambda tx: tx.put(context_of(tx).model_copy(update=context)))
    return store


async def _work(store: ContextStore, *, wakes: bool = False) -> str | None:
    return await store.read(lambda rows: work_at_hand(rows, lambda _entry: wakes))


@pytest.mark.parametrize(
    ("kind", "unfinished", "finished"),
    [
        ("inference", queued_inference("one"), _ended("one")),
        ("code_run", running_code("one")[0], None),
        (
            "operation",
            code_call("one", "web.fetch", {}),
            _settled_call("one"),
        ),
        (
            "schedule",
            _timer(),
            _timer(phase=SchedulePhase.FIRED, fired_at=OccurredAt(9.0)),
        ),
        (
            "subscription",
            subscribes("rule", "item"),
            subscribes("rule", "item").model_copy(update={"cancelled": True}),
        ),
        (
            "work_item",
            work_item("item"),
            work_item("item", phase=WorkPhase.COMPLETED),
        ),
        (
            "delegation",
            _delegation(),
            _delegation(
                DelegationOutcome(
                    terminal_message_id=MessageId("done"), phase=WorkPhase.COMPLETED
                )
            ),
        ),
    ],
)
async def test_what_has_not_ended_needs_an_owner(
    tmp_path: Path, kind: str, unfinished: BaseModel, finished: BaseModel | None
) -> None:
    store = await _open(tmp_path, unfinished)
    assert await _work(store) == kind
    await store.step(
        lambda tx: tx.delete(unfinished) if finished is None else tx.put(finished)
    )
    assert await _work(store) is None
    await store.log.close()


async def test_only_an_input_that_wakes_needs_an_owner(tmp_path: Path) -> None:
    store = await _open(tmp_path, *CONVERSATION_ROWS, _ended("first"))
    assert await _work(store, wakes=True) is None
    await _posts(store, post("hello"))
    assert await _work(store, wakes=True) == "input"
    assert await _work(store) is None
    await store.step(
        lambda tx: tx.put(context_of(tx).model_copy(update={"paused": True}))
    )
    assert await _work(store, wakes=True) is None
    await store.log.close()


async def test_a_new_agent_with_a_task_has_to_begin(tmp_path: Path) -> None:
    store = await _open(
        tmp_path, layer=AgentRole.WORKSPACE, instructions="Watch the mail."
    )
    assert await _work(store) == "opening"
    await store.step(lambda tx: tx.put(_ended("first")))
    assert await _work(store) is None
    await store.log.close()


@pytest.mark.parametrize(
    ("action", "phase"),
    [
        (ContextControlAction.RESUME, InferencePhase.PAUSED),
        (ContextControlAction.RETRY, InferencePhase.FAILED),
    ],
)
async def test_what_a_person_asked_to_go_on_needs_an_owner_until_it_does(
    tmp_path: Path, action: ContextControlAction, phase: InferencePhase
) -> None:
    store = await _open(tmp_path, _ended("first", phase))
    assert await _work(store) is None
    await store.step(
        lambda tx: tx.put(
            context_of(tx).model_copy(
                update={
                    "control_action": action,
                    "control_inference_id": OperationId("first"),
                    "control_message_id": MessageId("go-on"),
                }
            )
        )
    )
    assert await _work(store) == "control"
    await store.step(
        lambda tx: tx.put(_ended("second", continued_from=OperationId("first")))
    )
    assert await _work(store) is None
    await store.log.close()


async def test_closing_needs_an_owner_and_closed_does_not(tmp_path: Path) -> None:
    store = await _open(
        tmp_path, queued_inference("one"), lifecycle=ContextLifecycle.CLOSING
    )
    assert await _work(store) == "closing"
    await store.step(
        lambda tx: tx.put(
            context_of(tx).model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
        )
    )
    assert await _work(store) is None
    await store.log.close()


async def test_idle_maintenance_waits_for_its_rest_and_runs_once(
    tmp_path: Path,
) -> None:
    tail = StoredContextEntry(
        segment=ContextSegment.TAIL,
        order=0,
        entry=ContextEntry(id="note", kind="note", text="x" * 100, version=1),
    )
    store = await _open(tmp_path, _ended("first"), tail)

    async def due(chars: int) -> object:
        return await store.read(
            lambda rows: idle_maintenance(rows, idle_seconds=60, min_tail_chars=chars)
        )

    assert await due(101) is None
    assert await due(100) == (MessageId("first-ended"), OccurredAt(65.0))
    urgent = MaintenanceRequest(
        request_id=MessageId("asked"), reason="Full", at=OccurredAt(6.0), urgent=True
    )
    await store.step(
        lambda tx: tx.put(ContextSectionsHead(seeded=True, requests=(urgent,)))
    )
    assert await due(101) == (MessageId("asked"), OccurredAt(6.0))
    ran = idle_maintenance_inference_id(CONTEXT, MessageId("asked"))
    await store.step(
        lambda tx: tx.put(_ended(str(ran), InferencePhase.FAILED, maintenance=True))
    )
    assert await due(101) is None
    await store.log.close()


async def test_the_newest_shared_message_says_what_a_receiver_is_owed(
    tmp_path: Path,
) -> None:
    shared = ChannelId("shared")
    store = await _open(
        tmp_path,
        *CONVERSATION_ROWS,
        endpoint_row(agent_endpoint(_OTHER)),
        *channel_rows(shared, AGENT, context_endpoint_id(_OTHER)),
    )
    assert await store.read(newest_shared_messages) == ()
    await _posts(
        store,
        post("private", sender=AGENT),
        post("first", sender=AGENT, channel_id=shared),
        post("second", sender=AGENT, channel_id=shared, at=3.0),
        post(
            "noise",
            sender=AGENT,
            channel_id=shared,
            at=4.0,
            addressing=MessageAddressing.AMBIENT,
        ),
    )
    newest = await store.read(newest_shared_messages)
    assert newest == ((_OTHER, MessageId("second")),)

    async def handed(message_id: str) -> bool:
        return await store.read(
            lambda rows: was_handed(rows, _OTHER, MessageId(message_id))
        )

    # This Context as the receiver: a copy, its own task, a reply it shows.
    assert await handed("second")
    assert not await handed("asked")
    await store.step(lambda tx: tx.put(_delegation()))
    assert await handed("asked")
    assert not await handed("reply")
    shown = derive_message_id(
        delegated_reply_command_id(_OTHER, MessageId("reply"), CONTEXT), 0
    )
    await _posts(store, post(str(shown), sender=AGENT))
    assert await handed("reply")
    await store.log.close()
