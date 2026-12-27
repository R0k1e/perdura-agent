"""The files a Context's work delivered, asked of its rows.

A path is one series of versions. The newest version of a path is current; a
later one supersedes it in the transaction that delivers it.
"""

from __future__ import annotations

from perdura.kernel.context.rows import (
    INFERENCE,
    RESOURCE,
    RESULT_VERSION,
    WORK_ITEM,
    ContextTransaction,
)
from perdura.kernel.context.work.publications import (
    PublishedResult,
    StoredResultPublication,
    StoredResultVersion,
)
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import ContextId, MessageId, WorkItemId


def latest_version(rows: RowReader, path: str) -> StoredResultVersion | None:
    page = RowPage(lookup=("path", path), limit=1, newest_first=True)
    return next((row for _, row in rows.page(RESULT_VERSION, page)), None)


def store_version(
    tx: ContextTransaction,
    version: StoredResultVersion,
    previous: StoredResultVersion | None,
) -> None:
    if previous is not None:
        tx.put(previous.model_copy(update={"superseded": True}))
    tx.put(version)


def store_publication(tx: ContextTransaction, stored: StoredResultPublication) -> None:
    publication = stored.publication
    for ref in publication.refs:
        version = result_version(tx, ref.version_id)
        if version is None or version.version.ref != ref:
            raise LookupError(f"Result version is absent: {ref.version_id}")
        delivered = version.delivered_by(publication)
        if delivered is not version:
            tx.put(delivered)
    tx.put(stored)


def result_version(
    rows: RowReader, version_id: MessageId
) -> StoredResultVersion | None:
    found = rows.where(RESULT_VERSION, "version", str(version_id))
    return found[0] if found else None


def published_file(
    rows: RowReader, version_id: MessageId
) -> tuple[PublishedResult, ResourceRecord] | None:
    """One delivered version, current or superseded, and its stored file."""

    found = result_version(rows, version_id)
    if found is None:
        return None
    record = rows.get(RESOURCE, str(found.version.file.resource.resource_id))
    return None if record is None else (found.version, record)


def current_results(
    rows: RowReader, *, limit: int | None = None
) -> tuple[StoredResultVersion, ...]:
    """The current version of each delivered path, newest first."""

    page = RowPage(lookup=("current", "1"), limit=limit, newest_first=True)
    return tuple(row for _number, row in rows.page(RESULT_VERSION, page))


def result_series(
    rows: RowReader, result_id: MessageId
) -> tuple[StoredResultVersion, ...]:
    """Every version of one path, oldest first."""

    return rows.where(RESULT_VERSION, "series", str(result_id))


def released_results_owed(
    rows: RowReader, opener_id: ContextId
) -> tuple[tuple[PublishedResult, ...], ...]:
    """What Runs of a released build delivered and could no longer tell, by Run.

    Work the opener delegated is left out: the end of its delegation tells it.
    """

    owed: list[tuple[PublishedResult, ...]] = []
    for inference in rows.sound_where(INFERENCE, "owes_results", "1"):
        versions = tuple(
            row.version
            for row in rows.where(
                RESULT_VERSION, "legacy_run", str(inference.origin.run_id)
            )
            if not _delegated_by(rows, row.version.work_item_id, opener_id)
        )
        if versions:
            owed.append(versions)
    return tuple(owed)


def _delegated_by(
    rows: RowReader, work_item_id: WorkItemId | None, opener_id: ContextId
) -> bool:
    item = None if work_item_id is None else rows.get(WORK_ITEM, str(work_item_id))
    return (
        item is not None
        and item.delegation is not None
        and item.delegation.delegator_context_id == opener_id
    )


__all__ = [
    "current_results",
    "published_file",
    "released_results_owed",
    "result_series",
    "result_version",
]
