"""Make every Command of one store fail when it commits its facts."""

from __future__ import annotations

from os import PathLike

from helpers.sqlite_transaction import sqlite_transaction


def reject_commits(store: str | PathLike[str]) -> None:
    with sqlite_transaction(store) as connection:
        connection.execute(
            "CREATE TRIGGER reject_commits BEFORE INSERT ON message_log "
            "BEGIN SELECT RAISE(ABORT, 'injected owner commit failure'); END"
        )


def accept_commits(store: str | PathLike[str]) -> None:
    with sqlite_transaction(store) as connection:
        connection.execute("DROP TRIGGER reject_commits")
