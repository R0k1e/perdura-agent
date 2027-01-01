"""Every store the released v0.1.4 wrote upgrades in one step and decodes whole.

Each case copies one Instance of `released_step_work_1`, which a v0.1.4 Host
left stopped in one Step-era state, upgrades every store of it with the
registered chain, and reads every row of every store back through its kind.
Every log row of each store stays at its position, and the file holds no free
pages.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from helpers.instance_actor import committed_rows, open_instance_log
from perdura.abi.notice.message_name import parse_message_name
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.message_log.generation_upgrade import (
    CURRENT_MESSAGE_LOG_GENERATION,
)
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.infra.persistence.message_log.payload_bytes import (
    decode_payload_bytes,
    encode_payload_bytes,
)
from perdura.infra.persistence.message_log.record_payload import unpack_record_payload
from perdura.kernel.context.rows import (
    CONTEXT,
    CONTEXT_KINDS,
    EVENT_OCCURRENCE,
    INPUT,
    SUBSCRIPTION,
    UNAVAILABLE_SOURCE,
    WORK_ITEM,
)
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import LogPosition

pytestmark = [pytest.mark.anyio, pytest.mark.no_dashboard_release_input]

_RELEASED = Path(__file__).parents[3] / "fixtures/persisted/released_step_work_1"
_COMMANDS = _RELEASED.with_name("released_commands_1")
_SCENARIOS = sorted(path.name for path in _RELEASED.iterdir() if path.is_dir())


def _revision(store: Path) -> int:
    with sqlite3.connect(f"file:{store}?immutable=1", uri=True) as connection:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])


def _log(store: Path) -> list[tuple[object, ...]]:
    """Every row of the store's log, as stored."""

    with sqlite3.connect(f"file:{store}?immutable=1", uri=True) as connection:
        return connection.execute("SELECT * FROM message_log ORDER BY seq").fetchall()


@pytest.mark.parametrize("scenario", _SCENARIOS)
async def test_a_released_instance_upgrades_and_every_record_decodes(
    tmp_path: Path, scenario: str
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / scenario / "instance", root)
    instance_store = root / "_instance/db/domain.db"
    context_stores = tuple(sorted((root / "contexts").glob("*/domain.db")))
    stores = (instance_store, *context_stores)
    assert {_revision(store) for store in stores} == {1}
    logs = {store: _log(store) for store in stores}

    report = await run_message_log_generation_upgrades(root, stores)

    assert report.not_upgraded == ()
    assert sorted(
        (item.from_generation, item.to_generation) for item in report.upgrades
    ) == [(1, CURRENT_MESSAGE_LOG_GENERATION)] * len(stores)
    log = await open_instance_log(instance_store)
    try:
        instance = await committed_rows(log)
    finally:
        await log.close()
    assert len(instance.contexts.entries) == len(context_stores)
    delivered = False
    for store in stores:
        # Every row stays at its position; only the facts that settle work a
        # stopped Host left open follow them.
        assert _log(store)[: len(logs[store])] == logs[store]
        with sqlite3.connect(f"file:{store}?immutable=1", uri=True) as connection:
            assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert connection.execute("PRAGMA freelist_count").fetchone() == (0,)
    for store in context_stores:
        assert _revision(store) == CURRENT_MESSAGE_LOG_GENERATION
        with _rows(store) as rows:
            # Reading a row checks it against the model of its kind.
            held = {kind.name: rows.all(kind) for kind in CONTEXT_KINDS}
        assert len(held[CONTEXT.name]) == 1
        delivered = delivered or bool(held[INPUT.name])
    # Instance settings were recorded without a person speaking to a Context.
    assert delivered is (scenario != "instance_settings")


@contextmanager
def _rows(store: Path) -> Iterator[RowReader]:
    with closing(sqlite3.connect(f"file:{store}?immutable=1", uri=True)) as connection:
        yield RowReader(SQLiteRows(connection, LogPosition(0)))


def _work_phases(store: Path) -> dict[str, str]:
    """Each stored WorkItem's goal and phase, as the released build stored it."""

    with sqlite3.connect(f"file:{store}?immutable=1", uri=True) as connection:
        rows = connection.execute(
            "SELECT payload_json FROM actor_state_record "
            "WHERE partition = 'context.work_item'"
        ).fetchall()
    items = [json.loads(unpack_record_payload(payload)) for (payload,) in rows]
    return {str(item["goal"]): str(item["phase"]) for item in items}


async def test_an_upgraded_instance_reads_a_removed_gateway_profile(
    tmp_path: Path,
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "instance_settings" / "instance", root)
    store = root / "_instance/db/domain.db"
    name = parse_message_name("gateway.profile_removed")
    with closing(sqlite3.connect(store)) as connection:
        connection.execute(
            "UPDATE message_log SET name = ?, data_json = ? "
            "WHERE seq = (SELECT max(seq) FROM message_log)",
            (name, encode_payload_bytes('{"profile_id":"removed"}')),
        )
        connection.commit()

    await run_message_log_generation_upgrades(root, (store,))
    log = await open_instance_log(store)
    try:
        ((_, _, message),) = await log.read_by_name(name, after=LogPosition(0), limit=1)
        assert message.data.model_dump() == {"profile_id": "removed"}
    finally:
        await log.close()


async def test_work_completed_with_a_retired_wait_notice_survives(
    tmp_path: Path,
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "child_published" / "instance", root)
    stores = tuple(sorted((root / "contexts").glob("*/domain.db")))
    (store,) = (
        path for path in stores if any(row[7] == "work.completed" for row in _log(path))
    )
    with closing(sqlite3.connect(store)) as connection:
        (data,) = connection.execute(
            "SELECT data_json FROM message_log WHERE name = 'work.completed'"
        ).fetchone()
        completed = json.loads(decode_payload_bytes(data))
        completed["context_change"]["lines"][0]["transition"] = "wait_resolved"
        connection.execute(
            "UPDATE message_log SET data_json = ? WHERE name = 'work.completed'",
            (encode_payload_bytes(json.dumps(completed)),),
        )
        connection.commit()

    report = await run_message_log_generation_upgrades(
        root, (root / "_instance/db/domain.db", *stores)
    )
    assert report.not_upgraded == ()
    with _rows(store) as rows:
        assert any(item.phase is WorkPhase.COMPLETED for item in rows.all(WORK_ITEM))


async def test_the_upgrade_keeps_one_copy_of_the_recorded_mailbox(
    tmp_path: Path,
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "three_steps" / "instance", root)
    stores = tuple((root / "contexts").glob("*/domain.db"))
    report = await run_message_log_generation_upgrades(
        root, (root / "_instance/db/domain.db", *stores)
    )
    assert not report.not_upgraded
    for store in stores:
        with closing(
            sqlite3.connect(f"file:{store}?immutable=1", uri=True)
        ) as connection:
            mailbox = next(
                (
                    prompt["turn"]["mailbox_content"]
                    for (frame,) in connection.execute(
                        "SELECT data_json FROM message_log WHERE name = 'syscall.requested'"
                    )
                    if (prompt := json.loads(decode_payload_bytes(frame)).get("prompt"))
                    is not None
                    and prompt["turn"]["mailbox_content"]
                ),
                None,
            )
            if mailbox:
                rows = SQLiteRows(connection, LogPosition(0))
                assert all(
                    json.dumps(mailbox, ensure_ascii=False)[1:-1] not in row.body
                    for row in rows.select("code_run_archive", RowPage())
                )
                return
    pytest.fail("The released fixture needs a recorded mailbox")


@pytest.mark.anyio
async def test_a_work_item_a_released_build_left_created_opens_active(
    tmp_path: Path,
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "retired_subscriptions" / "instance", root)
    stores = tuple(sorted((root / "contexts").glob("*/domain.db")))
    assert {
        goal: phase for store in stores for goal, phase in _work_phases(store).items()
    } == {"Keep the log": "ready"}

    await run_message_log_generation_upgrades(
        root, (root / "_instance/db/domain.db", *stores)
    )

    items: list[WorkItemRecord] = []
    for store in stores:
        with _rows(store) as rows:
            items.extend(rows.all(WORK_ITEM))
    assert [(item.goal, item.phase) for item in items] == [
        ("Keep the log", WorkPhase.ACTIVE)
    ]


def _event_times(store: Path, name: str) -> dict[str, float]:
    """The time of the last fact of this name about each subscription."""

    with closing(sqlite3.connect(f"file:{store}?immutable=1", uri=True)) as connection:
        facts = [
            (json.loads(decode_payload_bytes(payload)), at)
            for payload, at in connection.execute(
                "SELECT data_json, occurred_at FROM message_log "
                "WHERE name = ? ORDER BY seq",
                (name,),
            )
        ]
    return {fact.get("subscription", fact)["subscription_id"]: at for fact, at in facts}


def _pending_times(store: Path) -> dict[str, float]:
    """The times the released Host's timers waited for."""

    with closing(sqlite3.connect(store)) as connection:
        schedules = [
            json.loads(unpack_record_payload(payload))
            for (payload,) in connection.execute(
                "SELECT payload_json FROM actor_state_record "
                "WHERE partition = 'context.schedule'"
            )
        ]
    return {
        schedule["target"]["subscription_id"]: schedule["due_at"]
        for schedule in schedules
        if schedule["phase"] == "pending"
    }


@pytest.mark.parametrize(
    "scenario", sorted(path.name for path in _COMMANDS.iterdir() if path.is_dir())
)
async def test_a_released_subscription_says_when_it_was_registered_and_fired(
    tmp_path: Path, scenario: str
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_COMMANDS / scenario / "instance", root)
    (store,) = (
        path
        for path in sorted((root / "contexts").glob("*/domain.db"))
        if _event_times(path, "event.fired")
    )
    registered = _event_times(store, "event.subscription_registered")
    fired = _event_times(store, "event.fired")
    pending = _pending_times(store)

    await run_message_log_generation_upgrades(root, (store,))

    with _rows(store) as rows:
        held = {
            str(record.subscription.subscription_id): record
            for record in rows.all(SUBSCRIPTION)
        }
        assert rows.all(UNAVAILABLE_SOURCE) == ()
    assert {key: row.registered_at for key, row in held.items()} == registered
    assert {
        key: row.last_fired_at for key, row in held.items() if row.fire_count
    } == fired
    # A timer waits for the time it waited for, and a paused one for none.
    assert {
        key: row.waits_until for key, row in held.items() if row.waits_until is not None
    } == pending


@pytest.mark.parametrize(
    "scenario", sorted(path.name for path in _COMMANDS.iterdir() if path.is_dir())
)
async def test_what_a_released_build_recorded_is_an_occurrence(
    tmp_path: Path, scenario: str
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_COMMANDS / scenario / "instance", root)
    (store,) = (
        path
        for path in sorted((root / "contexts").glob("*/domain.db"))
        if _event_times(path, "event.fired")
    )
    with closing(sqlite3.connect(store)) as connection, connection:
        _refuse_an_arrival(connection)
    log = _log(store)

    await run_message_log_generation_upgrades(root, (store,))

    with closing(sqlite3.connect(store)) as connection:
        facts = [
            (message_id, at, json.loads(decode_payload_bytes(payload)))
            for message_id, at, payload in connection.execute(
                "SELECT message_id, occurred_at, data_json FROM message_log "
                "WHERE name IN ('event.fired', 'event.source_condition_failed') "
                "ORDER BY seq"
            )
        ]
    with _rows(store) as rows:
        held = rows.all(EVENT_OCCURRENCE)
    assert [
        (row.message_id, row.occurred_at, row.source.model_dump(mode="json"))
        for row in held
    ] == [(message_id, at, said["source"]) for message_id, at, said in facts]
    refused = held[-1].refused
    assert refused is not None and refused.detail == "webhook.payload: no such key"
    # Only the command that v0.1.4 had selected and not started still runs.
    assert sum(row.waits for row in held) == (scenario == "pending_command")
    assert _log(store)[: len(log)] == log


def _refuse_an_arrival(connection: sqlite3.Connection) -> None:
    """The fact v0.1.4 recorded when a source condition could not be checked."""

    (payload,) = connection.execute(
        "SELECT data_json FROM message_log WHERE name = 'event.fired' LIMIT 1"
    ).fetchone()
    fired = json.loads(decode_payload_bytes(payload))
    _state_fact(
        connection,
        "event.source_condition_failed",
        {
            "subscription_id": fired["subscription_id"],
            "source": fired["source"],
            "reason": "evaluation_failed",
            "detail": "webhook.payload: no such key",
        },
    )


@pytest.mark.parametrize(
    ("facts", "missing"),
    [
        ((("event.source_unavailable", "file_events"),), True),
        ((("event.source_unavailable", "email"),), False),
        (
            (
                ("event.source_unavailable", "file_events"),
                ("event.source_restored", "file_events"),
            ),
            False,
        ),
    ],
)
async def test_missing_file_events_are_still_missing_after_the_upgrade(
    tmp_path: Path, facts: tuple[tuple[str, str], ...], missing: bool
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_COMMANDS / "live_command" / "instance", root)
    store = next(iter(sorted((root / "contexts").glob("*/domain.db"))))
    with closing(sqlite3.connect(store)) as connection, connection:
        for name, kind in facts:
            _state_source(connection, name, kind)

    await run_message_log_generation_upgrades(root, (store,))

    with _rows(store) as rows:
        assert bool(rows.all(UNAVAILABLE_SOURCE)) is missing


def _state_source(connection: sqlite3.Connection, name: str, kind: str) -> None:
    payload: dict[str, object] = {
        "owner_context_id": "context",
        "source": {"kind": kind},
    }
    if name == "event.source_unavailable":
        payload["reason"] = "It is down."
    _state_fact(connection, name, payload)


def _state_fact(
    connection: sqlite3.Connection, name: str, payload: dict[str, object]
) -> None:
    """Commit one version 1 fact, framed as the last fact of the store is."""

    connection.execute("CREATE TEMP TABLE fact AS SELECT * FROM message_log LIMIT 0")
    connection.execute(
        "INSERT INTO fact SELECT * FROM message_log ORDER BY seq DESC LIMIT 1"
    )
    connection.execute(
        "UPDATE fact SET seq = seq + 1, message_id = ?, command_id = ?, "
        "batch_index = 0, batch_size = 1, schema_version = 1, name = ?, data_json = ?",
        (name, name, name, encode_payload_bytes(json.dumps(payload))),
    )
    connection.execute("INSERT INTO message_log SELECT * FROM fact")
    connection.execute("DROP TABLE fact")
    connection.execute("UPDATE actor_state_root SET position = position + 1")
