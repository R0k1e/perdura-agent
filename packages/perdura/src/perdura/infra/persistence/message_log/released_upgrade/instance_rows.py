"""Move every object of a released Instance store into a row of its own."""

from __future__ import annotations

import json
import sqlite3

from perdura.abi.execution.sandbox_policy import migrate_persisted_security
from perdura.kernel.instance.rows import INSTANCE_KINDS, SETTINGS
from perdura.kernel.instance.settings_models import (
    InstanceSettingsState,
    migrate_persisted_retention_key,
)
from pydantic import JsonValue, TypeAdapter

from ..object_rows import SQLiteRows
from .stored_records import (
    RELEASED_TABLES,
    released_owner,
    released_partitions,
    released_records,
)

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
_NAMES = TypeAdapter(tuple[str, ...])


def _current_settings(body: str) -> str:
    """The settings this build has, under its names and with the values they had."""

    # The first released builds had no ceiling setting and used this one.
    released = {"observation_window_ceiling": 30, **_SETTINGS.validate_json(body)}
    renamed = _SETTINGS.validate_json(
        json.dumps(
            migrate_persisted_security(migrate_persisted_retention_key(released))
        )
    )
    known = InstanceSettingsState.model_fields
    settings = {name: value for name, value in renamed.items() if name in known}
    was_set = _NAMES.validate_python(renamed.get("explicit_fields", ()))
    settings["explicit_fields"] = [name for name in was_set if name in known]
    return SETTINGS.decode("singleton", json.dumps(settings)).model_dump_json(
        by_alias=True
    )


def write_instance_rows(connection: sqlite3.Connection) -> None:
    """Write each record as a row, then drop the tables that held it."""

    owner = released_owner(connection)
    if owner is None or owner.scope != "instance":
        return
    held = released_partitions(connection)
    known = {*_RELEASED_PARTITIONS.values(), _ROOT_PARTITION}
    if held != known:
        raise ValueError(
            "A released Instance store holds other partitions than its release "
            f"wrote; missing={sorted(known - held)!r} unknown={sorted(held - known)!r}"
        )
    rows = SQLiteRows(connection, owner.position)
    for kind in INSTANCE_KINDS:
        for record in tuple(
            released_records(connection, _RELEASED_PARTITIONS[kind.name])
        ):
            body = _current_settings(record.body) if kind is SETTINGS else record.body
            row = kind.decode(record.key, body)
            rows.put(kind.name, record.key, body, kind.lookup_values(row))
    for table in (*RELEASED_TABLES, "run_projection"):
        connection.execute(f"DROP TABLE IF EXISTS {table}")


__all__ = ["write_instance_rows"]
