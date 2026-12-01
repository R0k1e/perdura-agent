"""Persistent WorkItem records and relation state."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from perdura.abi.execution.run_owned_operations import (
    WorkCancellationOutcome,
)
from perdura.abi.execution.work_claim import validate_claim
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.wait import WorkWait
from perdura.primitive.carried_index import remember_carried
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    WorkItemId,
)
from perdura.primitive.identity_span import IdentitySpan
from pydantic import BaseModel, ConfigDict, Field, field_validator


class WorkPhase(StrEnum):
    # Created and not yet started.
    READY = "ready"
    ACTIVE = "active"
    COMPLETED = "completed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self in {WorkPhase.COMPLETED, WorkPhase.CANCELLED}


class WorkCancellationReason(StrEnum):
    REQUESTED = "requested"
    CONTEXT_CLOSED = "context_closed"
    POLICY = "policy"


# The bound on the Agent's own account of a failed attempt: one number, read
# by the kernel decision that refuses an over-long note and by nothing else.
# Sized to TASK_VALUE_EXCERPT_CHARS (kernel/task/models.py), the bound the
# runtime already puts on a WorkItem goal it renders into a refusal, so an
# account and the goal it is about are held to the same length. The outcome
# vocabulary itself is declared in the ABI
# (perdura.abi.execution.run_owned_operations.WorkCancellationOutcome),
# because the Agent-visible tool surface closes over it too and a plugin may
# not import the kernel.
WORK_CANCELLATION_NOTE_CHARS = 400


class WorkRef(BaseModel):
    """One immutable creation-time Message citation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    channel_id: ChannelId | None = None


class WorkWaitRegistration(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    run_id: RunId

    registration_id: MessageId
    registration_position: LogPosition | None = None
    # Which Handles this wait names travels on the wait's own matches, one
    # identity beside each match that names one, so a reader never has to
    # recover identity from a matching expression and never has to pair an
    # identity to a match by index.
    wait: WorkWait
    # Whether this registration's owner has already been told that its
    # `cel_condition` cannot be evaluated (WAIT-VIEW-004). Set once, by
    # `work.wait.condition_failed`, so many failing candidates produce one
    # mailbox item rather than one each. Optional and defaulted because a
    # registration persisted before this field existed has told nobody, which
    # is exactly the wait the fact exists for; no record is back-filled.
    condition_failure_reported: bool = False


class WorkResultHead(BaseModel):
    """Immutable version metadata; file bytes and full resources stay in history."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    version: int = Field(ge=1)
    message_id: MessageId
    title: str
    completed_at: OccurredAt
    file_count: int = Field(ge=1)
    files: tuple[str, ...]


class WorkItemRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    work_item_id: WorkItemId
    context_id: ContextId
    created_by_run_id: RunId | None = None
    created_from_step_id: StepId | None = None
    goal: str = Field(min_length=1)
    # Natural-language clauses, never executable source.
    done_when: tuple[str, ...] | None = None
    phase: WorkPhase = WorkPhase.READY
    refs: tuple[WorkRef, ...] = ()
    results: tuple[WorkResultHead, ...] = ()
    activity_step_ids: tuple[StepId, ...] = ()
    active_wait: WorkWaitRegistration | None = None
    # Defaulted so records written before this field existed still decode.
    # Their true origin was never recorded and is not recoverable; this is a
    # permanent gap for pre-existing history, not a value to back-fill from
    # `goal`.
    origin: WorkItemOrigin = WorkItemOrigin.AGENT
    # How a cancelled WorkItem ended, written by `reduce_work_cancelled` from
    # the `work.cancelled` fact; None while the item is not cancelled. A
    # record cancelled before this field existed decodes with None: its
    # outcome is not back-filled.
    cancellation_outcome: WorkCancellationOutcome | None = None

    @field_validator("done_when", mode="before")
    @classmethod
    def _decode_claim(cls, value: object) -> tuple[str, ...] | None:
        return validate_claim(value)


class WorkItemDefinition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    work_item_id: WorkItemId
    context_id: ContextId
    created_by_run_id: RunId | None = None
    created_from_step_id: StepId | None = None
    goal: str = Field(min_length=1)
    done_when: tuple[str, ...] | None = None
    origin: WorkItemOrigin

    @field_validator("done_when")
    @classmethod
    def _decode_claim(cls, value: object) -> tuple[str, ...] | None:
        return validate_claim(value)


class WorkState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    items: tuple[WorkItemRecord, ...] = ()

    @field_validator("items")
    @classmethod
    def _validate_canonical_state(
        cls, items: tuple[WorkItemRecord, ...]
    ) -> tuple[WorkItemRecord, ...]:
        item_ids = tuple(item.work_item_id for item in items)
        if len(item_ids) != len(frozenset(item_ids)):
            raise ValueError("WorkState requires unique WorkItemId values")
        return items

    def get(self, work_item_id: WorkItemId) -> WorkItemRecord | None:
        return self.items_by_id().get(work_item_id)

    def items_by_id(self) -> Mapping[WorkItemId, WorkItemRecord]:
        """A shared lookup for readers projecting a set of WorkItems."""
        return _work_index(self).by_id

    def require(self, work_item_id: WorkItemId) -> WorkItemRecord:
        item = self.get(work_item_id)
        if item is None:
            raise KeyError(
                "WorkState.require: WorkItem does not exist; "
                f"work_item_id={work_item_id!r}"
            )
        return item

    def open_items(self, context_id: ContextId) -> tuple[WorkItemRecord, ...]:
        """Every non-terminal WorkItem one Task still owns, in canonical order."""
        return tuple(
            self.items[position]
            for position in _work_index(self).open_positions
            if self.items[position].context_id == context_id
        )

    def waiting_items(self) -> tuple[WorkItemRecord, ...]:
        return tuple(
            self.items[position] for position in _work_index(self).wait_positions
        )

    def replace(self, item: WorkItemRecord) -> WorkState:
        index = _work_index(self)
        position = index.positions.get(item.work_item_id)
        if position is None:
            return self
        items = (*self.items[:position], item, *self.items[position + 1 :])
        updated = self.model_copy(update={"items": items})
        _carry_work_index(
            self, updated, IdentitySpan(position, position + 1, position + 1)
        )
        return updated

    @classmethod
    def admit_change(
        cls,
        *,
        previous: BaseModel,
        candidate: BaseModel,
        fields: Mapping[str, object],
        spans: Mapping[str, IdentitySpan],
    ) -> WorkState | None:
        if not isinstance(previous, cls):
            return None
        admitted = cls.model_construct(set(fields), **fields)
        span = spans.get("items")
        if span is None:
            return previous
        if _carry_work_index(previous, admitted, span):
            return admitted
        return None


@dataclass(frozen=True, slots=True)
class _WorkIndex:
    by_id: Mapping[WorkItemId, WorkItemRecord]
    positions: Mapping[WorkItemId, int]
    open_positions: tuple[int, ...]
    wait_positions: tuple[int, ...]


_WORK_ITEMS: DerivedIndex[WorkState, _WorkIndex] = DerivedIndex()


def _build_work_index(state: WorkState) -> _WorkIndex:
    return _WorkIndex(
        by_id=MappingProxyType({item.work_item_id: item for item in state.items}),
        positions={
            item.work_item_id: position for position, item in enumerate(state.items)
        },
        open_positions=tuple(
            position
            for position, item in enumerate(state.items)
            if not item.phase.is_terminal
        ),
        wait_positions=tuple(
            position
            for position, item in enumerate(state.items)
            if item.active_wait is not None
        ),
    )


def _work_index(state: WorkState) -> _WorkIndex:
    return _WORK_ITEMS.of(state, lambda: _build_work_index(state))


def _carry_work_index(
    previous: WorkState, state: WorkState, span: IdentitySpan
) -> bool:
    # Work changes replace records in place or append new items.
    if not span.appends_only and span.previous_stop != span.resulting_stop:
        return False
    index = _work_index(previous)
    by_id = dict(index.by_id)
    positions = dict(index.positions)
    open_positions = set(index.open_positions)
    wait_positions = set(index.wait_positions)
    for position in range(span.start, span.previous_stop):
        identity = previous.items[position].work_item_id
        del by_id[identity]
        del positions[identity]
        open_positions.discard(position)
        wait_positions.discard(position)
    for position in range(span.start, span.resulting_stop):
        item = state.items[position]
        identity = item.work_item_id
        if identity in positions:
            return False
        by_id[identity] = item
        positions[identity] = position
        if not item.phase.is_terminal:
            open_positions.add(position)
        if item.active_wait is not None:
            wait_positions.add(position)
    remember_carried(
        _WORK_ITEMS,
        state,
        _WorkIndex(
            by_id=MappingProxyType(by_id),
            positions=positions,
            open_positions=tuple(sorted(open_positions)),
            wait_positions=tuple(sorted(wait_positions)),
        ),
        rebuilt=lambda: _build_work_index(state),
        name="WorkItem index",
    )
    return True
