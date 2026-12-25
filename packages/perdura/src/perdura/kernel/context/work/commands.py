"""Canonical Job-scope Work Commands and deterministic Message batches."""

from __future__ import annotations

from perdura.primitive.identities import CommandName

CREATE_WORK = CommandName("work.create")
START_WORK = CommandName("work.start")
UPDATE_WORK = CommandName("work.update")
COMPLETE_WORK = CommandName("work.complete")
CANCEL_WORK = CommandName("work.cancel")


__all__ = [
    "CANCEL_WORK",
    "COMPLETE_WORK",
    "CREATE_WORK",
    "START_WORK",
    "UPDATE_WORK",
]
