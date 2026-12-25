"""How a WorkItem ended: one row for each time, which nothing changes later."""

from __future__ import annotations

from typing import Self

from perdura.abi.execution.run_owned_operations import WorkCancellationOutcome
from perdura.abi.execution.source_version import SourceRead
from perdura.kernel.context.work.models import WorkCancelled, WorkCompleted
from perdura.kernel.context.work.publications import ResultPublication
from perdura.kernel.context.work.records import WorkPhase, WorkResultHead, WorkReturn
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator


class WorkTerminal(BaseModel):
    """One end of a WorkItem: when it was, and what it brought or why it was cancelled.

    An item that is taken up again and ends once more has another row. The log
    entry of an end names it, and publication references keep their versions.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    work_item_id: WorkItemId
    terminal_message_id: MessageId
    position: LogPosition
    occurred_at: OccurredAt
    phase: WorkPhase
    publication: ResultPublication | None = None
    legacy_result: WorkResultHead | None = None
    # The value the owner returned with a completion, if it returned one.
    returned: WorkReturn | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The source versions the result rests on, as the completion named them.
    sources: tuple[SourceRead, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    cancellation: WorkCancellationOutcome | None = None
    cancellation_note: str | None = None

    @model_validator(mode="after")
    def _validate_terminal(self) -> Self:
        if self.position <= 0 or not self.phase.is_terminal:
            raise ValueError("Work terminal requires a positioned terminal fact")
        if self.phase is WorkPhase.CANCELLED:
            if self.cancellation is None or any(
                (self.publication, self.legacy_result, self.returned, self.sources)
            ):
                raise ValueError("Cancelled Work terminal has no completed result")
        elif self.cancellation is not None or self.cancellation_note is not None:
            raise ValueError("Completed Work terminal has no cancellation")
        if self.legacy_result is not None and (
            self.legacy_result.message_id != self.terminal_message_id
            or self.legacy_result.completed_at != self.occurred_at
        ):
            raise ValueError("Legacy Work result must name its actual terminal fact")
        if self.publication is not None and self.publication.work_item_id not in (
            None,
            self.work_item_id,
        ):
            raise ValueError("Work publication belongs to another WorkItem")
        return self

    @property
    def outcome(self) -> str:
        """What the end is called where somebody waits for it or asks for it."""

        return "completed" if self.cancellation is None else self.cancellation.value

    @property
    def files(self) -> tuple[str, ...]:
        """The names of the files this end delivered."""

        if self.publication is not None:
            return tuple(ref.name for ref in self.publication.refs)
        return () if self.legacy_result is None else self.legacy_result.files

    @classmethod
    def from_fact(
        cls,
        *,
        context_id: ContextId,
        position: LogPosition,
        message_id: MessageId,
        occurred_at: OccurredAt,
        fact: WorkCompleted | WorkCancelled,
        returned: WorkReturn | None = None,
        sources: tuple[SourceRead, ...] = (),
    ) -> Self:
        """The end this fact records, with what the fact leaves to its row."""

        if isinstance(fact, WorkCancelled):
            return cls(
                context_id=context_id,
                work_item_id=fact.work_item_id,
                terminal_message_id=message_id,
                position=position,
                occurred_at=occurred_at,
                phase=WorkPhase.CANCELLED,
                cancellation=fact.result,
                cancellation_note=fact.note,
            )
        return cls(
            context_id=context_id,
            work_item_id=fact.work_item_id,
            terminal_message_id=message_id,
            position=position,
            occurred_at=occurred_at,
            phase=WorkPhase.COMPLETED,
            publication=fact.publication,
            legacy_result=None
            if fact.result is None
            else WorkResultHead(
                version=fact.result.version,
                message_id=message_id,
                title=fact.result.title,
                completed_at=occurred_at,
                file_count=len(fact.result.resources),
                files=tuple(resource.name for resource in fact.result.resources),
            ),
            returned=returned,
            sources=sources,
        )
