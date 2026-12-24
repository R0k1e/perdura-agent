"""Move result versions and publications under their WorkItems.

A release kept every result version and publication of a Context in one record.
The current form keeps each in its own: those of a WorkItem beside it, the goal
results recorded without one apart. Each carries its place in the one sequence
the record held.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from pydantic import BaseModel, ConfigDict, JsonValue

from .stored_records import (
    StoredJson,
    add_partition,
    drop_partition,
    record_key,
    released_owner,
    released_records,
)

_RESULT_STORE = "context.result_store"


class _ResultStore(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    versions: tuple[dict[str, JsonValue], ...] = ()
    completions: tuple[dict[str, JsonValue], ...] = ()


class _VersionRef(BaseModel):
    model_config = ConfigDict(frozen=True)

    version_id: str


def _owner_of(item: StoredJson) -> tuple[str, ...]:
    work_item_id = item.get("work_item_id")
    return () if work_item_id is None else (str(work_item_id),)


def _split(
    items: Iterable[tuple[StoredJson, tuple[str, StoredJson]]],
) -> tuple[list[tuple[str, StoredJson]], list[tuple[str, StoredJson]]]:
    """The records of WorkItems, and those that belong to none."""

    of_work: list[tuple[str, StoredJson]] = []
    of_goals: list[tuple[str, StoredJson]] = []
    for item, record in items:
        (of_work if _owner_of(item) else of_goals).append(record)
    return of_work, of_goals


def move_results(connection: sqlite3.Connection) -> None:
    owner = released_owner(connection)
    if owner is None or owner.scope != "context":
        return
    for record in tuple(released_records(connection, _RESULT_STORE)):
        store = _ResultStore.model_validate_json(record.body)
        versions, goal_versions = _split(
            (
                item,
                (
                    record_key(
                        *_owner_of(item),
                        _VersionRef.model_validate(item["ref"]).version_id,
                    ),
                    {"seq": seq, "version": item},
                ),
            )
            for seq, item in enumerate(store.versions)
        )
        publications, goal_publications = _split(
            (
                item,
                (
                    record_key(*_owner_of(item), str(seq)),
                    {"seq": seq, "publication": item},
                ),
            )
            for seq, item in enumerate(store.completions)
        )
        for partition, records in (
            ("context.work_result_version", versions),
            ("context.work_result_publication", publications),
            ("context.goal_result_version", goal_versions),
            ("context.goal_result_publication", goal_publications),
        ):
            add_partition(connection, partition, records, changed=record.changed)
    drop_partition(connection, _RESULT_STORE)


__all__ = ["move_results"]
