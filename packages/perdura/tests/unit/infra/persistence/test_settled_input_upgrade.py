"""Revision 2 releases settled-execution input and prompt copies.

A store the Step runtime wrote (`fixtures/persisted/context_step_history_1`)
holds the backlog an earlier revision left -- every failed execution's carried
deliveries and a full prompt copy per Step. It goes through the registered
upgrade, and the state a restart reads back keeps the same unread input and
the same rendered prompts with none of the dead rows. A native Inference keeps
the prompt it sent in the log alone, so current state never copies it.
"""

from __future__ import annotations

import shutil
import sqlite3
from hashlib import sha256
from pathlib import Path

import pytest
from helpers.aging_context import (
    CONTEXT_ID,
    aging_definitions,
    open_aging_context,
    recover_aging_context,
)
from helpers.first_version_store import (
    remove_grounded_write_projection,
    remove_pending_event_projection,
)
from perdura.infra.persistence.message_log.generation_materialization import (
    plan_message_log_generation,
    publish_message_log_upgrade,
)
from perdura.infra.persistence.message_log.prompt_reference import (
    is_prompt_reference,
    resolve_prompt_reference,
)
from perdura.infra.persistence.message_log.record_payload import (
    unpack_record_payload,
)
from perdura.infra.persistence.message_log.schema import (
    CURRENT_MESSAGE_LOG_GENERATION,
    read_store_generation,
)
from perdura.kernel.context.execution_input import (
    pending_context_deliveries,
    release_ended_run_carries,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

pytestmark = [pytest.mark.anyio, pytest.mark.no_dashboard_release_input]

_PROMPT = ActorStatePartition.CONTEXT_STEP_PROMPT.value
_DELIVERY = ActorStatePartition.CONTEXT_RUN_INBOX_DELIVERY.value
# One decided wake that returned, then four that failed before reading.
_FAILED_BACKLOG = (
    Path(__file__).parents[3]
    / "fixtures"
    / "persisted"
    / "context_step_history_1"
    / "failed_backlog"
    / "domain.db"
)


def _prompt_rows(database: Path) -> list[str]:
    with sqlite3.connect(database) as connection:
        return [
            payload
            for (payload,) in connection.execute(
                "SELECT payload_json FROM actor_state_record WHERE partition = ? "
                "ORDER BY ordinal",
                (_PROMPT,),
            )
        ]


def _inline_prompts_and_downgrade(database: Path) -> None:
    """Make the store look as revision 1 wrote it: full prompt copies inside."""

    with sqlite3.connect(database) as connection:
        rows = connection.execute(
            "SELECT record_key, payload_json FROM actor_state_record "
            "WHERE partition = ?",
            (_PROMPT,),
        ).fetchall()
        for key, payload in rows:
            if is_prompt_reference(payload):
                body = resolve_prompt_reference(connection, payload)
                connection.execute(
                    "UPDATE actor_state_record SET payload_json = ?, "
                    "payload_sha256 = ? WHERE partition = ? AND record_key = ?",
                    (body, sha256(body.encode("utf-8")).hexdigest(), _PROMPT, key),
                )
        for key, partition, packed in connection.execute(
            "SELECT record_key, partition, payload_json FROM actor_state_record "
            "WHERE typeof(payload_json) = 'blob'"
        ).fetchall():
            connection.execute(
                "UPDATE actor_state_record SET payload_json = ? "
                "WHERE partition = ? AND record_key = ?",
                (unpack_record_payload(packed), partition, key),
            )
        remove_pending_event_projection(connection)
        remove_grounded_write_projection(connection)
        connection.execute("PRAGMA user_version = 1")


async def test_a_native_prompt_stays_in_the_log_alone(tmp_path: Path) -> None:
    async with open_aging_context(tmp_path) as context:
        await context.read_wake("first", decided=True)
        await context.read_wake("second", decided=True)
        live = context.state
    database = tmp_path / "domain.db"
    with sqlite3.connect(database) as connection:
        logged = connection.execute(
            "SELECT count(*) FROM message_log WHERE name = 'inference.prompt_recorded'"
        ).fetchone()
        copied = connection.execute(
            "SELECT count(*) FROM actor_state_record WHERE partition = ?", (_PROMPT,)
        ).fetchone()
    assert logged == (2,)
    assert copied == (0,)
    assert live.step_prompts.records == ()

    recovered = await recover_aging_context(tmp_path, context.definitions)

    assert recovered.code_runs == live.code_runs


async def test_the_upgrade_releases_a_seeded_backlog_and_keeps_the_rendered_input(
    tmp_path: Path,
) -> None:
    # The store as it stands, upgraded without the step that releases input.
    current = tmp_path / "current"
    current.mkdir()
    shutil.copyfile(_FAILED_BACKLOG, current / "domain.db")
    publish_message_log_upgrade(
        current / "domain.db", plan=plan_message_log_generation(current / "domain.db")
    )
    definitions = aging_definitions()
    before = await recover_aging_context(current, definitions)
    seeded = before.inbox.deliveries
    assert len(seeded) > len({delivery.message_id for delivery in seeded})

    expected = before
    for run in before.runs:
        expected = release_ended_run_carries(expected, run.invocation.run_id)
    assert len(expected.inbox.deliveries) < len(seeded)

    database = tmp_path / "domain.db"
    shutil.copyfile(_FAILED_BACKLOG, database)
    _inline_prompts_and_downgrade(database)
    assert not any(is_prompt_reference(row) for row in _prompt_rows(database))
    assert read_store_generation(database) == 1
    publish_message_log_upgrade(database, plan=plan_message_log_generation(database))

    assert read_store_generation(database) == CURRENT_MESSAGE_LOG_GENERATION
    assert all(is_prompt_reference(row) for row in _prompt_rows(database))
    with sqlite3.connect(database) as connection:
        stored = connection.execute(
            "SELECT record_count FROM actor_state_partition WHERE partition = ?",
            (_DELIVERY,),
        ).fetchone()
    assert stored == (len(expected.inbox.deliveries),)

    recovered = await recover_aging_context(tmp_path, definitions)

    assert recovered.inbox.deliveries == expected.inbox.deliveries
    assert recovered.step_prompts.records == before.step_prompts.records
    assert pending_context_deliveries(recovered) == pending_context_deliveries(before)
    assert recovered.record.context_id == CONTEXT_ID
