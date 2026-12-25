"""Context-owned immutable file publications."""

from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.result_reference import PublicationFile, ResultVersionRef
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RunId,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, Field

RESULT_VERSION_PUBLISHED = parse_message_name("result.version_published")


def delivery_id(version_id: MessageId) -> str:
    """The id an opener lists and fetches one delivered result version by."""

    return f"result:{version_id}"


class PublishedResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ref: ResultVersionRef
    file: PublicationFile
    occurred_at: OccurredAt
    run_id: RunId | None
    title: str | None = None
    work_item_id: WorkItemId | None = None


class ResultPublication(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    refs: tuple[ResultVersionRef, ...]
    title: str | None = None
    work_item_id: WorkItemId | None = None


class StoredResultVersion(BaseModel):
    """One result version as its partition keeps it, numbered in Context order."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int
    version: PublishedResult
    # The title its WorkItem last delivered it under, once that has changed.
    retitled: str | None = Field(default=None, exclude_if=lambda value: value is None)
    # Whether a later version of the same path was delivered.
    superseded: bool = Field(default=False, exclude_if=lambda value: not value)

    @property
    def title(self) -> str | None:
        return self.version.title if self.retitled is None else self.retitled


class ResultFigures(BaseModel):
    """What a sum over results needs of each version, kept beside its row."""

    model_config = ConfigDict(frozen=True, extra="forbid", from_attributes=True)

    occurred_at: OccurredAt


class StoredResultPublication(BaseModel):
    """One publication as its partition keeps it, numbered in Context order."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int
    publication: ResultPublication
