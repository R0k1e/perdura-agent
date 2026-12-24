"""Read the result versions and publications a Context's WorkItems delivered.

This is the one read surface over delivered results. A version or publication
without a WorkItem is a recorded goal result and is listed with the others.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from perdura.abi.result_reference import ResultVersionRef
from perdura.kernel.context.work.publications import (
    PublishedResult,
    ResultPublication,
    ResultStore,
)
from perdura.primitive.identities import MessageId, WorkItemId

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState


@dataclass(frozen=True, slots=True)
class WorkResults:
    """One Context snapshot's delivered results, oldest first unless said."""

    _store: ResultStore

    def versions(self) -> tuple[PublishedResult, ...]:
        return self._store.versions

    def current(self) -> tuple[PublishedResult, ...]:
        """The newest version at each path, newest first."""

        return self._store.current()

    def of_work_item(self, work_item_id: WorkItemId) -> tuple[PublishedResult, ...]:
        """The versions this WorkItem recorded as its own delivery."""

        return tuple(
            item for item in self._store.versions if item.work_item_id == work_item_id
        )

    def resolve(self, ref: ResultVersionRef) -> PublishedResult:
        return self._store.resolve(ref)

    def publications(self) -> tuple[ResultPublication, ...]:
        return self._store.completions

    def work_publications(
        self, work_item_id: WorkItemId
    ) -> tuple[ResultPublication, ...]:
        return self._store.work_completions(work_item_id)

    def latest_publication(
        self, result_id: MessageId, *, version_id: MessageId | None = None
    ) -> ResultPublication | None:
        """The last publication of a result series, or of one of its versions."""

        return self._store.latest_completion(result_id, version_id=version_id)


NO_WORK_RESULTS = WorkResults(ResultStore())


def work_results(state: ContextState) -> WorkResults:
    return WorkResults(state.results)


__all__ = ["NO_WORK_RESULTS", "WorkResults", "work_results"]
