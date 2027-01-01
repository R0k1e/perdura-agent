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


class Attribution(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str | None = None
    work_item_id: WorkItemId | None = None


class PublishedResult(Attribution):
    ref: ResultVersionRef
    file: PublicationFile
    occurred_at: OccurredAt
    run_id: RunId | None


class ResultPublication(Attribution):
    refs: tuple[ResultVersionRef, ...]


class StoredResultVersion(BaseModel):
    """One result version as its partition keeps it, numbered in Context order."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int
    version: PublishedResult
    delivery: Attribution | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Whether a later version of the same path was delivered.
    superseded: bool = Field(default=False, exclude_if=lambda value: not value)

    @property
    def attribution(self) -> Attribution:
        return self.version if self.delivery is None else self.delivery

    def delivered_by(self, publication: ResultPublication) -> "StoredResultVersion":
        if (publication.title, publication.work_item_id) == (
            self.attribution.title,
            self.attribution.work_item_id,
        ):
            return self
        return self.model_copy(
            update={
                "delivery": Attribution(
                    title=publication.title, work_item_id=publication.work_item_id
                )
            }
        )


class ResultFigures(BaseModel):
    """What a sum over results needs of each version, kept beside its row."""

    model_config = ConfigDict(frozen=True, extra="forbid", from_attributes=True)

    occurred_at: OccurredAt


class StoredResultPublication(BaseModel):
    """One publication as its partition keeps it, numbered in Context order."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int
    publication: ResultPublication
