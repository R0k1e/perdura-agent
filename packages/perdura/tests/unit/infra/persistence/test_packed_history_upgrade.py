"""Revision 3 packs record payloads and keeps only executing Steps whole.

A store written as revision 2 wrote every current Step with its execution
record and every payload as text. The registered step rewrites that store in
place: the immutable log and every record payload stay byte-identical once
unpacked, settled current Steps lose their execution, and the file holds no
free pages. Revision 6 then turns each input, with its frame and Run
deliveries, into one Inbox entry. The Step records come from a store the Step runtime wrote
(`fixtures/persisted/context_step_history_1`). A running native Context
writes packed payloads, and a restart reads back the state it derived.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from hashlib import sha256
from pathlib import Path

import pytest
from helpers.aging_context import (
    aging_definitions,
    open_aging_context,
    recover_aging_context,
)
from helpers.first_version_store import (
    remove_grounded_write_projection,
    remove_pending_event_projection,
)
from helpers.revision5_partitions import kind_rows, revision5_identity
from perdura.infra.persistence.message_log.generation_materialization import (
    plan_message_log_generation,
    publish_message_log_upgrade,
)
from perdura.infra.persistence.message_log.packed_history_upgrade import (
    settled_outside_execution,
)
from perdura.infra.persistence.message_log.record_payload import (
    PACK_THRESHOLD_BYTES,
    pack_record_payload,
    unpack_record_payload,
)
from perdura.infra.persistence.message_log.released_upgrade.retired import stored_under
from perdura.infra.persistence.message_log.schema import (
    CURRENT_MESSAGE_LOG_GENERATION,
    read_store_generation,
)
from perdura.kernel.context.partitions.inbox import (
    CONTEXT_INBOX_ENTRY,
    CONTEXT_INBOX_SETTLED,
)
from perdura.kernel.context.partitions.legacy_execution import CONTEXT_CURRENT_STEP
from perdura.kernel.context.partitions.resource import CONTEXT_GROUNDED_WRITE_VERSION

pytestmark = [pytest.mark.anyio, pytest.mark.no_dashboard_release_input]

_CURRENT_STEP = stored_under(CONTEXT_CURRENT_STEP)
# A received input, or a fact only a Run received, keyed by its id.
_INPUTS = frozenset(("context.conversation_input", "context.run_inbox_frame"))
# Revision 6 replaces these with Inbox entries and Work results.
_REPLACED = _INPUTS | {"context.run_inbox_delivery", "context.result_store"}
_INBOX = frozenset(
    (stored_under(CONTEXT_INBOX_ENTRY), stored_under(CONTEXT_INBOX_SETTLED))
)
# Two decided wakes whose current Steps kept their execution, as revision 2 did.
_HELD_STEPS = (
    Path(__file__).parents[3]
    / "fixtures"
    / "persisted"
    / "context_step_history_1"
    / "held_steps"
    / "domain.db"
)


def _records(
    database: Path, *, merged: bool = False
) -> dict[tuple[str, str], tuple[str, str]]:
    """Each record by the partition and key revision 5 kept it under."""

    def identity(partition: str, key: str) -> tuple[str, str]:
        return revision5_identity(partition, key) if merged else (partition, key)

    with sqlite3.connect(database) as connection:
        return {
            identity(partition, key): (unpack_record_payload(payload), digest)
            for partition, key, payload, digest in connection.execute(
                "SELECT partition, record_key, payload_json, payload_sha256 "
                "FROM actor_state_record"
            )
        }


def _log(database: Path) -> list[tuple[object, ...]]:
    with sqlite3.connect(database) as connection:
        return connection.execute("SELECT * FROM message_log ORDER BY seq").fetchall()


def _as_revision_two(database: Path) -> None:
    """Rewrite every packed payload as the text revision 2 stored."""

    with sqlite3.connect(database) as connection:
        for partition, key, packed in connection.execute(
            "SELECT partition, record_key, payload_json FROM actor_state_record "
            "WHERE typeof(payload_json) = 'blob'"
        ).fetchall():
            connection.execute(
                "UPDATE actor_state_record SET payload_json = ? "
                "WHERE partition = ? AND record_key = ?",
                (unpack_record_payload(packed), partition, key),
            )
        remove_pending_event_projection(connection)
        remove_grounded_write_projection(connection)
        connection.execute("PRAGMA user_version = 2")


def test_a_payload_round_trips_and_small_payloads_stay_text() -> None:
    small = '{"a":1}'
    large = '{"body":"' + "abcdefgh" * 400 + '"}'
    assert pack_record_payload(small) == small
    packed = pack_record_payload(large)
    assert isinstance(packed, bytes)
    assert len(packed) < len(large)
    assert unpack_record_payload(packed) == large
    # Text with no gain stays text, so a stored value is never larger than it was.
    noise = "".join(
        chr(33 + (index * 7919) % 90) for index in range(PACK_THRESHOLD_BYTES * 2)
    )
    assert unpack_record_payload(pack_record_payload(noise)) == noise


def test_only_a_settled_operation_outside_an_executing_run_leaves_current_state() -> (
    None
):
    held = {"running": True, "ended": False}
    settled = {"phase": "settled", "outcome": "succeeded"}
    assert settled_outside_execution({**settled, "run_id": "ended"}, held)
    assert settled_outside_execution({**settled, "run_id": None}, held)
    assert not settled_outside_execution({**settled, "run_id": "running"}, held)
    assert not settled_outside_execution(
        {"phase": "executing", "run_id": "ended"}, held
    )
    assert not settled_outside_execution(
        {"phase": "settled", "outcome": None, "run_id": "ended"}, held
    )


async def test_the_upgrade_packs_a_revision_two_store_without_changing_a_record(
    tmp_path: Path,
) -> None:
    database = tmp_path / "domain.db"
    shutil.copyfile(_HELD_STEPS, database)
    _as_revision_two(database)
    before = _records(database)
    log = _log(database)
    assert read_store_generation(database) == 2
    held = [key for key in before if key[0] == _CURRENT_STEP]
    assert held
    assert all(json.loads(before[key][0])["execution"] is not None for key in held)

    publish_message_log_upgrade(database, plan=plan_message_log_generation(database))

    assert read_store_generation(database) == CURRENT_MESSAGE_LOG_GENERATION
    after = _records(database, merged=True)
    # Inputs, their frames and Run deliveries become one Inbox entry each.
    inputs = {key[1] for key in before if key[0] in _INPUTS}
    before = {key: value for key, value in before.items() if key[0] not in _REPLACED}
    entries = {key for key in after if key[0] in _INBOX}
    assert {key[1].split("\0", 1)[0] for key in entries} == inputs
    after = {key: value for key, value in after.items() if key not in entries}
    assert after.keys() == before.keys()
    changed = {key for key in after if after[key] != before[key]}
    assert changed == set(held)
    for key in held:
        text, digest = after[key]
        assert json.loads(text)["execution"] is None
        assert sha256(text.encode("utf-8")).hexdigest() == digest
    assert _log(database) == log
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA freelist_count").fetchone() == (0,)
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert kind_rows(connection, CONTEXT_GROUNDED_WRITE_VERSION, "record_key") == []
        packed = connection.execute(
            "SELECT count(*) FROM actor_state_record WHERE typeof(payload_json) = 'blob'"
        ).fetchone()[0]
    assert packed > 0

    recovered = await recover_aging_context(tmp_path, aging_definitions())
    assert [step.execution for step in recovered.current_steps] == [None, None]
    assert len(recovered.steps) == 2
    assert all(step.execution is not None for step in recovered.steps)


async def test_a_running_store_writes_packed_payloads_and_reads_them_back(
    tmp_path: Path,
) -> None:
    async with open_aging_context(tmp_path) as context:
        await context.read_wake("first", decided=True)
        await context.read_wake("second", decided=True)
        live = context.state
    assert len(live.code_runs.admissions) == 2
    with sqlite3.connect(tmp_path / "domain.db") as connection:
        packed = connection.execute(
            "SELECT count(*) FROM actor_state_record WHERE typeof(payload_json) = 'blob'"
        ).fetchone()[0]
    assert packed > 0
    recovered = await recover_aging_context(tmp_path, context.definitions)
    assert recovered.code_runs == live.code_runs
    assert recovered.inbox == live.inbox
