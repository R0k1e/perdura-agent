"""Native Context change-line values, audience, wake and projection contracts."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_store import SOURCE
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    ContextMetadataChangeLine,
    PluginChangeLine,
    PluginChangeScope,
    WorkChangeCause,
    WorkChangeLine,
    WorkChangeTransition,
    context_changed_messages,
)
from perdura.kernel.context.code_run_definitions import INFERENCE_REQUEST_RECORDED
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.control_commands import change_metadata
from perdura.kernel.context.inference_admission import INFERENCE_TERMINATED
from perdura.kernel.context.interrupted_request import OpenModelRequest
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    CONTEXT_METADATA_CHANGED,
    ChangeContextMetadata,
    ContextMetadataChanged,
)
from perdura.kernel.context.rows import (
    INFERENCE,
    INPUT,
    ContextTransaction,
    context_record,
)
from perdura.kernel.context.work.commands import (
    COMPLETE_WORK,
    CREATE_WORK,
    START_WORK,
)
from perdura.kernel.context.work.messages import (
    WORK_COMPLETED,
    WORK_STARTED,
)
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
    WorkStarted,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.execution.provider_calls import InterruptedCall
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    PluginName,
    RuntimeComponentId,
    WorkItemId,
)
from pydantic import BaseModel, ValidationError

_OWNER = ContextId("task-line-owner")
_ITEM = WorkItemId("work-line-item")
_GOAL = "Draft the release note"


def _message(name: MessageName, data: BaseModel, *, message_id: str) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:job-change"),
            ),
            at=OccurredAt(1.0),
        ),
        data=data,
    )


async def _stated(context: LivedContext, after: LogPosition) -> list[Message]:
    return [
        message
        for _position, _version, message in await context.store.log.read_after(
            after, limit=100
        )
    ]


async def _lines(context: LivedContext, message_id: str) -> list[WorkChangeLine]:
    """The Work lines told with one fact of a Work Command."""

    found = await context.store.log.get(MessageId(message_id))
    assert found is not None
    change = found[2].data.context_change
    return [line for line in change.lines if isinstance(line, WorkChangeLine)]


async def _creates(
    context: LivedContext, origin: WorkItemOrigin = WorkItemOrigin.AGENT
) -> None:
    await context.happens(
        CREATE_WORK,
        CreateWorkItem(
            work_item_id=_ITEM,
            context_id=context.store.context_id,
            goal=_GOAL,
            initial_refs=(MessageId("instruction"),),
            origin=origin,
            message_id=MessageId("created"),
            occurred_at=OccurredAt(context.time),
        ),
    )


async def _completes(context: LivedContext) -> None:
    await context.happens(
        COMPLETE_WORK,
        CompleteWorkItem(
            work_item_id=_ITEM,
            message_id=MessageId("completed"),
            occurred_at=OccurredAt(context.time),
        ),
    )


async def _reopens(context: LivedContext) -> None:
    await context.happens(
        START_WORK,
        StartWorkItem(
            work_item_id=_ITEM,
            message_id=MessageId("started"),
            occurred_at=OccurredAt(context.time),
        ),
    )


async def test_a_work_line_leaves_the_goal_to_the_item_its_fact_names(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    await _creates(context, WorkItemOrigin.MAINTENANCE)
    await _completes(context)
    await _reopens(context)

    told = [
        (line.transition, line.owner_context_id)
        for name in ("created", "started")
        for line in await _lines(context, name)
    ]

    owner = context.store.context_id
    assert told == [
        (WorkChangeTransition.CREATED, owner),
        (WorkChangeTransition.STARTED, owner),
    ]
    for name, changes in (("created", 1), ("started", 0)):
        found = await context.store.log.get(MessageId(name))
        assert found is not None
        assert found[2].data.model_dump_json().count(_GOAL) == changes
    await context.close()


def _metadata(context_id: ContextId, revision: int, **changed: object):
    return ChangeContextMetadata.model_validate(
        {
            "context_id": context_id,
            "expected_revision": revision,
            "message_id": MessageId("metadata-native"),
            "occurred_at": OccurredAt(3),
            "source": SOURCE,
            **changed,
        }
    )


async def test_only_a_goal_revision_records_the_open_model_request(
    tmp_path: Path,
) -> None:
    stated: dict[str, list[str]] = {}
    for label, changed in (
        ("revised", {"instructions": "Draft the announcement"}),
        ("renamed", {"title": "Renamed"}),
    ):
        context = await open_lived_context(tmp_path / f"{label}.db")
        answering = await context.answers(await context.hears("Draft the note"))
        record = await context.store.read(context_record)
        before = await context.store.log.high_water()

        def change(
            tx: ContextTransaction,
            data=changed,
            record=record,
            asked=answering,
        ) -> None:
            tx.open_request = OpenModelRequest(
                origin=asked.origin,
                turn=0,
                requested_at=OccurredAt(3),
                interrupted=InterruptedCall(usage=None),
            )
            change_metadata(tx, _metadata(record.context_id, record.revision, **data))

        await context.store.step(change)
        # The last fact is the one the test store states beside its writes.
        *told, _ = await _stated(context, before)
        stated[label] = [str(message.meta.name) for message in told]
        await context.close()

    assert stated["revised"] == [
        str(CONTEXT_METADATA_CHANGED),
        str(INFERENCE_REQUEST_RECORDED),
        str(INFERENCE_TERMINATED),
    ]
    assert stated["renamed"] == [str(CONTEXT_METADATA_CHANGED)]


async def test_unchanged_instructions_are_refused_and_a_title_only_fact_stays_unpublished(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")

    async def retitle(title: str, message_id: str) -> ContextMetadataChanged:
        record = await context.store.read(context_record)
        await context.happens(
            CHANGE_CONTEXT_METADATA,
            _metadata(
                record.context_id,
                record.revision,
                title=title,
                message_id=MessageId(message_id),
            ),
        )
        found = await context.store.log.get(MessageId(message_id))
        assert found is not None
        fact = found[2].data
        assert isinstance(fact, ContextMetadataChanged)
        return fact

    async def instruct(instructions: str) -> None:
        await context.store.step(
            lambda tx: tx.put(
                tx.context.model_copy(update={"instructions": instructions})
            )
        )

    await instruct(_GOAL)
    record = await context.store.read(context_record)
    with pytest.raises(ContextCommandRefused, match="unchanged"):
        await context.happens(
            CHANGE_CONTEXT_METADATA,
            _metadata(record.context_id, record.revision, instructions=_GOAL),
        )
    title_only = await retitle("Renamed", "title-only")
    assert title_only.instructions == _GOAL
    assert title_only.previous_instructions is None
    await instruct("")
    title_on_empty = await retitle("My assistant", "title-on-empty")
    assert title_on_empty.instructions == ""
    assert title_on_empty.previous_instructions is None
    await context.close()


async def test_a_new_title_alone_neither_stops_nor_wakes_the_agent(
    tmp_path: Path,
) -> None:
    lived = await open_lived_context(tmp_path / "domain.db")
    answering = await lived.answers(await lived.hears("Draft the note"))
    record = await lived.store.read(context_record)

    await lived.happens(
        CHANGE_CONTEXT_METADATA,
        ChangeContextMetadata(
            context_id=record.context_id,
            expected_revision=record.revision,
            title="Renamed",
            message_id=MessageId("renamed"),
            occurred_at=OccurredAt(lived.time),
            source=SOURCE,
        ),
    )

    assert (await lived.store.read(context_record)).title == "Renamed"
    (held,) = await lived.store.read(lambda rows: rows.all(INFERENCE))
    assert held.lifecycle == answering.lifecycle
    waiting = await lived.store.read(lambda rows: rows.all(INPUT))
    assert MessageId("renamed") not in {entry.message_id for entry in waiting}
    await lived.close()


def test_lines_of_one_fact_must_address_the_same_audience() -> None:
    with pytest.raises(ValidationError, match="same audience"):
        ContextChanged(
            lines=(
                ContextMetadataChangeLine(),
                PluginChangeLine(
                    plugin=PluginName("im"),
                    scope=PluginChangeScope.TASK,
                    context_id=_OWNER,
                ),
            )
        )


def test_no_summarised_change_mints_no_fact_and_the_id_is_derived_once() -> None:
    started = _message(
        WORK_STARTED,
        WorkStarted(work_item_id=_ITEM),
        message_id="work-started-idempotent",
    )
    lines = (
        WorkChangeLine(
            transition=WorkChangeTransition.STARTED,
            owner_context_id=_OWNER,
        ),
    )

    assert context_changed_messages((started,), ()) == ()
    first = context_changed_messages((started,), lines)
    second = context_changed_messages((started,), lines)
    assert len(first) == 1
    assert first[0].meta.id == second[0].meta.id
    assert first[0].meta.caused_by == started.meta.id
    assert first[0].meta.at == started.meta.at
    assert first[0].meta.name == CONTEXT_CHANGED


@pytest.mark.parametrize(
    ("origin", "expected"),
    [
        (WorkItemOrigin.AGENT, WorkChangeCause.OWNER_CALL),
        (WorkItemOrigin.RUNTIME, WorkChangeCause.RUNTIME),
        (WorkItemOrigin.MAINTENANCE, WorkChangeCause.RUNTIME),
    ],
)
async def test_a_create_line_is_caused_by_whoever_the_work_item_says_created_it(
    tmp_path: Path, origin: WorkItemOrigin, expected: WorkChangeCause
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")

    await _creates(context, origin)

    (line,) = await _lines(context, "created")
    assert line.cause is expected
    await context.close()


@pytest.mark.parametrize("name", [WORK_STARTED, WORK_COMPLETED])
async def test_a_start_or_completion_of_an_earlier_item_is_the_owners_own_call(
    tmp_path: Path, name: MessageName
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    await _creates(context, WorkItemOrigin.RUNTIME)
    await _completes(context)
    if name == WORK_STARTED:
        await _reopens(context)

    lines = await _lines(context, "started" if name == WORK_STARTED else "completed")

    assert [line.cause for line in lines] == [WorkChangeCause.OWNER_CALL]
    await context.close()


def test_a_native_line_without_cause_defaults_to_runtime() -> None:
    recorded = {
        "kind": "work",
        "transition": "started",
        "owner_context_id": str(_OWNER),
    }

    line = WorkChangeLine.model_validate(recorded)

    assert line.cause is WorkChangeCause.RUNTIME


def test_lines_of_one_fact_must_share_one_cause() -> None:
    with pytest.raises(ValidationError, match="same cause"):
        ContextChanged(
            lines=(
                WorkChangeLine(
                    transition=WorkChangeTransition.STARTED,
                    owner_context_id=_OWNER,
                    cause=WorkChangeCause.OWNER_CALL,
                ),
                WorkChangeLine(
                    transition=WorkChangeTransition.CREATED,
                    owner_context_id=_OWNER,
                    cause=WorkChangeCause.RUNTIME,
                ),
            )
        )
