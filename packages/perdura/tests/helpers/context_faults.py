"""Two ways a Context stops working: its writer fails, or its rows do not read.

They are different. The rows of a Context whose writer failed still answer.
"""

from pathlib import Path

from perdura.infra.persistence.context.layout import context_store_path
from perdura.primitive.identities import ContextId

from helpers.sqlite_transaction import sqlite_transaction


def refuse_commits(instance_root: Path, context_id: ContextId) -> None:
    """The next Command that changes a row fails its owner; reads go on."""

    with sqlite_transaction(context_store_path(instance_root, context_id)) as store:
        for change in ("INSERT", "UPDATE"):
            store.execute(
                f"CREATE TRIGGER refuse_{change.lower()} BEFORE {change} ON object "
                "BEGIN SELECT RAISE(ABORT, 'injected owner commit failure'); END"
            )


def damage_rows(instance_root: Path, context_id: ContextId) -> None:
    """Nobody can read who the Context is or what it holds."""

    with sqlite_transaction(context_store_path(instance_root, context_id)) as store:
        store.execute("UPDATE object SET body = '{}' WHERE kind = 'context'")


__all__ = ["damage_rows", "refuse_commits"]
