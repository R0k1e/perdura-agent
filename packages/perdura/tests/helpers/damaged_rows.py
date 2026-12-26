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
