"""A Context needs an owner while something in it runs, waits or is due."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.conversation_rows import (
    CONVERSATION_ROWS,
    code_call,
    post,
    running_code,
)
from helpers.inbox_entries import inbox_entry
from helpers.row_commands import commit
from helpers.work_rows import completes, queued_inference, subscribes, work_item
from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.python_value import PythonValueId
from perdura.abi.execution.source_version import SourceVersion, SourceVersionKind
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.plugin.events import FireOrdinal
from perdura.abi.plugin.resource import ResourceDigest
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.context.code_run_state import (
    INFERENCE_CONTEXT_FULL,
    CodeRunId,
    InferenceContextFull,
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
from perdura.kernel.context.current_state_records import SourceVersionReader
from perdura.kernel.context.delegation_records import (
    Delegation,
    DelegationOutcome,
)
from perdura.kernel.context.idle_rows import (
    RECORD_KINDS,
    UNFINISHED_ROWS,
    awaits_nothing,
    work_at_hand,
)
from perdura.kernel.context.maintenance_rows import (
    idle_maintenance,
    maintenance_to_start,
)
from perdura.kernel.context.rows import (
    CODE_RUN_CLAIM,
    CONTEXT_KINDS,
    MESSAGE,
    PENDING_FIRING,
    context_of,
)
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
    SchedulePhase,
    SchedulePurpose,
    ScheduleRecord,
)
from perdura.kernel.context.section_rows import read_sections
from perdura.kernel.context.value_index import StoredValue, ValueKind
from perdura.kernel.context.work.commands import COMPLETE_WORK
from perdura.kernel.context.work.item_rows import WORK_COMMANDS
from perdura.kernel.context.work.records import WorkPhase, WorkReturn
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.maintenance_round import idle_maintenance_inference_id
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    WorkItemId,
)
from pydantic import BaseModel

pytestmark = pytest.mark.anyio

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


def _delegation(outcome: DelegationOutcome | None = None) -> Delegation:
    return Delegation(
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
            command_id=f"post-{data.message.message_id}",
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
        (
            "code_run_record",
            running_code("one")[2],
            running_code("one")[2].model_copy(update={"settled_at": OccurredAt(5.0)}),
        ),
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


def test_every_kind_of_row_is_a_record_or_can_be_work() -> None:
    """A kind named nowhere would keep each Context that holds one awake."""

    # Any row of these is work: it is deleted once an owner has finished it.
    always_work = {CODE_RUN_CLAIM.name, PENDING_FIRING.name}
    named = [*RECORD_KINDS, *UNFINISHED_ROWS, *always_work]
    assert sorted(named) == sorted(kind.name for kind in CONTEXT_KINDS)


async def test_a_submission_of_settled_code_needs_no_owner(tmp_path: Path) -> None:
    submission, _claim, record = running_code("one")
    settled = record.model_copy(update={"settled_at": OccurredAt(5.0)})
    store = await _open(tmp_path, submission, settled)

    assert await _work(store) is None
    assert await store.read(awaits_nothing)
    await store.log.close()


async def test_what_code_left_behind_needs_no_owner(tmp_path: Path) -> None:
    store = await _open(
        tmp_path,
        StoredValue(
            kind=ValueKind.PYTHON_VALUE,
            python_value_id=PythonValueId("2" * 64),
            digest=ResourceDigest("0" * 64),
        ),
        SourceVersionReader(
            source="notes.md",
            version=SourceVersion(kind=SourceVersionKind.DIGEST, value="1" * 64),
            code_run_id=CodeRunId("one"),
        ),
    )
    assert await _work(store) is None
    await store.log.close()


async def test_work_that_ended_needs_no_owner(tmp_path: Path) -> None:
    store = await _open(tmp_path, work_item("item"))
    assert await _work(store) == "work_item"
    await commit(
        store,
        WORK_COMMANDS,
        COMPLETE_WORK,
        completes("item", "done", returned=WorkReturn(value="kept")),
        command_id="done",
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


async def test_how_full_the_tail_is_is_known_without_its_messages(
    tmp_path: Path,
) -> None:
    store = await _open(tmp_path, *CONVERSATION_ROWS)
    for name in ("one", "two"):
        await commit(store, MESSAGE_COMMANDS, POST_MESSAGE, post(name), command_id=name)
    tail = (await store.read(read_sections)).tail
    shown = sum(len(entry.text) for entry in tail)
    assert len(tail) == 2
    await store.step(
        lambda tx: (
            tx.put(_ended("first")),
            # What a row no longer holds cannot be read.
            tx.delete(*tx.all(MESSAGE)),
        )
    )

    async def due(chars: int) -> object:
        return await store.read(
            lambda rows: idle_maintenance(rows, idle_seconds=60, min_tail_chars=chars)
        )

    assert await due(shown + 1) is None
    assert await due(shown) == (MessageId("first-ended"), OccurredAt(65.0))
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


async def test_former_work_counts_once_an_inference_has_read_it(
    tmp_path: Path,
) -> None:
    def tail(order: int, kind: str) -> StoredContextEntry:
        return StoredContextEntry(
            segment=ContextSegment.TAIL,
            order=order,
            entry=ContextEntry(id=kind, kind=kind, text="x" * 100, version=1),
        )

    former = _ended("former")
    store = await _open(
        tmp_path,
        former.model_copy(
            update={"origin": former.origin.model_copy(update={"run_id": RunId("run")})}
        ),
        tail(0, "message"),
        tail(1, "code"),
        tail(2, "settlement"),
    )

    async def due(chars: int) -> object:
        return await store.read(
            lambda rows: idle_maintenance(rows, idle_seconds=60, min_tail_chars=chars)
        )

    assert await due(101) is None
    assert await due(100) == (MessageId("former-ended"), OccurredAt(65.0))
    await store.step(lambda tx: tx.put(_ended("read")))
    assert await due(300) == (MessageId("read-ended"), OccurredAt(65.0))
    await store.log.close()


async def test_maintenance_waits_for_code_unless_work_waits_for_it(
    tmp_path: Path,
) -> None:
    asked = MessageId("asked")
    urgent = MaintenanceRequest(
        request_id=asked, reason="Full", at=OccurredAt(6.0), urgent=True
    )
    store = await _open(
        tmp_path,
        _ended("first"),
        ContextSectionsHead(seeded=True, requests=(urgent,)),
    )

    async def due() -> object:
        return await store.read(
            lambda rows: maintenance_to_start(rows, idle_seconds=60, min_tail_chars=1)
        )

    assert await due() == (asked, OccurredAt(6.0))
    submitted, _claim, record = running_code("one")
    await store.step(lambda tx: tx.put(submitted, record))
    assert await due() is None
    full = InferenceContextFull(
        context_id=CONTEXT,
        inference_origin=_ended("first").origin,
        input_message_id=MessageId("input"),
        progress_chain="inference:first",
        progress_limited=False,
        maintenance_request_id=asked,
        reason="Full",
    )
    entry = inbox_entry(
        MessageId("full"), source_context_id=CONTEXT, name=INFERENCE_CONTEXT_FULL
    )
    waits = entry.model_copy(
        update={
            "frame": entry.frame.model_copy(
                update={"payload": full.model_dump(mode="json")}
            )
        }
    )
    await store.step(lambda tx: tx.put(waits))
    assert await due() == (asked, OccurredAt(6.0))
    # Neither a paused Context nor one with a live Inference starts any.
    await store.step(lambda tx: tx.put(queued_inference("second")))
    assert await due() is None
    await store.log.close()
