"""Stores the released v0.1.4 wrote open with the result bodies they keep outside.

A release keeps a large result beside the Context's database, and its current
state names it. The upgrade reads the whole Context while it works on a copy, so
it must find those bodies where the store is, whatever directory the Host was
started in. When a body cannot be read, only that Context is unavailable and its
store stays as the release left it, so a later start upgrades it.

`released_step_work_1/README.md` describes the whole captured set.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from perdura.abi.execution.syscall import OperationOutcome
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.generation_materialization import (
    materialize_current_message_log,
)
from perdura.infra.runtime.process_scratch import ProcessScratch
from perdura.kernel.operation.result_storage import ResultValueRef
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.storage")]

_RELEASED = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "persisted"
    / "released_step_work_1"
)
_STORES = ("delegated", "retired_subscriptions", "three_steps")


def _outside_results(database: Path) -> dict[str, object]:
    """The results the released current state names, read from their files."""

    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        payloads = [
            json.loads(row[0])
            for row in db.execute(
                "SELECT payload_json FROM actor_state_record "
                "WHERE partition = 'context.current_operation'"
            )
        ]
    results: dict[str, object] = {}
    for payload in payloads:
        if payload.get("value_ref") is None:
            continue
        reference = ResultValueRef.model_validate(payload["value_ref"])
        (body,) = database.parent.glob(f"resources/sha256/*/{reference.blob.sha256}")
        results[payload["operation_id"]] = reference.decode(body.read_bytes())
    return results


@pytest.mark.parametrize("store", _STORES)
async def test_every_context_of_a_released_store_opens_and_reads_its_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store: str
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / store / "instance", root)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    async with open_lane_host(root) as host:
        runtime = host_server_state(host.app).services.runtime
        entries = runtime.state.contexts.entries
        assert entries
        read = {}
        expected = {}
        for entry in entries:
            context_id = entry.intent.context_id
            released = context_store_path(_RELEASED / store / "instance", context_id)
            expected |= _outside_results(released)
            state = await runtime.contexts.snapshot(context_id)
            read |= {
                str(operation.operation_id): operation.succeeded_result.value
                for operation in state.operations.operations
                if operation.outcome is OperationOutcome.SUCCEEDED
            }
        assert expected
        assert {key: read.get(key) for key in expected} == expected


async def test_a_store_whose_upgrade_fails_stays_as_the_release_left_it(
    tmp_path: Path,
) -> None:
    released = _RELEASED / "delegated"
    root = tmp_path / "instance"
    shutil.copytree(released / "instance", root)
    identity = json.loads((released / "identities.json").read_text())
    personal_id = ContextId(identity["personal_id"])
    workspace_id = ContextId(identity["workspace_ids"][0])
    owner = context_store_path(root, workspace_id).parent
    (body,) = owner.glob("resources/sha256/*/*")
    missing = tmp_path / "missing"
    body.rename(missing)
    before = {path: path.read_bytes() for path in owner.rglob("*") if path.is_file()}

    async with open_lane_host(root) as host:
        contexts = host_server_state(host.app).services.runtime.contexts
        with pytest.raises(ContextRuntimeUnavailableError):
            await contexts.snapshot(workspace_id)
        after = {path: path.read_bytes() for path in owner.rglob("*") if path.is_file()}
        assert after == before
        await contexts.snapshot(personal_id)

    missing.rename(body)
    async with open_lane_host(root) as host:
        contexts = host_server_state(host.app).services.runtime.contexts
        await contexts.snapshot(workspace_id)


def test_a_retained_read_upgrades_a_copy_far_from_the_result_bodies(
    tmp_path: Path,
) -> None:
    identity = json.loads((_RELEASED / "delegated" / "identities.json").read_text())
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "delegated" / "instance", root)
    source = context_store_path(root, ContextId(identity["workspace_ids"][0]))

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    lease = materialize_current_message_log(source, scratch=ProcessScratch(scratch))

    with lease.acquire() as current:
        assert source.parent not in current.parents
    lease.retire()
