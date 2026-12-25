"""A create commits the refs the caller passed.

A create does not classify those refs. An empty list, a Requester
instruction, and any other message id are all admitted. Duplicate ids stay an
invariant. The Agent tool still has no `origin` argument.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, open_context_store
from helpers.work_item_grounding import GROUNDING_OBSERVATION_ID
from helpers.work_rows import held_item
from perdura.kernel.context.work.commands import CREATE_WORK
from perdura.kernel.context.work.item_rows import WORK_COMMANDS
from perdura.kernel.context.work.models import CreateWorkItem, WorkCreated
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.primitive.identities import MessageId, OccurredAt, WorkItemId

_INSTRUCTION = MessageId("requester-instruction")


async def _created(
    tmp_path: Path,
    *,
    origin: WorkItemOrigin = WorkItemOrigin.AGENT,
    refs: tuple[MessageId, ...] = (),
) -> tuple[WorkCreated, tuple[MessageId, ...]]:
    """What the create stated, and the refs its item then holds."""

    store = await open_context_store(tmp_path / "domain.db")
    await store.run(
        WORK_COMMANDS,
        CREATE_WORK,
        CreateWorkItem(
            work_item_id=WorkItemId("work-context-root"),
            context_id=CONTEXT,
            goal="Extract the tables from the digest input",
            initial_refs=refs,
            origin=origin,
            message_id=MessageId("created-context-root"),
            occurred_at=OccurredAt(1.0),
        ),
        command_id="create",
    )
    found = await store.log.get(MessageId("created-context-root"))
    assert found is not None
    fact = found[2].data
    assert isinstance(fact, WorkCreated)
    item = await held_item(store, "work-context-root")
    await store.log.close()
    return fact, tuple(ref.message_id for ref in item.refs)


@pytest.mark.parametrize(
    "refs",
    [
        (),
        (_INSTRUCTION,),
        (GROUNDING_OBSERVATION_ID,),
        (_INSTRUCTION, GROUNDING_OBSERVATION_ID),
    ],
)
async def test_an_agent_create_commits_the_refs_it_was_given(
    tmp_path: Path, refs: tuple[MessageId, ...]
) -> None:
    created, held = await _created(tmp_path, refs=refs)

    assert created.initial_refs == refs
    assert created.work_item.origin is WorkItemOrigin.AGENT
    assert held == refs


async def test_a_runtime_create_with_no_refs_is_admitted(tmp_path: Path) -> None:
    created, _held = await _created(tmp_path, origin=WorkItemOrigin.RUNTIME)

    assert created.work_item.origin is WorkItemOrigin.RUNTIME
    assert created.initial_refs == ()
