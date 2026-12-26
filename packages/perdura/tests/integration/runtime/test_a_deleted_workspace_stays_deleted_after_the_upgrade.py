"""An Instance a person deleted a workspace of opens whole after the upgrade.

The released v0.1.4 keeps only the identities of a deleted workspace in its
directory. Every other workspace opens, Personal still waits for the one it
opened, and the deleted one is answered as deleted.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import anyio
import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import converse
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import configure_local_provider
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.kernel.context.delegation import DELEGATION_SETTLED
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_RELEASED = (
    Path(__file__).parents[2]
    / "fixtures/persisted/released_deleted_workspace_1/deleted_workspace"
)


async def _listed(host: LaneHost) -> dict[str, str]:
    page = await host.http.get(
        "/ui-api/v1/workspaces", params={"include_archived": "true"}
    )
    assert page.status_code == 200, page.text
    return {item["context_id"]: item["availability"] for item in page.json()["items"]}


def _facts(root: Path) -> dict[str, int]:
    """How many facts the log of each Context holds."""

    held: dict[str, int] = {}
    for store in sorted((root / "contexts").glob("*/domain.db")):
        with closing(sqlite3.connect(f"file:{store}?mode=ro", uri=True)) as connection:
            (count,) = connection.execute("SELECT count(*) FROM message_log").fetchone()
        held[store.parent.name] = int(count)
    return held


async def test_every_other_workspace_opens_and_the_deleted_one_stays_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "instance", root)
    ids = json.loads((_RELEASED / "identities.json").read_text())
    personal = ContextId(ids["personal_id"])
    # The waiting workspace ends its WorkItem when it is reminded of it.
    tasks = {"idle_reminded": 'await item.complete(result="Built.")'}
    with DelegatedWorkInference(*["Seen."] * 3, tasks=tasks) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                opened = await view_context(server.services.runtime, personal)
            listed = await _listed(host)
            deleted = await host.http.get(f"/ui-api/v1/contexts/{ids['deleted_id']}")
            await converse(host, ids["kept_id"], "Is the ledger kept?")
            await wait_for_context_state(
                server,
                context_id=personal,
                predicate=lambda state: bool(state.inputs_named(DELEGATION_SETTLED))
                and parked(state),
                what="Personal to hear how the work it handed over ended",
            )
        first = _facts(root)
        async with open_lane_host(root) as host:
            again = await _listed(host)
        second = _facts(root)

    assert listed == {ids["kept_id"]: "available", ids["opened_id"]: "available"}
    assert again == listed
    assert [str(sent.receiver_context_id) for sent in opened.delegations] == [
        ids["opened_id"]
    ]
    assert deleted.status_code == 410
    assert second == first
