"""Damage the rows of a Context's store, and see what the Host states of it."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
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
def damaged_rows(root: Path, context_id: str, kind: str) -> Iterator[None]:
    """Every row of one kind is unreadable inside, and as it was afterwards."""

    store = context_store_path(root, ContextId(context_id))
    with (
        closing(
            sqlite3.connect(store, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        ) as connection,
        connection,
    ):
        kept = connection.execute(
            "SELECT body, number FROM object WHERE kind = ?", (kind,)
        ).fetchall()
        assert kept
        connection.execute(
            "UPDATE object SET body = ? WHERE kind = ?", (_UNREADABLE, kind)
        )
    yield
    with (
        closing(
            sqlite3.connect(store, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        ) as connection,
        connection,
    ):
        connection.executemany("UPDATE object SET body = ? WHERE number = ?", kept)
