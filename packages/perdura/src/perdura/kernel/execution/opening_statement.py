"""One statement of a Task's opening brief, and how many subjects one item shows.

A statement is what one registered contributor says and the concrete subjects
it is about. One Mailbox item holds one or more of them and has the one
Mailbox item bound, so a statement names as many subjects as the item shows
whole and counts the rest.
"""

from __future__ import annotations

from perdura.abi.notice.message_transform import normalize_agent_visible_data
from perdura.kernel.execution.agent_prompt_mailbox_fold import mailbox_gist_characters
from perdura.primitive.text import MAILBOX_ITEM_TEXT_CHAR_LIMIT
from pydantic import BaseModel, ConfigDict, Field


class RunOpeningBriefStatement(BaseModel):
    """One registered contributor's answer, as the Agent will read it.

    `subjects` are the concrete things the statement is about, so a brief
    names paths rather than restating a norm. It is bounded, and
    `subjects_not_listed` says when it stopped.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    contributor_id: str = Field(min_length=1)
    statement: str = Field(min_length=1)
    subjects: tuple[str, ...] = ()
    subjects_not_listed: int = Field(default=0, ge=0)


class RunOpeningBriefStatements(BaseModel):
    """What the Agent reads in one item: its statements, without the addressing field."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    statements: tuple[RunOpeningBriefStatement, ...]


def opening_brief_characters(
    statements: tuple[RunOpeningBriefStatement, ...],
) -> int:
    """What the Mailbox counts for one item holding these statements."""

    return mailbox_gist_characters(
        normalize_agent_visible_data(RunOpeningBriefStatements(statements=statements))
    )


def fit_opening_brief_statements(
    statements: tuple[RunOpeningBriefStatement, ...],
) -> tuple[RunOpeningBriefStatement, ...]:
    """Name as many subjects as the one Mailbox item holding them shows whole.

    The statements are one item's, so their budget is that item's bound.
    While the item is over, the statement whose subjects hold the most
    characters gives up its last one and counts it in ``subjects_not_listed``.
    Every statement keeps its sentence, so an item states each fact even when
    it names no subject.
    """

    fitted = list(statements)
    while opening_brief_characters(tuple(fitted)) > MAILBOX_ITEM_TEXT_CHAR_LIMIT:
        heaviest = max(
            range(len(fitted)),
            key=lambda index: (
                sum(len(subject) for subject in fitted[index].subjects),
                index,
            ),
        )
        statement = fitted[heaviest]
        if not statement.subjects:
            break
        fitted[heaviest] = statement.model_copy(
            update={
                "subjects": statement.subjects[:-1],
                "subjects_not_listed": statement.subjects_not_listed + 1,
            }
        )
    return tuple(fitted)


__all__ = [
    "RunOpeningBriefStatement",
    "RunOpeningBriefStatements",
    "fit_opening_brief_statements",
    "opening_brief_characters",
]
