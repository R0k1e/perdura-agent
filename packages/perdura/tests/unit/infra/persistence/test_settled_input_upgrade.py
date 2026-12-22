"""Revision 2 releases settled-execution input and prompt copies.

Each case drives one Context through a real ContextActor on SQLite. A store
that holds the backlog an earlier revision left -- every failed execution's
carried deliveries and a full prompt copy per Step -- goes through the
registered upgrade, and the state a restart reads back keeps the same unread
input and the same rendered prompts with none of the dead rows.
"""

from __future__ import annotations

import sqlite3
from hashlib import sha256
from pathlib import Path

import pytest
from helpers.aging_context import (
    CONTEXT_ID,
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
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

pytestmark = [pytest.mark.anyio, pytest.mark.no_dashboard_release_input]

_PROMPT = ActorStatePartition.CONTEXT_STEP_PROMPT.value
_DELIVERY = ActorStatePartition.CONTEXT_RUN_INBOX_DELIVERY.value
FAILURES = 4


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


async def test_a_new_decision_stores_its_prompt_as_a_log_reference(
    tmp_path: Path,
) -> None:
    async with open_aging_context(tmp_path) as context:
        await context.read_wake("first", decided=True)
        await context.read_wake("second", decided=True)
        live = context.state.step_prompts.records
    assert len(live) == 2
    rows = _prompt_rows(tmp_path / "domain.db")
    assert len(rows) == 2
    assert all(is_prompt_reference(row) for row in rows)
    assert all(len(row) < 200 for row in rows)

    recovered = await recover_aging_context(tmp_path, context.definitions)

    assert recovered.step_prompts.records == live
    assert [
        record.recorded_visible_messages for record in recovered.step_prompts.records
    ] == [record.recorded_visible_messages for record in live]


async def test_the_upgrade_releases_a_seeded_backlog_and_keeps_the_rendered_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "perdura.kernel.context.reduced_message.release_ended_run_carries",
        lambda state, run_id: state,
    )
    async with open_aging_context(tmp_path) as context:
        await context.read_wake("settled", decided=True)
        for index in range(FAILURES):
            await context.failing_wake(f"failing-{index}")
        before: ContextState = context.state
    database = tmp_path / "domain.db"
    seeded = before.inbox.deliveries
    assert len(seeded) > len({delivery.message_id for delivery in seeded})

    expected = before
    for run in before.runs:
        expected = release_ended_run_carries(expected, run.invocation.run_id)
    assert len(expected.inbox.deliveries) < len(seeded)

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

    recovered = await recover_aging_context(tmp_path, context.definitions)

    assert recovered.inbox.deliveries == expected.inbox.deliveries
    assert recovered.step_prompts.records == before.step_prompts.records
    assert pending_context_deliveries(recovered) == pending_context_deliveries(before)
    assert recovered.record.context_id == CONTEXT_ID
