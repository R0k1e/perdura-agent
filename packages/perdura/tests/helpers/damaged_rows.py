"""Damage the rows of a Context's store, and see what the Host states of it."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator, Collection, Iterator
from contextlib import asynccontextmanager, closing, contextmanager
from functools import partial
from pathlib import Path

import anyio
import pytest
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
)
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.primitive.identities import ContextId

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS

_UNREADABLE = b"{}"


def captured_refusals(monkeypatch: pytest.MonkeyPatch) -> list[RuntimeDiagnosticDraft]:
    """What the Host states about inputs that no sender can be told of."""

    stated: list[RuntimeDiagnosticDraft] = []
    publish = BindableRuntimeDiagnosticSink.publish

    def capture(sink, diagnostic):
        if diagnostic.code is RuntimeDiagnosticCode.CONTEXT_RESIDENCY_FAILED:
            stated.append(diagnostic)
        publish(sink, diagnostic)

    monkeypatch.setattr(BindableRuntimeDiagnosticSink, "publish", capture)
    return stated


@asynccontextmanager
async def damaged_rows(
    root: Path, context_id: str, kind: str, *, keys: Collection[str] | None = None
) -> AsyncIterator[None]:
    """Rows of one kind are unreadable inside, and as they were afterwards.

    ``keys`` are the rows of that kind to damage; without it all of them are.
    The Host may commit meanwhile. It crosses the event loop between what it
    writes and its COMMIT, so a wait for its lock must leave the loop free.
    """

    store = context_store_path(root, ContextId(context_id))
    kept = await anyio.to_thread.run_sync(partial(_damage, store, kind, keys=keys))
    yield
    await anyio.to_thread.run_sync(_restore, store, kept)


@contextmanager
def damaged_store_rows(
    store: Path, kind: str, *, keys: Collection[str] | None = None
) -> Iterator[None]:
    """`damaged_rows` for a store that nothing writes meanwhile."""

    kept = _damage(store, kind, keys=keys)
    yield
    _restore(store, kept)


@asynccontextmanager
async def damaged_as_its_code_is_submitted(
    root: Path, context_id: str, action: str, *, subscription_id: str
) -> AsyncIterator[None]:
    """A function is damaged by the commit that submits its subscription's next code.

    So that code is stored, and nothing has read its function since.
    """

    store = context_store_path(root, ContextId(context_id))
    damage = partial(_damage_at_submission, store, action, subscription_id)
    kept = await anyio.to_thread.run_sync(damage)
    yield
    await anyio.to_thread.run_sync(_restore, store, kept)


@asynccontextmanager
async def damaged_when_it_is_taken(
    root: Path, context_id: str, kind: str, key: str
) -> AsyncIterator[None]:
    """A row is damaged by the next commit that writes it."""

    store = context_store_path(root, ContextId(context_id))
    kept = await anyio.to_thread.run_sync(_damage_at_the_next_write, store, kind, key)
    yield
    await anyio.to_thread.run_sync(_restore, store, kept)


@asynccontextmanager
async def damaged_as_its_work_is_reminded(
    root: Path, context_id: str, kind: str
) -> AsyncIterator[None]:
    """Rows of one kind are damaged by the commit that reminds an Agent of its work.

    So the reminder is stored, and nothing has read those rows since.
    """

    store = context_store_path(root, ContextId(context_id))
    kept = await anyio.to_thread.run_sync(_damage_at_the_reminder, store, kind)
    yield
    await anyio.to_thread.run_sync(_restore, store, kept)


_DAMAGE_AT_THE_REMINDER = (
    "CREATE TABLE damaged_at_the_reminder (number INTEGER)",
    """
    CREATE TRIGGER damage_at_the_reminder AFTER INSERT ON message_log
    WHEN NEW.name = 'work.idle_reminded'
    BEGIN
        UPDATE object SET body = CAST('{}' AS BLOB)
        WHERE number IN (SELECT number FROM damaged_at_the_reminder);
    END
    """,
)


def _damage_at_the_reminder(store: Path, kind: str) -> _Kept:
    with _writes(store) as connection:
        kept = connection.execute(
            "SELECT body, number FROM object WHERE kind = ?", (kind,)
        ).fetchall()
        assert kept
        for statement in _DAMAGE_AT_THE_REMINDER:
            connection.execute(statement)
        connection.executemany(
            "INSERT INTO damaged_at_the_reminder VALUES (?)",
            [(number,) for _body, number in kept],
        )
    return kept


_DAMAGE_AT_THE_NEXT_WRITE = (
    "CREATE TABLE damaged_at_the_next_write (number INTEGER)",
    """
    CREATE TRIGGER damage_at_the_next_write AFTER UPDATE ON object
    WHEN NEW.number IN (SELECT number FROM damaged_at_the_next_write)
    BEGIN
        UPDATE object SET body = CAST('{}' AS BLOB) WHERE number = NEW.number;
    END
    """,
)


def _damage_at_the_next_write(store: Path, kind: str, key: str) -> _Kept:
    with _writes(store) as connection:
        kept = connection.execute(
            "SELECT body, number FROM object WHERE kind = ? AND key = ?", (kind, key)
        ).fetchall()
        assert len(kept) == 1
        for statement in _DAMAGE_AT_THE_NEXT_WRITE:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO damaged_at_the_next_write VALUES (?)", (kept[0][1],)
        )
    return kept


_DAMAGE_AT_SUBMISSION = (
    "CREATE TABLE damaged_at_submission (number INTEGER, subscription TEXT)",
    """
    CREATE TRIGGER damage_at_submission AFTER INSERT ON object
    WHEN NEW.kind = 'code_run'
    BEGIN
        UPDATE object SET body = CAST('{}' AS BLOB) WHERE number IN (
            SELECT d.number FROM damaged_at_submission AS d
            JOIN object_lookup AS s ON s.value = d.subscription
            JOIN object_lookup AS c ON c.number = s.number
            WHERE s.kind = 'event_occurrence' AND s.name = 'subscription'
            AND c.name = 'code_run' AND c.value = NEW.key
        );
    END
    """,
)


def _damage_at_submission(store: Path, action: str, subscription_id: str) -> _Kept:
    with _writes(store) as connection:
        kept = connection.execute(
            "SELECT body, number FROM object WHERE kind = 'event_action' AND key = ?",
            (action,),
        ).fetchall()
        assert len(kept) == 1
        for statement in _DAMAGE_AT_SUBMISSION:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO damaged_at_submission VALUES (?, ?)",
            (kept[0][1], subscription_id),
        )
    return kept


type _Kept = list[tuple[bytes, int]]


def _damage(store: Path, kind: str, *, keys: Collection[str] | None) -> _Kept:
    with _writes(store) as connection:
        kept = [
            (body, number)
            for body, number, key in connection.execute(
                "SELECT body, number, key FROM object WHERE kind = ?", (kind,)
            ).fetchall()
            if keys is None or key in keys
        ]
        assert kept
        connection.executemany(
            "UPDATE object SET body = ? WHERE number = ?",
            [(_UNREADABLE, number) for _body, number in kept],
        )
    return kept


def _restore(store: Path, kept: _Kept) -> None:
    with _writes(store) as connection:
        for moment in ("at_submission", "at_the_next_write", "at_the_reminder"):
            connection.execute(f"DROP TRIGGER IF EXISTS damage_{moment}")
            connection.execute(f"DROP TABLE IF EXISTS damaged_{moment}")
        connection.executemany("UPDATE object SET body = ? WHERE number = ?", kept)


@contextmanager
def _writes(store: Path) -> Iterator[sqlite3.Connection]:
    with (
        closing(
            sqlite3.connect(store, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        ) as connection,
        connection,
    ):
        yield connection
