"""Work ``done_when`` declarations on the rows of their Context."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.conversation_rows import CONVERSATION_ROWS, post
from helpers.row_commands import commit, refuse
from helpers.work_rows import completes, held_item
from perdura.abi.execution.done_when import DoneWhenDeclaration
from perdura.abi.execution.work_claim import (
    validate_claim,
)
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.communication.message_rows import write_post
from perdura.kernel.context.work.commands import (
    COMPLETE_WORK,
    CREATE_WORK,
    UPDATE_WORK,
)
from perdura.kernel.context.work.item_rows import WORK_COMMANDS
from perdura.kernel.context.work.messages import (
    WORK_COMPLETED,
    WORK_CREATED,
    WORK_UPDATED,
)
from perdura.kernel.context.work.models import CreateWorkItem, UpdateWorkItem
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.projection import work_item_handle_data
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase
from perdura.kernel.context.work.state import WorkTransitionError
from perdura.plugins.builtin.work.tools.work_tool_defs import work_item_handle_from_data
from perdura.primitive.identities import MessageId, OccurredAt, WorkItemId

_ITEM = WorkItemId("work-done-when")
_CLAIM = "the produced report cites a source URL for every claim it makes"


class _Work:
    """The stored Context of one item, and the Work facts committed to it."""

    def __init__(self, store: ContextStore) -> None:
        self.store = store
        self.committed: list[MessageName] = []

    async def commit(self, name, data) -> None:
        self.committed.extend(
            await commit(
                self.store,
                WORK_COMMANDS,
                name,
                data,
                command_id=str(data.message_id),
            )
        )

    def names(self) -> tuple[MessageName, ...]:
        return tuple(self.committed)

    async def item(self) -> WorkItemRecord:
        return await held_item(self.store, str(_ITEM))

    async def view(self) -> dict[str, object]:
        item = await self.item()
        return dict(
            await self.store.read(lambda rows: work_item_handle_data(rows, item))
        )


@pytest.fixture
async def stored(tmp_path: Path) -> AsyncIterator[_Work]:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)
    await store.step(lambda tx: write_post(tx, post("asked")))
    try:
        yield _Work(store)
    finally:
        await store.log.close()


async def _created(work: _Work, done_when: str | list[str] | None) -> _Work:
    await work.commit(
        CREATE_WORK,
        CreateWorkItem(
            work_item_id=_ITEM,
            context_id=CONTEXT,
            goal="Ship the report",
            done_when=validate_claim(done_when),
            initial_refs=(MessageId("asked"),),
            origin=WorkItemOrigin.AGENT,
            message_id=MessageId("work-created"),
            occurred_at=OccurredAt(1.0),
        ),
    )
    return work


# --- CLAIM-EVIDENCE-JUDGE-001: a claim is prose, never parsed -----------------


def test_declared_claim_is_normalized_before_persistence() -> None:
    claim = validate_claim(
        [f"   {_CLAIM}  "], declared_by=DoneWhenDeclaration.WORK_CREATE
    )
    assert claim == (_CLAIM,)
    command = CreateWorkItem(
        work_item_id=_ITEM,
        context_id=CONTEXT,
        goal="Ship the report",
        done_when=claim,
        initial_refs=(MessageId("asked"),),
        origin=WorkItemOrigin.AGENT,
        message_id=MessageId("work-created"),
        occurred_at=OccurredAt(1.0),
    )

    assert command.done_when == (_CLAIM,)


async def test_created_work_item_view_exposes_the_normalized_claim(
    stored: _Work,
) -> None:
    work = await _created(stored, [f"   {_CLAIM}  "])

    assert (await work.view())["done_when"] == [_CLAIM]
    assert work_item_handle_from_data(await work.view()).done_when == (_CLAIM,)


async def test_a_claim_containing_python_looking_syntax_is_accepted_as_prose(
    stored: _Work,
) -> None:
    """A claim mentioning 'return True' in prose is never parsed as code."""

    prose = "the check should end with something like 'return True' when done"
    work = await _created(stored, prose)

    assert (await work.view())["done_when"] == [prose]
    assert work.names() == (WORK_CREATED,)


async def test_canonical_creation_records_the_normalized_claim(stored: _Work) -> None:
    work = await _created(stored, f"   {_CLAIM}  ")

    assert work.names() == (WORK_CREATED,)
    assert (await work.item()).done_when == (_CLAIM,)


# --- CLAIM-EVIDENCE-JUDGE-001: declaration-time validation is shape-only ------


@pytest.mark.parametrize("done_when", (None, "   "))
async def test_absent_claim_view_is_an_empty_list(
    stored: _Work, done_when: str | None
) -> None:
    work = await _created(stored, done_when)

    assert (await work.view())["done_when"] == []


def test_historical_string_claim_still_decodes() -> None:
    item = WorkItemRecord.model_validate(
        {
            "work_item_id": str(_ITEM),
            "context_id": str(CONTEXT),
            "goal": "Ship the report",
            "done_when": _CLAIM,
            "phase": "active",
            "origin": "agent",
        }
    )

    assert item.done_when == (_CLAIM,)


async def test_absent_claim_leaves_the_completion_transition_unchanged(
    stored: _Work,
) -> None:
    work = await _created(stored, None)

    await work.commit(COMPLETE_WORK, completes(str(_ITEM), "work-completed", at=9.0))

    assert (await work.item()).phase is WorkPhase.COMPLETED
    assert work.names()[0] == WORK_CREATED
    assert work.names()[-1] == WORK_COMPLETED
    await refuse(
        work.store,
        WORK_COMMANDS,
        COMPLETE_WORK,
        completes(str(_ITEM), "second-completion", at=10.0),
        error=WorkTransitionError,
        match="illegal WorkItem transition",
    )


# --- Revision ---------------------------------------------------------------


async def test_valid_revision_atomically_replaces_the_persisted_claim(
    stored: _Work,
) -> None:
    work = await _created(stored, _CLAIM)
    new_claim = "the migration script runs against staging without raising"

    await work.commit(
        UPDATE_WORK,
        UpdateWorkItem(
            work_item_id=_ITEM,
            done_when=validate_claim(f" {new_claim} "),
            message_id=MessageId("work-revised"),
            occurred_at=OccurredAt(3.0),
        ),
    )

    assert work.names()[-1] == WORK_UPDATED
    view = await work.view()
    assert view["done_when"] == [new_claim]
    assert view["goal"] == "Ship the report"
    assert work_item_handle_from_data(view).done_when == (new_claim,)
