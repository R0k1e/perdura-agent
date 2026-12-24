"""Move every object of a released Instance store into a row of its own."""

from __future__ import annotations

import sqlite3
from hashlib import sha256

from perdura.kernel.instance.rows import INSTANCE_KINDS, SETTINGS
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.primitive.identities import LogPosition
from pydantic import JsonValue, TypeAdapter

from ..object_rows import SQLiteRows
from ..record_payload import unpack_record_payload

# The partition each kind's records were stored in.
_RELEASED_PARTITIONS = {
    "context_entry": "instance.context_directory_entry",
    "setup": "instance.setup",
    "settings": "instance.settings",
    "model": "instance.settings_model",
    "secret_binding": "instance.settings_secret_binding",  # pragma: allowlist secret
    "dashboard_seen": "instance.dashboard_seen",
    "package": "instance.plugin_package",
    "binding": "instance.plugin_binding",
    "configuration": "instance.plugin_configuration",
    "selection": "instance.plugin_selection",
    "activation": "instance.plugin_activation",
    "im_discovery": "instance.im_discovery",
    "gateway_profile": "instance.gateway_profile",
    "gateway_session": "instance.gateway_session",
    "gateway_runtime_failure": "instance.gateway_runtime_failure",
    "gateway_runtime_ready": "instance.gateway_runtime_ready",
    "email_connection": "instance.email_connection",
    "email_binding": "instance.email_binding",
    "webhook_endpoint": "instance.webhook_endpoint",
    "webhook_delivery": "instance.webhook_delivery",
    "resource": "instance.resource",
}
# The personal Context's own entry says that it is personal.
_ROOT_PARTITION = "instance.context_root"
_SETTINGS = TypeAdapter(dict[str, JsonValue])


def _current_settings(body: str) -> str:
    """The settings as this build names them, each with the value it had."""

    # The first released builds had no ceiling setting and used this one.
    stored = {"observation_window_ceiling": 30, **_SETTINGS.validate_json(body)}
    return InstanceSettingsState.model_validate(stored).model_dump_json(by_alias=True)


def write_instance_rows(connection: sqlite3.Connection) -> None:
    """Write each record as a row, then drop the tables that held it."""

    scope, position = connection.execute(
        "SELECT scope, position FROM actor_state_root WHERE singleton = 1"
    ).fetchone() or (None, 0)
    if scope != "instance":
        return
    held = {
        str(name)
        for (name,) in connection.execute("SELECT partition FROM actor_state_partition")
    }
    known = {*_RELEASED_PARTITIONS.values(), _ROOT_PARTITION}
    if held != known:
        raise ValueError(
            "A released Instance store holds other partitions than its release "
            f"wrote; missing={sorted(known - held)!r} unknown={sorted(held - known)!r}"
        )
    rows = SQLiteRows(connection, LogPosition(position))
    for kind in INSTANCE_KINDS:
        records = connection.execute(
            "SELECT record_key, payload_json, payload_sha256 FROM actor_state_record "
            "WHERE partition = ? ORDER BY ordinal",
            (_RELEASED_PARTITIONS[kind.name],),
        ).fetchall()
        for key, payload, digest in records:
            body = unpack_record_payload(payload)
            if sha256(body.encode("utf-8")).hexdigest() != digest:
                raise ValueError(
                    f"A stored payload is damaged; kind={kind.name!r} key={key!r}"
                )
            if kind is SETTINGS:
                body = _current_settings(body)
            row = kind.decode(str(key), body)
            rows.put(kind.name, str(key), body, kind.lookup_values(row))
    for table in (
        "actor_state_record",
        "actor_state_partition",
        "actor_state_root",
        "run_projection",
    ):
        connection.execute(f"DROP TABLE IF EXISTS {table}")


__all__ = ["write_instance_rows"]
