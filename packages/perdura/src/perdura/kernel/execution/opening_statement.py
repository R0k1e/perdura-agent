"""One statement of a Task's opening brief, and how many subjects one item shows.

A statement is what one registered contributor says and the concrete subjects
it is about. One Mailbox item holds one or more of them and has the one
Mailbox item bound, so a statement names as many subjects as the item shows
whole and counts the rest.
"""

from __future__ import annotations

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


__all__ = [
    "RunOpeningBriefStatement",
]
