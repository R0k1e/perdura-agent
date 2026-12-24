"""Context-owned immutable file publications."""

from dataclasses import dataclass

from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.result_reference import PublicationFile, ResultVersionRef
from perdura.primitive.derived_index import DerivedIndex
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


class ResultStore(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    versions: tuple[PublishedResult, ...] = ()
    completions: tuple[ResultPublication, ...] = ()

    def current(self) -> tuple[PublishedResult, ...]:
        heads = {item.file.path: item for item in self.versions}
        return tuple(
            item for item in reversed(self.versions) if heads[item.file.path] == item
        )

    def apply(self, publication: ResultPublication) -> "ResultStore":
        for ref in publication.refs:
            self.resolve(ref)
        return self.model_copy(update={"completions": (*self.completions, publication)})

    def latest_completion(
        self, result_id: MessageId, *, version_id: MessageId | None = None
    ) -> ResultPublication | None:
        index = _COMPLETIONS.of(self, lambda: _index_completions(self.completions))
        if version_id is None:
            return index.by_series.get(result_id)
        return index.by_version.get((result_id, version_id))

    def work_completions(
        self, work_item_id: WorkItemId
    ) -> tuple[ResultPublication, ...]:
        index = _COMPLETIONS.of(self, lambda: _index_completions(self.completions))
        return index.by_work.get(work_item_id, ())

    def resolve(self, ref: ResultVersionRef) -> PublishedResult:
        for version in reversed(self.versions):
            if version.ref == ref:
                return version
        raise LookupError(f"Result version is absent: {ref.version_id}")


@dataclass(frozen=True, slots=True)
class _CompletionIndex:
    by_series: dict[MessageId, ResultPublication]
    by_version: dict[tuple[MessageId, MessageId], ResultPublication]
    by_work: dict[WorkItemId, tuple[ResultPublication, ...]]


def _index_completions(completions: tuple[ResultPublication, ...]) -> _CompletionIndex:
    series: dict[MessageId, ResultPublication] = {}
    versions: dict[tuple[MessageId, MessageId], ResultPublication] = {}
    work: dict[WorkItemId, list[ResultPublication]] = {}
    for completion in completions:
        for ref in completion.refs:
            series[ref.result_id] = completion
            versions[ref.result_id, ref.version_id] = completion
        if completion.work_item_id is not None:
            work.setdefault(completion.work_item_id, []).append(completion)
    return _CompletionIndex(
        series, versions, {item: tuple(entries) for item, entries in work.items()}
    )


_COMPLETIONS: DerivedIndex[ResultStore, _CompletionIndex] = DerivedIndex()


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


def restored_results(
    versions: tuple[StoredResultVersion, ...],
    publications: tuple[StoredResultPublication, ...],
) -> ResultStore:
    """The result store from its numbered records, in the order they were made."""

    return ResultStore(
        versions=tuple(
            item.version for item in sorted(versions, key=lambda item: item.seq)
        ),
        completions=tuple(
            item.publication for item in sorted(publications, key=lambda item: item.seq)
        ),
    )
