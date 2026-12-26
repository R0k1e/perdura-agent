"""A row is found by what it says, or its store says that something is wrong."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, open_context_store, reopen_context_store
from helpers.inbox_entries import inbox_entry
from helpers.lost_lookup import lose_a_lookup
from perdura.infra.persistence.contract_catalog import validate_persisted_structures
from perdura.infra.persistence.structure_digests import LOOKUP_STRUCTURES
from perdura.kernel.context.rows import INPUT
from perdura.kernel.messaging.lookup_digest import lookup_digest
from perdura.kernel.messaging.message_log import (
    MessageLogValidationFailed,
    StoredRowInvalid,
)
from perdura.primitive.identities import MessageId

pytestmark = pytest.mark.anyio


async def test_a_row_found_by_a_value_it_does_not_have_is_damaged(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    store = await open_context_store(
        path, inbox_entry(MessageId("one"), source_context_id=CONTEXT)
    )
    lookup = next(iter(INPUT.lookups))
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "INSERT INTO object_lookup SELECT 'input', ?, 'other', number "
            "FROM object WHERE kind = 'input'",
            (lookup,),
        )
    with pytest.raises(StoredRowInvalid, match="does not say") as refused:
        await store.read(lambda rows: rows.where(INPUT, lookup, "other"))
    assert (refused.value.kind, refused.value.number) == ("input", 2)
    assert len(await store.read(lambda rows: rows.all(INPUT))) == 1
    await store.log.close()


async def test_a_killed_store_that_lost_a_lookup_does_not_open(tmp_path: Path) -> None:
    path = tmp_path / "domain.db"
    store = await open_context_store(
        path, inbox_entry(MessageId("one"), source_context_id=CONTEXT)
    )
    await store.log.close()
    lose_a_lookup(path)
    with pytest.raises(MessageLogValidationFailed, match="lookups_damaged"):
        await reopen_context_store(path)


def test_a_changed_lookup_needs_a_review() -> None:
    assert validate_persisted_structures() == ()
    key = ("context", INPUT.name)
    other = LOOKUP_STRUCTURES["context", "operation"]
    (error,) = validate_persisted_structures(lookups={**LOOKUP_STRUCTURES, key: other})
    assert "what rows are found by changed" in error
    assert "kind='input'" in error


def test_the_digest_of_a_lookup_covers_what_it_calls() -> None:
    lookups = dict(INPUT.lookups)
    name = next(iter(lookups))
    assert lookup_digest(lookups) == lookup_digest(dict(reversed(lookups.items())))
    assert lookup_digest({**lookups, name: lambda _row: "1"}) != lookup_digest(lookups)
