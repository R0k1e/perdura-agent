"""Turn the grants of released Contexts into always-allow entries, once.

A released Host turned each such grant into an always-allow entry of the
Instance at its next start. The upgrade does it instead, in two places:

- In the Instance store: the rules of each ready Context in the directory, in
  directory order, read from that Context's store as the release left it,
  become the entries the Instance does not hold yet. The runner publishes the
  Instance store before any Context store, so a Context still holds its rules
  until the Instance holding their entries is published.
- In each Context store: the rules that decide nothing are dropped. Blocks and
  rules on messaging accounts stay.

An Instance store upgraded outside its Instance root (a read-only copy) has no
Context stores beside it and gains no entry. A damaged Context store gives no
entry either: its Agent asks again for what those grants allowed. A block makes
no entry, so none is lost with them.
"""

from __future__ import annotations

import json
import sqlite3
from hashlib import sha256
from pathlib import Path

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.kernel.instance.settings_models import CHANGE_INSTANCE_SETTINGS_NAME
from perdura.kernel.messaging.idempotency import derive_ingress_command_id
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from pydantic import JsonValue, TypeAdapter

from ...context.layout import context_store_path
from ...instance.store_layout import instance_private_root
from ..format_identity import PERSISTENCE_FORMAT_REVISION
from ..record_payload import pack_record_payload
from .namespace_owner import store_directory
from .other_store import read_other_store
from .permission_rules import (
    RELEASED_PERMISSION_RULES,
    always_allow_entries,
    released_permission_rules,
    rule_stays,
)
from .stored_records import released_owner, released_records

_DIRECTORY = "instance.context_directory_entry"
_SETTINGS = "instance.settings"
_ENTRY = TypeAdapter(AlwaysAllowEntry)


def add_released_grants_to_always_allow(connection: sqlite3.Connection) -> None:
    """Append the entries the ready Contexts' grants make, in the Instance."""

    owner = released_owner(connection)
    if owner is None or owner.scope != "instance":
        return
    root = _instance_root(connection)
    if root is None:
        return
    rules: list[dict[str, JsonValue]] = []
    for record in released_records(connection, _DIRECTORY):
        entry = json.loads(record.body)
        if entry.get("phase") != "ready":
            continue
        context_id = str(entry["intent"]["context_id"])
        held_rules = _released_rules(context_store_path(root, ContextId(context_id)))
        if held_rules and not _stored_before(connection, context_id, held_rules):
            rules.extend(held_rules)
    entries = always_allow_entries(
        rules, home=Path.home(), instance_private_root=instance_private_root(root)
    )
    if not entries:
        return
    (stored,) = released_records(connection, _SETTINGS)
    settings = json.loads(stored.body)
    held = [
        _ENTRY.validate_python(entry) for entry in settings.get("always_allow") or []
    ]
    added = [
        entry for entry in map(_ENTRY.validate_python, entries) if entry not in held
    ]
    if not added:
        return
    settings["always_allow"] = [
        *settings["always_allow"],
        *(entry.model_dump(mode="json") for entry in added),
    ]
    _write(connection, _SETTINGS, stored.key, json.dumps(settings, sort_keys=True))


def drop_rules_that_decide_nothing(connection: sqlite3.Connection) -> None:
    """Keep only the rules of a released Context that decide something."""

    owner = released_owner(connection)
    if owner is None or owner.scope != "context":
        return
    dropped = [
        record.key
        for record in released_records(connection, RELEASED_PERMISSION_RULES)
        if not rule_stays(json.loads(record.body))
    ]
    if not dropped:
        return
    connection.executemany(
        "DELETE FROM actor_state_record WHERE partition = ? AND record_key = ?",
        [(RELEASED_PERMISSION_RULES, key) for key in dropped],
    )
    kept = connection.execute(
        "SELECT record_key FROM actor_state_record WHERE partition = ? "
        "ORDER BY ordinal",
        (RELEASED_PERMISSION_RULES,),
    ).fetchall()
    connection.executemany(
        "UPDATE actor_state_record SET ordinal = ? "
        "WHERE partition = ? AND record_key = ?",
        [
            (ordinal, RELEASED_PERMISSION_RULES, key)
            for ordinal, (key,) in enumerate(kept)
        ],
    )
    connection.execute(
        "UPDATE actor_state_partition SET record_count = ? WHERE partition = ?",
        (len(kept), RELEASED_PERMISSION_RULES),
    )


def _stored_before(
    connection: sqlite3.Connection,
    context_id: str,
    rules: tuple[dict[str, JsonValue], ...],
) -> bool:
    """Whether a released start already stored the entries of these rules.

    v0.1.4 stored them under one identity made of the Context and the ids of
    all its rules, so a person who removed an entry since kept it removed. An
    archived Agent still holds those rules; its entries are not stored again.
    """

    identity = ",".join(sorted(str(rule["id"]) for rule in rules))
    seed = f"permission-rules:{context_id}:{identity}"
    key = IdempotencyKey(sha256(f"always-allow:{seed}".encode()).hexdigest())
    command_id = derive_ingress_command_id(key, CHANGE_INSTANCE_SETTINGS_NAME)
    return (
        connection.execute(
            "SELECT 1 FROM message_log WHERE command_id = ? LIMIT 1",
            (str(command_id),),
        ).fetchone()
        is not None
    )


def _instance_root(connection: sqlite3.Connection) -> Path | None:
    """The Instance root of a store at `<root>/_instance/db`, else None."""

    directory = store_directory(connection)
    if (
        directory is None
        or directory.name != "db"
        or directory.parent != instance_private_root(directory.parent.parent)
    ):
        return None
    return directory.parent.parent


def _released_rules(store: Path) -> tuple[dict[str, JsonValue], ...]:
    """The rules of a Context store the release left, read without changing it."""

    if not store.is_file():
        return ()

    def rules(context: sqlite3.Connection) -> tuple[dict[str, JsonValue], ...]:
        (revision,) = context.execute("PRAGMA user_version").fetchone()
        if revision == PERSISTENCE_FORMAT_REVISION:
            # Already upgraded: its rules were read when the Instance was.
            return ()
        held = released_permission_rules(context)
        # A rule of another shape is damage of this store, not of the Instance.
        always_allow_entries(held, home=Path.home(), instance_private_root=None)
        for rule in held:
            str(rule["id"])
        return held

    return read_other_store(
        store, rules, damaged=tuple, without="its always-allow grants"
    )


def _write(connection: sqlite3.Connection, partition: str, key: str, body: str) -> None:
    connection.execute(
        "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ? "
        "WHERE partition = ? AND record_key = ?",
        (pack_record_payload(body), sha256(body.encode()).hexdigest(), partition, key),
    )


__all__ = ["add_released_grants_to_always_allow", "drop_rules_that_decide_nothing"]
