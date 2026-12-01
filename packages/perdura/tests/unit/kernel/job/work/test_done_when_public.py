"""Work ``done_when`` declarations on the Context-owned command boundary."""

from __future__ import annotations

import pytest
from helpers.work_item_grounding import grounding_refs
from perdura.abi.execution.done_when import DoneWhenDeclaration
from perdura.abi.execution.work_claim import (
    MAX_CLAIM_UTF8_BYTES,
    ClaimValidationError,
    validate_claim,
)
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.scheduling.models import ScheduleState
from perdura.kernel.context.work.commands import (
    decide_complete,
    decide_create,
    decide_start,
    decide_update,
)
from perdura.kernel.context.work.messages import (
    WORK_COMPLETED,
    WORK_CREATED,
    WORK_UPDATED,
    reduce_work_message,
)
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
    UpdateWorkItem,
    WorkCreated,
    WorkItemRecord,
    WorkPhase,
    WorkState,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.projection import project_work_item_handle_data
from perdura.kernel.context.work.state import WorkTransitionError
from perdura.plugins.builtin.work.tools.work_tool_defs import work_item_handle_from_data
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    WorkItemId,
)

_CONTEXT = ContextId("context-done-when")
_ITEM = WorkItemId("work-done-when")
_CLAIM = "the produced report cites a source URL for every claim it makes"


class _WorkJournal:
    """Canonical committed Work Messages and the derived WorkState."""

    def __init__(self) -> None:
        self.messages: list[Message] = []
        self.work = WorkState()

    def commit(self, batch: tuple[Message, ...]) -> tuple[Message, ...]:
        # `context.changed` rides in the same batch and states what moved for the
        # Agent's mailbox; it does not reduce Work state.
        for message in batch:
            if message.meta.name != CONTEXT_CHANGED:
                self.work = reduce_work_message(self.work, message)
            self.messages.append(message)
        return batch

    def names(self) -> tuple[MessageName, ...]:
        """The canonical Work facts committed, in order.

        The `job.changed` riding beside each of them is the Agent's mailbox
        projection of the same transition, not a Work fact, and this journal
        is the Work-state authority's own record.
        """

        return tuple(
            message.meta.name
            for message in self.messages
            if message.meta.name != CONTEXT_CHANGED
        )

    def view(self) -> dict[str, object]:
        return dict(
            project_work_item_handle_data(
                self.work,
                _ITEM,
                user_timezone=None,
                ref_locations={},
            )
        )


def _created_journal(
    done_when: str | list[str] | None,
    *,
    work_item_id: WorkItemId = _ITEM,
    goal: str = "Ship the report",
) -> _WorkJournal:
    journal = _WorkJournal()
    journal.commit(
        decide_create(
            CreateWorkItem(
                work_item_id=work_item_id,
                context_id=_CONTEXT,
                goal=goal,
                done_when=validate_claim(done_when),
                initial_refs=grounding_refs(),
                origin=WorkItemOrigin.AGENT,
                message_id=MessageId(f"{work_item_id}-created"),
                occurred_at=OccurredAt(1.0),
            ),
            journal.work,
            ScheduleState(),
        )
    )
    return journal


def _active_journal(done_when: str | None) -> _WorkJournal:
    journal = _created_journal(done_when)
    journal.commit(
        decide_start(
            StartWorkItem(
                work_item_id=_ITEM,
                message_id=MessageId("work-started"),
                occurred_at=OccurredAt(2.0),
            ),
            journal.work,
            ScheduleState(),
        )
    )
    return journal


def _complete(journal: _WorkJournal, *, message_id: str = "work-completed") -> None:
    """Complete the item through the canonical Work command boundary."""

    journal.commit(
        decide_complete(
            CompleteWorkItem(
                work_item_id=_ITEM,
                message_id=MessageId(message_id),
                occurred_at=OccurredAt(9.0),
            ),
            journal.work,
            ScheduleState(),
        )
    )


def _created_payload(journal: _WorkJournal) -> WorkCreated:
    payload = journal.messages[0].data
    assert isinstance(payload, WorkCreated)
    return payload


# --- CLAIM-EVIDENCE-JUDGE-001: a claim is prose, never parsed -----------------


def test_declared_claim_is_normalized_before_persistence() -> None:
    claim = validate_claim(
        [f"   {_CLAIM}  "], declared_by=DoneWhenDeclaration.WORK_CREATE
    )
    assert claim == (_CLAIM,)
    command = CreateWorkItem(
        work_item_id=_ITEM,
        context_id=_CONTEXT,
        goal="Ship the report",
        done_when=claim,
        initial_refs=grounding_refs(),
        origin=WorkItemOrigin.AGENT,
        message_id=MessageId("work-created"),
        occurred_at=OccurredAt(1.0),
    )

    assert command.done_when == (_CLAIM,)


def test_created_work_item_view_exposes_the_normalized_claim() -> None:
    journal = _created_journal([f"   {_CLAIM}  "])

    assert journal.view()["done_when"] == [_CLAIM]
    assert work_item_handle_from_data(journal.view()).done_when == (_CLAIM,)


def test_a_claim_containing_python_looking_syntax_is_accepted_as_prose() -> None:
    """A claim mentioning 'return True' in prose is never parsed as code."""

    prose = "the check should end with something like 'return True' when done"
    journal = _created_journal(prose)

    assert journal.view()["done_when"] == [prose]
    assert journal.names() == (WORK_CREATED,)


def test_canonical_creation_message_records_the_normalized_claim() -> None:
    journal = _created_journal(f"   {_CLAIM}  ")

    assert journal.names() == (WORK_CREATED,)
    assert _created_payload(journal).work_item.done_when == (_CLAIM,)


# --- CLAIM-EVIDENCE-JUDGE-001: declaration-time validation is shape-only ------


def test_empty_or_whitespace_only_decode_validates_to_none() -> None:
    assert validate_claim(None) is None
    assert validate_claim("") is None
    assert validate_claim("   ") is None
    assert validate_claim([]) is None


def test_oversized_declaration_is_rejected() -> None:
    oversized = "x" * (MAX_CLAIM_UTF8_BYTES + 1)

    with pytest.raises(ClaimValidationError, match="exceeds the maximum size"):
        validate_claim(oversized)


def test_absent_claim_view_is_an_empty_list() -> None:
    omitted = _created_journal(None)
    blank = _created_journal("   ")

    assert omitted.view()["done_when"] == []
    assert blank.view()["done_when"] == []


def test_historical_string_claim_still_decodes() -> None:
    item = WorkItemRecord.model_validate(
        {
            "work_item_id": str(_ITEM),
            "context_id": str(_CONTEXT),
            "goal": "Ship the report",
            "done_when": _CLAIM,
            "phase": "ready",
            "origin": "agent",
        }
    )

    assert item.done_when == (_CLAIM,)


def test_absent_claim_leaves_the_completion_transition_unchanged() -> None:
    journal = _active_journal(None)

    _complete(journal)

    assert journal.work.require(_ITEM).phase is WorkPhase.COMPLETED
    assert journal.names()[0] == WORK_CREATED
    assert journal.names()[-1] == WORK_COMPLETED
    with pytest.raises(WorkTransitionError, match="illegal WorkItem transition"):
        decide_complete(
            CompleteWorkItem(
                work_item_id=_ITEM,
                message_id=MessageId("second-completion"),
                occurred_at=OccurredAt(10.0),
            ),
            journal.work,
            ScheduleState(),
        )


# --- Revision ---------------------------------------------------------------


def test_valid_revision_atomically_replaces_the_persisted_claim() -> None:
    journal = _active_journal(_CLAIM)
    new_claim = "the migration script runs against staging without raising"

    journal.commit(
        decide_update(
            UpdateWorkItem(
                work_item_id=_ITEM,
                done_when=validate_claim(f" {new_claim} "),
                message_id=MessageId("work-revised"),
                occurred_at=OccurredAt(3.0),
            ),
            journal.work,
            ScheduleState(),
        )
    )

    assert journal.names()[-1] == WORK_UPDATED
    assert journal.view()["done_when"] == [new_claim]
    assert journal.view()["goal"] == "Ship the report"
    assert work_item_handle_from_data(journal.view()).done_when == (new_claim,)
