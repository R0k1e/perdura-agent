"""Work a released Agent handed to a workspace tells it how it ended.

The released v0.1.4 told the Agent that opened a workspace when the
workspace's goal settled. After the upgrade a goal still open is a native
delegation of that Agent: the workspace owns its WorkItem and Personal hears
its end once, here a completion after the idle reminder, and a restart tells
nothing again. A workspace that owes its creator nothing is no delegation, and
a goal longer than a task stays whole in the request the workspace reads.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView, view_context
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import configure_local_provider
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.api.http.deps import HostServerState
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.infra.persistence.message_log.released_upgrade.stored_records import (
    released_records,
    rewrite_record,
)
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.delegation import (
    DELEGATION_SETTLED,
    DELEGATION_TASK_MAX_CHARS,
    DelegationSettled,
)
from perdura.kernel.context.rows import DELEGATION, MESSAGE, WORK_ITEM
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ContextId, LogPosition

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_RELEASED = Path(__file__).parents[2] / "fixtures/persisted/released_step_work_1"
# The workspace ends its WorkItem when it is reminded of it.
_END_WHEN_REMINDED = {"idle_reminded": 'await item.complete(result="Not built.")'}


def _released(tmp_path: Path, scenario: str) -> tuple[Path, dict[str, object]]:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / scenario / "instance", root)
    return root, json.loads((_RELEASED / scenario / "identities.json").read_text())


async def _reached(
    server: HostServerState,
    context_id: ContextId,
    predicate: Callable[[ContextView], bool],
    what: str,
) -> ContextView:
    # An upgraded store opens its Contexts when something asks for one.
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await view_context(server.services.runtime, context_id)
    return await wait_for_context_state(
        server, context_id=context_id, predicate=predicate, what=what
    )


def _told(state: ContextView) -> list[DelegationSettled]:
    return [
        DelegationSettled.model_validate(entry.body)
        for entry in state.inputs_named(DELEGATION_SETTLED)
    ]


async def test_a_hand_off_left_open_tells_its_creator_how_it_ended_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, identities = _released(tmp_path, "child_unpublished")
    personal = ContextId(str(identities["personal_id"]))
    workspace = ContextId(str(identities["workspace_id"]))
    with DelegatedWorkInference(
        "Seen.", "Seen.", "Seen.", tasks=_END_WHEN_REMINDED
    ) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            child = await _reached(
                server,
                workspace,
                lambda state: not state.open_work and parked(state),
                "the workspace to go on, return and end its WorkItem",
            )
            told = await _reached(
                server,
                personal,
                lambda state: bool(_told(state)) and parked(state),
                "Personal to hear how its work ended",
            )
        asked = inference.request_count
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            await _reached(server, workspace, parked, "the workspace to open again")
            again = await _reached(server, personal, parked, "Personal to open again")
        assert inference.request_count == asked
    (item,) = child.work_items
    assert item.phase is WorkPhase.COMPLETED
    assert item.delegation is not None
    assert item.delegation.delegator_context_id == personal
    (delegation,) = told.delegations
    assert (delegation.receiver_context_id, delegation.work_item_id) == (
        workspace,
        item.work_item_id,
    )
    (settled,) = _told(told)
    assert settled.outcome.phase is WorkPhase.COMPLETED
    assert _told(again) == [settled]
    assert len(again.inferences) == len(told.inferences)


# A settled goal owes nothing, and neither does one whose result Personal was
# told and after which it asked the workspace nothing.
@pytest.mark.parametrize("scenario", ["delegated", "namespace_kinds", "children_told"])
async def test_a_workspace_that_owes_its_creator_nothing_is_no_delegation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    root, identities = _released(tmp_path, scenario)
    personal = ContextId(str(identities["personal_id"]))
    with DelegatedWorkInference(tasks={}) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            opener = await _reached(
                host_server_state(host.app), personal, parked, "Personal to open"
            )
    assert opener.delegations == ()


async def test_a_long_goal_stays_whole_in_the_request(tmp_path: Path) -> None:
    root, identities = _released(tmp_path, "child_unpublished")
    workspace = ContextId(str(identities["workspace_id"]))
    store = context_store_path(root, workspace)
    goal = "Build the tiny tracker app. " * 200
    with closing(sqlite3.connect(store)) as connection, connection:
        (stored,) = released_records(connection, "context.metadata")
        rewrite_record(
            connection,
            "context.metadata",
            stored.key,
            {**stored.fields, "goal": goal},
        )
    contexts = tuple(sorted((root / "contexts").glob("*/domain.db")))
    report = await run_message_log_generation_upgrades(
        root, (root / "_instance/db/domain.db", *contexts)
    )
    assert report.not_upgraded == ()
    creator = context_store_path(root, ContextId(str(identities["personal_id"])))
    with closing(sqlite3.connect(creator)) as connection:
        rows = RowReader(SQLiteRows(connection, LogPosition(0)))
        (sent,) = rows.where(DELEGATION, "live", "1")
    with closing(sqlite3.connect(store)) as connection:
        rows = RowReader(SQLiteRows(connection, LogPosition(0)))
        (item,) = rows.where(WORK_ITEM, "request", str(sent.request_message_id))
        request = rows.get(MESSAGE, str(sent.request_message_id))
    assert sent.receiver_context_id == workspace
    assert sent.work_item_id == item.work_item_id
    assert item.delegation is not None
    assert request is not None
    assert isinstance(request.content, TextMessageContent)
    assert request.content.text == goal
    assert len(item.goal) <= DELEGATION_TASK_MAX_CHARS
    assert goal.startswith(item.goal.rpartition("\n")[0])
    assert str(item.delegation.request_message_id) in item.goal
