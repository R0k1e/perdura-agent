"""An Instance a person lived with goes on whole after the upgrade.

The store v0.1.4 left holds what ordinary use makes: a workspace deleted, one
archived, one restored, timers used up, cancelled, paused and running, WorkItems
in every phase, Web transfers, settings, shared files and chat accounts. Every
workspace opens, an Agent works on, a timer fires, and the next start adds
nothing.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import anyio
import pytest
from helpers.context_definitions import context_message_registry
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import converse
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost
from helpers.lived_instance import LivedInstance
from helpers.queued_inference import configure_local_provider
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.web_transfer_admission import WebTransferAdmission
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.message_log.format_identity import (
    PERSISTENCE_FORMAT_REVISION,
)
from perdura.infra.persistence.message_log.released_upgrade.stored_records import (
    released_records,
)
from perdura.kernel.context.delegation import WORK_IDLE_REMINDED, WorkIdleReminded
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.inbox.next_inference import forgotten_work
from perdura.primitive.identities import ContextId, OccurredAt
from perdura.primitive.json import canonical_json

pytestmark = pytest.mark.anyio


def _facts(lived: LivedInstance) -> dict[Path, object]:
    """How many facts each log holds, but for what each start says of itself.

    A Host records its start and how each chat account connected. It also tells
    Personal that the email account cannot be reached, for this store has no
    profile of it, and Personal answers. v0.1.4 did the same at each start.
    """

    personal = context_store_path(lived.root, ContextId(lived.ids["personal_id"]))
    held = lived.asked(
        "SELECT count(*) FROM message_log WHERE name NOT LIKE 'runtime.%'"
        " AND name != 'instance.run_manifest_recorded'"
    )
    del held[personal]
    return held


async def _listed(host: LaneHost) -> dict[str, str]:
    page = await host.http.get(
        "/ui-api/v1/workspaces", params={"include_archived": "true"}
    )
    assert page.status_code == 200, page.text
    return {item["context_id"]: item["availability"] for item in page.json()["items"]}


async def test_every_store_of_a_lived_instance_upgrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lived = LivedInstance(tmp_path, monkeypatch)

    report = await run_message_log_generation_upgrades(lived.root, lived.stores())

    assert report.not_upgraded == ()
    assert set(lived.asked("PRAGMA user_version").values()) == {
        PERSISTENCE_FORMAT_REVISION
    }


def _transfers(state: ContextView) -> list[WebTransferAdmission]:
    return [
        operation.host_admission
        for operation in state.operations
        if isinstance(operation.host_admission, WebTransferAdmission)
    ]


def _hourly(state: ContextView) -> EventSubscriptionRecord:
    (record,) = (
        item for item in state.subscriptions if item.subscription.name == "hourly"
    )
    return record


def _next_look(state: ContextView) -> OccurredAt:
    """When the hourly timer of the watching workspace fires next."""

    due = _hourly(state).waits_until
    assert due is not None
    return due


async def test_a_lived_instance_works_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lived = LivedInstance(tmp_path, monkeypatch)
    ids, clock = lived.ids, lived.clock
    watching = ContextId(ids["watch_id"])
    with DelegatedWorkInference(*["Seen."] * 12, tasks={}) as inference:
        await configure_local_provider(lived.root, inference.port, monkeypatch)
        async with lived.opened() as host:
            server = host_server_state(host.app)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                opened = await view_context(server.services.runtime, watching)
                personal = await view_context(
                    server.services.runtime, ContextId(ids["personal_id"])
                )
            listed = await _listed(host)
            deleted = await host.http.get(f"/ui-api/v1/contexts/{ids['deleted_id']}")
            await converse(host, ids["ledger_id"], "Is the ledger kept?")
            clock.move_to(_next_look(opened))
            await wait_for_context_state(
                server,
                context_id=watching,
                predicate=lambda state: _hourly(state).fire_count == 1
                and parked(state),
                what="the hourly timer to wake the watching workspace",
            )
        first = _facts(lived)
        async with lived.opened() as host:
            again = await _listed(host)
        second = _facts(lived)

    assert set(listed) == set(ids.values()) - {ids["personal_id"], ids["deleted_id"]}
    assert set(listed.values()) == {"available"}
    assert again == listed
    assert deleted.status_code == 410
    assert [str(sent.receiver_context_id) for sent in personal.delegations] == [
        ids["opened_id"]
    ]
    assert len(_transfers(opened)) == 4
    assert second == first


def _reminded(state: ContextView) -> list[WorkIdleReminded]:
    return [
        WorkIdleReminded.model_validate(entry.body)
        for entry in state.inputs_named(WORK_IDLE_REMINDED)
    ]


async def test_a_card_of_an_ended_run_no_longer_holds_the_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lived = LivedInstance(tmp_path, monkeypatch)
    watching = ContextId(lived.ids["watch_id"])
    store = context_store_path(lived.root, watching)
    with closing(sqlite3.connect(store)) as connection, connection:
        (card,) = (
            record
            for record in released_records(connection, "context.communication_message")
            if json.loads(record.body)["content"]["kind"] == "interaction_request"
        )
        (run,) = (
            record
            for record in released_records(connection, "context.execution")
            if record.key == json.loads(card.body)["content"]["run_id"]
        )
        ended = canonical_json(
            {
                **run.fields,
                "phase": "succeeded",
                "settled_at": run.fields["transitioned_at"],
                "wait_reason": None,
                "wait_message_ids": [],
            }
        )
        connection.execute(
            "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ? "
            "WHERE partition = 'context.execution' AND record_key = ?",
            (ended, sha256(ended.encode()).hexdigest(), run.key),
        )

    with DelegatedWorkInference(*["Seen."] * 12, tasks={}) as inference:
        await configure_local_provider(lived.root, inference.port, monkeypatch)
        async with lived.opened() as host:
            server = host_server_state(host.app)
            await converse(host, str(watching), "What remains?")
            state = await wait_for_context_state(
                server,
                context_id=watching,
                predicate=lambda view: bool(_reminded(view)) and parked(view),
                what="the Agent to hear of its unfinished work",
            )
    (item,) = (item for item in state.open_work if item.goal == "Wait for the answer")
    assert item.waiting_for is None
    (reminder,) = _reminded(state)
    assert item.work_item_id in reminder.open_work_item_ids


async def test_an_agent_that_rested_before_the_upgrade_is_not_reminded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v0.1.4 left Agents at rest beside open work, and an upgrade asks nothing."""

    lived = LivedInstance(tmp_path, monkeypatch)
    watching = ContextId(lived.ids["watch_id"])
    with DelegatedWorkInference(*["Seen."] * 12, tasks={}) as inference:
        await configure_local_provider(lived.root, inference.port, monkeypatch)
        async with lived.opened() as host:
            server = host_server_state(host.app)
            rested = await wait_for_context_state(
                server, context_id=watching, predicate=parked, what="the Agent to rest"
            )
            await converse(host, lived.ids["watch_id"], "What do you wait for?")
            told = await wait_for_context_state(
                server,
                context_id=watching,
                predicate=lambda state: bool(_reminded(state)) and parked(state),
                what="the Agent to hear of its open work after its answer",
            )
    assert rested.open_work
    assert _reminded(rested) == []
    assert (
        rested.ask(lambda rows: forgotten_work(rows, context_message_registry()))
        is None
    )
    (reminder,) = _reminded(told)
    (answered,) = (
        item
        for item in told.inferences
        if item.origin.operation_id == reminder.after_inference_id
    )
    assert answered.origin.run_id is None
