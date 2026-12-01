"""A create commits the refs the caller passed.

`decide_create_work_item` does not classify those refs. An empty list, a
Requester instruction, and any other message id are all admitted. Duplicate
ids stay an invariant. The Agent tool still has no `origin` argument.
"""

from __future__ import annotations

import pytest
from helpers.work_item_grounding import GROUNDING_OBSERVATION_ID
from perdura.kernel.context.scheduling.models import ScheduleState
from perdura.kernel.context.work.commands import decide_create
from perdura.kernel.context.work.decisions import decide_create_work_item
from perdura.kernel.context.work.models import CreateWorkItem, WorkState
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.reducer import reduce_work_created
from perdura.kernel.context.work.state import WorkTransitionError
from perdura.primitive.identities import ContextId, MessageId, OccurredAt, WorkItemId

_INSTRUCTION = MessageId("requester-instruction")


def _create(
    *,
    origin: WorkItemOrigin = WorkItemOrigin.AGENT,
    refs: tuple[MessageId, ...] = (),
) -> CreateWorkItem:
    return CreateWorkItem(
        work_item_id=WorkItemId("work-context-root"),
        context_id=ContextId("context-root"),
        goal="Extract the tables from the digest input",
        initial_refs=refs,
        origin=origin,
        message_id=MessageId("created-context-root"),
        occurred_at=OccurredAt(1.0),
    )


@pytest.mark.parametrize(
    "refs",
    [
        (),
        (_INSTRUCTION,),
        (GROUNDING_OBSERVATION_ID,),
        (_INSTRUCTION, GROUNDING_OBSERVATION_ID),
    ],
)
def test_an_agent_create_commits_the_refs_it_was_given(
    refs: tuple[MessageId, ...],
) -> None:
    command = _create(refs=refs)

    created = decide_create_work_item(command, WorkState())
    stored = reduce_work_created(WorkState(), created).require(command.work_item_id)

    assert created.initial_refs == refs
    assert created.work_item.origin is WorkItemOrigin.AGENT
    assert tuple(ref.message_id for ref in stored.refs) == refs


def test_a_runtime_create_with_no_refs_is_admitted() -> None:
    created = decide_create_work_item(
        _create(origin=WorkItemOrigin.RUNTIME), WorkState()
    )

    assert created.work_item.origin is WorkItemOrigin.RUNTIME
    assert created.initial_refs == ()


def test_duplicate_refs_are_still_refused() -> None:
    with pytest.raises(WorkTransitionError, match="unique MessageIds"):
        decide_create_work_item(
            _create(refs=(_INSTRUCTION, _INSTRUCTION)),
            WorkState(),
        )


def test_the_command_seam_commits_whatever_refs_the_command_carries() -> None:
    (message,) = decide_create(
        _create(refs=(_INSTRUCTION,)), WorkState(), ScheduleState()
    )

    assert message.meta.name == "work.created"
