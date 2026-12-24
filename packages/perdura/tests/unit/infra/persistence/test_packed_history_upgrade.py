"""Large record payloads are stored packed and read back as they were written.

Only a settled operation outside an executing Run leaves the current state. A
running native Context writes packed payloads, and a restart reads back the
state it derived.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from helpers.aging_context import (
    open_aging_context,
    recover_aging_context,
)
from perdura.infra.persistence.message_log.packed_history_upgrade import (
    settled_outside_execution,
)
from perdura.infra.persistence.message_log.record_payload import (
    PACK_THRESHOLD_BYTES,
    pack_record_payload,
    unpack_record_payload,
)

pytestmark = [pytest.mark.anyio, pytest.mark.no_dashboard_release_input]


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
