"""WorkItems remain Context commitments across independent code settlement."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    RESULT_VERSION,
    WORK_ITEM,
    context_record,
)
from perdura.kernel.context.work.commands import (
    COMPLETE_WORK,
    CREATE_WORK,
    UPDATE_WORK,
)
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
    CreateWorkItem,
    UpdateWorkItem,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase
from perdura.kernel.messaging.command_refusal import CommandDecisionRefused
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    WorkItemId,
)
from pydantic import ValidationError


def _creation(context: LivedContext, identity: str, **fields: object) -> CreateWorkItem:
    return CreateWorkItem.model_validate(
        {
            "work_item_id": WorkItemId(identity),
            "context_id": context.store.context_id,
            "goal": "Investigate",
            "initial_refs": (MessageId("instruction"),),
            "origin": WorkItemOrigin.AGENT,
            "message_id": MessageId(f"{identity}-created"),
            "occurred_at": OccurredAt(context.time),
            **fields,
        }
    )


async def _work_item(context: LivedContext, identity: str) -> WorkItemRecord:
    item = await context.store.read(lambda rows: rows.get(WORK_ITEM, identity))
    assert item is not None
    return item


@pytest.mark.anyio
async def test_context_work_completion_does_not_settle_run_or_submit_result(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "work.db")
    try:
        await context.runs("running")
        await context.happens(
            CREATE_WORK,
            _creation(context, "plan", done_when=("Evidence is recorded",)),
        )
        before = await context.store.read(
            lambda rows: (context_record(rows), rows.all(CODE_RUN_RECORD))
        )
        await context.happens(
            COMPLETE_WORK,
            CompleteWorkItem(
                work_item_id=WorkItemId("plan"),
                message_id=MessageId("completed"),
                occurred_at=OccurredAt(context.time),
            ),
        )
        item = await _work_item(context, "plan")
        assert item.context_id == context.store.context_id
        assert item.phase is WorkPhase.COMPLETED
        assert item.refs[0].message_id == MessageId("instruction")
        record, code = await context.store.read(
            lambda rows: (context_record(rows), rows.all(CODE_RUN_RECORD))
        )
        assert code == before[1]
        assert code[0].settled_at is None
        assert not await context.store.read(lambda rows: rows.all(RESULT_VERSION))
        assert record == before[0]
    finally:
        await context.close()


def test_work_creation_requires_explicit_references() -> None:
    with pytest.raises(ValidationError) as error:
        CreateWorkItem.model_validate(
            {
                "work_item_id": "work-1",
                "context_id": "context-1",
                "goal": "Ship it",
                "origin": "agent",
                "message_id": "instruction",
                "occurred_at": 1,
            }
        )
    assert [row["loc"] for row in error.value.errors()] == [("initial_refs",)]


@pytest.mark.anyio
async def test_work_creation_refuses_foreign_provenance(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "work.db")
    try:
        untouched = await context.store.everything()
        with pytest.raises(CommandDecisionRefused) as refusal:
            await context.happens(
                CREATE_WORK,
                _creation(
                    context,
                    "foreign",
                    run_id=RunId("foreign"),
                    step_id=StepId("foreign"),
                ),
            )
        assert isinstance(refusal.value.__cause__, ValidationError)
        assert await context.store.everything() == untouched
    finally:
        await context.close()


@pytest.mark.anyio
async def test_work_update_keeps_unrelated_rows(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "work.db")
    try:
        await context.happens(CREATE_WORK, _creation(context, "investigate"))
        before = await context.store.everything()
        await context.happens(
            UPDATE_WORK,
            UpdateWorkItem(
                work_item_id=WorkItemId("investigate"),
                goal="Summarize the evidence",
                message_id=MessageId("updated"),
                occurred_at=OccurredAt(context.time),
            ),
        )
        after = await context.store.everything()
        updated = await _work_item(context, "investigate")
        assert updated.goal == "Summarize the evidence"
        for kind in before.keys() | after.keys():
            if kind != WORK_ITEM.name:
                assert after.get(kind) == before.get(kind), kind
    finally:
        await context.close()
