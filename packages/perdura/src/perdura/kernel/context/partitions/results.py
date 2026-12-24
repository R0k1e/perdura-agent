"""How result versions and publications are kept: numbered, by WorkItem or not.

The work partition keeps those of a WorkItem, under its id; the legacy
partition keeps the goal results recorded without one. Each record carries
its place in the Context's order, so reading both back restores the one
sequence the result store holds.
"""

from __future__ import annotations

from collections.abc import Callable

from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.publications import (
    PublishedResult,
    ResultPublication,
    StoredResultPublication,
    StoredResultVersion,
)
from perdura.kernel.messaging.actor_current_state import (
    ActorStateRecordKey,
    actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_contracts import ActorStatePartitionContract
from perdura.kernel.messaging.actor_state_planning import PartitionSegment


def _numbered[ItemT](
    items: tuple[ItemT, ...], selected: Callable[[ItemT], bool]
) -> tuple[tuple[ItemT, ...], dict[int, int]]:
    # The store only grows, so an item's place never changes and the record
    # built from it depends on the item alone.
    chosen = tuple(item for item in items if selected(item))
    seqs = {id(item): seq for seq, item in enumerate(items) if selected(item)}
    return chosen, seqs


def version_segment(
    contract: ActorStatePartitionContract[StoredResultVersion],
    state: ContextState,
    *,
    with_work_item: bool,
) -> PartitionSegment:
    versions, seqs = _numbered(
        state.results.versions,
        lambda item: (item.work_item_id is not None) is with_work_item,
    )

    def key_of(version: PublishedResult) -> ActorStateRecordKey:
        return actor_state_record_key(
            *((str(version.work_item_id),) if with_work_item else ()),
            str(version.ref.version_id),
        )

    return contract.derived_segment(
        (),
        versions,
        lambda version: StoredResultVersion(seq=seqs[id(version)], version=version),
        key_of=key_of,
    )


def publication_segment(
    contract: ActorStatePartitionContract[StoredResultPublication],
    state: ContextState,
    *,
    with_work_item: bool,
) -> PartitionSegment:
    publications, seqs = _numbered(
        state.results.completions,
        lambda item: (item.work_item_id is not None) is with_work_item,
    )

    def key_of(publication: ResultPublication) -> ActorStateRecordKey:
        return actor_state_record_key(
            *((str(publication.work_item_id),) if with_work_item else ()),
            str(seqs[id(publication)]),
        )

    return contract.derived_segment(
        (),
        publications,
        lambda publication: StoredResultPublication(
            seq=seqs[id(publication)], publication=publication
        ),
        key_of=key_of,
    )


def version_key(item: StoredResultVersion) -> ActorStateRecordKey:
    version = item.version
    return actor_state_record_key(
        *(() if version.work_item_id is None else (str(version.work_item_id),)),
        str(version.ref.version_id),
    )


def publication_key(item: StoredResultPublication) -> ActorStateRecordKey:
    work_item_id = item.publication.work_item_id
    return actor_state_record_key(
        *(() if work_item_id is None else (str(work_item_id),)), str(item.seq)
    )


__all__ = [
    "publication_key",
    "publication_segment",
    "version_key",
    "version_segment",
]
