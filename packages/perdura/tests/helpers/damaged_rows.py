"""Damage the rows of a Context's store, and see what the Host states of it."""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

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


@contextmanager
def damaged_rows(
    root: Path, context_id: str, kind: str, *, keys: Collection[str] | None = None
) -> Iterator[None]:
    """Rows of one kind are unreadable inside, and as they were afterwards.

    ``keys`` are the rows of that kind to damage; without it all of them are.
    """

    store = context_store_path(root, ContextId(context_id))
    with damaged_store_rows(store, kind, keys=keys):
        yield


@contextmanager
def damaged_store_rows(
    store: Path, kind: str, *, keys: Collection[str] | None = None
) -> Iterator[None]:
    """`damaged_rows` for a store that no Host holds."""

    with (
        closing(
            sqlite3.connect(store, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        ) as connection,
        connection,
    ):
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
    yield
    with (
        closing(
            sqlite3.connect(store, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        ) as connection,
        connection,
    ):
        connection.executemany("UPDATE object SET body = ? WHERE number = ?", kept)
