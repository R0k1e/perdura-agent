"""A released Instance store holds the same objects as rows after its upgrade."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tarfile
from contextlib import closing
from pathlib import Path

import pytest
from helpers.instance_actor import committed_rows, open_instance_log
from helpers.sqlite_transaction import sqlite_transaction
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    upgrade_message_log_generation,
)
from perdura.infra.persistence.instance.store_layout import instance_message_log_path
from perdura.infra.persistence.message_log.generation_upgrade import (
    default_generation_migrator_chain,
)
from perdura.infra.persistence.message_log.record_payload import unpack_record_payload
from pydantic import JsonValue

pytestmark = pytest.mark.anyio

_FIXTURES = Path(__file__).parents[3] / "fixtures" / "persisted"
_LOG = Path("_instance/db/domain.db")
_SETTINGS = "instance.settings"
_PERSONAL = "instance.context_root"
# Names of the released settings that this build changed.
_RENAMED = {"retention_max_traces": "retention_max_diagnostics"}
# Held as rows of their own; the settings row leaves them empty.
_ROWS_OF_THEIR_OWN = {"models": [], "secret_bindings": []}


def _generation(store: Path) -> int:
    with closing(
        sqlite3.connect(f"{store.as_uri()}?mode=ro&immutable=1", uri=True)
    ) as connection:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])


_RELEASED = sorted(
    store.parents[2]
    for store in _FIXTURES.glob(f"**/{_LOG}")
    if _generation(store) == 1
)

type _Records = list[tuple[str, dict[str, JsonValue]]]


def _copy(released: Path, tmp_path: Path) -> Path:
    root = tmp_path / "instance"
    shutil.copytree(released, root, symlinks=True)
    return root


def _records(store: Path) -> _Records:
    with closing(sqlite3.connect(store)) as connection:
        return [
            (partition, json.loads(unpack_record_payload(payload)))
            for partition, payload in connection.execute(
                "SELECT partition, payload_json FROM actor_state_record "
                "ORDER BY partition, ordinal"
            )
        ]


def _history(store: Path) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(store)) as connection:
        return connection.execute("SELECT * FROM message_log ORDER BY seq").fetchall()


def _upgrade(root: Path) -> None:
    upgrade_message_log_generation(
        root,
        instance_message_log_path(root),
        chain=default_generation_migrator_chain(),
    )


def _bodies(objects: _Records) -> list[str]:
    return sorted(json.dumps(body, sort_keys=True) for _kind, body in objects)


def test_released_instance_stores_are_captured() -> None:
    assert _RELEASED


@pytest.mark.parametrize(
    "released", _RELEASED, ids=lambda root: str(root.relative_to(_FIXTURES))
)
async def test_every_record_becomes_the_row_that_says_the_same(
    released: Path, tmp_path: Path
) -> None:
    root = _copy(released, tmp_path)
    store = instance_message_log_path(root)
    records, history = _records(store), _history(store)

    _upgrade(root)

    with closing(sqlite3.connect(store)) as connection:
        rows = [
            (kind, json.loads(unpack_record_payload(_text(body))))
            for kind, body in connection.execute("SELECT kind, body FROM object")
        ]
        tables = {
            name
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'table'"
            )
        }
    assert not {name for name in tables if name.startswith("actor_state")}
    assert _history(store) == history
    assert _bodies([row for row in rows if row[0] != "settings"]) == _bodies(
        [record for record in records if record[0] not in {_SETTINGS, _PERSONAL}]
    )

    (stored,) = (body for partition, body in records if partition == _SETTINGS)
    (settings,) = (body for kind, body in rows if kind == "settings")
    released_settings = {
        _RENAMED.get(name, name): value for name, value in stored.items()
    }
    released_settings.pop("code_context_keep_steps", None)
    if released.parent.name == "grants_and_blocks":
        # A grant becomes an always-allow entry; its own test names each one.
        kept = released_settings["always_allow"]
        assert len(settings["always_allow"]) > len(kept)
        assert all(entry in settings["always_allow"] for entry in kept)
        released_settings["always_allow"] = settings["always_allow"]
    assert {**settings, **released_settings} == settings
    added = {
        name: settings[name] for name in settings.keys() - released_settings.keys()
    }
    assert added.pop("observation_window_ceiling", 30) == 30
    assert added == {name: _ROWS_OF_THEIR_OWN[name] for name in added}

    log = await open_instance_log(store)
    try:
        held = await committed_rows(log)
    finally:
        await log.close()
    (personal,) = (body for partition, body in records if partition == _PERSONAL)
    assert held.contexts.personal_context_id == personal["personal_context_id"]
    assert held.log_position == len(history)


async def test_only_a_setting_of_this_build_stays_called_set(tmp_path: Path) -> None:
    packed = _FIXTURES / "released_lived_instance_1" / "instance.tar.xz"
    with tarfile.open(packed) as released:
        released.extractall(tmp_path, filter="data")
    root = tmp_path / "instance"
    store = instance_message_log_path(root)
    (stored,) = (body for kind, body in _records(store) if kind == _SETTINGS)
    was_set = stored["explicit_fields"]
    assert isinstance(was_set, list)

    _upgrade(root)

    with closing(sqlite3.connect(store)) as connection:
        ((body,),) = connection.execute(
            "SELECT body FROM object WHERE kind = 'settings'"
        )
    settings = json.loads(unpack_record_payload(_text(body)))
    now = [_RENAMED.get(str(name), str(name)) for name in was_set]
    assert settings["explicit_fields"] == sorted(
        name for name in now if name in settings
    )
    # One setting that a person had set has another name now, and one is gone.
    assert set(was_set) - set(settings) == {
        "retention_max_traces",
        "code_context_keep_steps",
    }


def _text(body: bytes) -> str | bytes:
    return body if body.startswith(b"\x01") else body.decode("utf-8")


@pytest.mark.parametrize(
    ("damage", "named"),
    [
        (
            "UPDATE actor_state_record SET payload_json = "
            "replace(payload_json, 'false', 'true') "
            "WHERE partition = 'instance.settings'",
            "record is damaged.*instance.settings",
        ),
        (
            "INSERT INTO actor_state_partition SELECT 'instance.unheard', "
            "record_count, last_changed_position FROM actor_state_partition LIMIT 1",
            "instance.unheard",
        ),
    ],
    ids=["a_changed_record", "a_partition_no_release_wrote"],
)
async def test_a_released_store_that_is_not_what_its_release_wrote_is_refused(
    tmp_path: Path, damage: str, named: str
) -> None:
    root = _copy(_RELEASED[0], tmp_path)
    store = instance_message_log_path(root)
    with sqlite_transaction(store) as connection:
        assert connection.execute(damage).rowcount == 1
    records = _records(store)

    with pytest.raises(Exception, match=named):
        _upgrade(root)
    assert _records(store) == records
