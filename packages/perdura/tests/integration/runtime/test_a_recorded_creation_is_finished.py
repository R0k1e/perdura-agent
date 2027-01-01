"""An Agent whose creation a killed Host left half done is finished or ended.

A creation is recorded in the Instance, its store is made and opened, and the
Instance acknowledges it. The Host is killed at each of these steps, and killed
again at each step while the next start finishes the creation. A creation whose
store is damaged ends instead: the Workspace that asked is told why, once.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
from collections.abc import Callable
from contextlib import closing
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    post_directed_message,
)
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import configure_local_provider, execute_python_turn
from perdura.abi.context import ContextLifecycle
from perdura.abi.observability import ContextOwnerFailure, ContextUnavailableCause
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.runtime import context_supervisor
from perdura.infra.runtime.context_provisioning import LocalContextProvisioning
from perdura.kernel.context import creation_rows
from perdura.kernel.context.creation import AGENT_NOT_CREATED, AgentNotCreated
from perdura.kernel.context.messages import CONTEXT_OPENED
from perdura.kernel.instance.context_provisioning import (
    ContextDirectoryEntry,
    ContextProvisioningPhase,
)
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import (
    IdempotencyKey,
    PublicWorkspaceArchiveRequest,
    PublicWorkspaceDeleteRequest,
)
from returns.result import Success

pytestmark = pytest.mark.anyio

_ASK = "make-the-helper"
_CREATES = execute_python_turn(
    "Create a helper.", "helper = await agents.create('Keep the log')\n'made'"
)
_WORKSPACE = "workspace"
_RELEASED = Path(__file__).parents[2] / "fixtures/persisted/released_half_created_1"
# The steps of a creation, in their order: the Host dies before each.
_STEPS = ("make", "open", "acknowledge")


def _hold_before(
    monkeypatch: pytest.MonkeyPatch, step: str, hold: Callable[[], None]
) -> None:
    """Stop the Host before one step of the creation of a child."""

    def held(*_arguments: object, **_named: object) -> None:
        hold()

    owner, name = {
        "make": (LocalContextProvisioning, "ensure_context"),
        # The store is made with its first rows; its directories come next.
        "open": (context_supervisor, "make_directories"),
        "acknowledge": (LocalContextProvisioning, "acknowledge"),
        # What the parent is told is not committed.
        "tell": (creation_rows, "receive_own_fact"),
    }[step]
    monkeypatch.setattr(owner, name, held)


def _creating(root: Path, connection: Connection, step: str) -> None:
    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        with DelegatedWorkInference(*("Noted.",) * 12, tasks={}) as inference:
            await configure_local_provider(root, inference.port, monkeypatch)
            inference.answer_when(_ASK, _CREATES)
            async with open_lane_host(root) as host:
                workspace = await permitted_workspace_context(host)
                (root.parent / _WORKSPACE).write_text(workspace)
                _hold_before(
                    monkeypatch, step, lambda: hold_host_at_cut(connection, b"")
                )
                await post_directed_message(host, workspace, _ASK)
                await anyio.sleep_forever()

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


def _starting(root: Path, connection: Connection, step: str) -> None:
    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        with DelegatedWorkInference(*("Noted.",) * 12, tasks={}) as inference:
            await configure_local_provider(root, inference.port, monkeypatch)
            _hold_before(monkeypatch, step, lambda: hold_host_at_cut(connection, b""))
            async with open_lane_host(root):
                raise AssertionError(f"the Host started without the step {step!r}")

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


def _child(host: LaneHost, workspace: ContextId) -> ContextDirectoryEntry:
    (child,) = (
        entry
        for entry in host_server_state(host.app).services.runtime.state.contexts.entries
        if entry.intent.parent_context_id == workspace
    )
    return child


async def _rested(host: LaneHost, workspace: ContextId) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=workspace,
        predicate=lambda state: parked(state) and not state.open_work,
        what="the Workspace to rest",
    )


def _not_created(state: ContextView) -> list[AgentNotCreated]:
    return [
        AgentNotCreated.model_validate(entry.body)
        for entry in state.inputs_named(AGENT_NOT_CREATED)
    ]


async def _archive(host: LaneHost, workspace: ContextId) -> None:
    state = await _rested(host, workspace)
    archived = await host.sdk.workspaces.archive(
        SdkContextId(workspace),
        PublicWorkspaceArchiveRequest(expected_revision=state.record.revision),
        wait_for_archived=True,
        idempotency_key=IdempotencyKey("half-archive"),
    )
    assert isinstance(archived, Success), archived


async def _delete(host: LaneHost, workspace: ContextId) -> None:
    deleted = await host.sdk.workspaces.delete(
        SdkContextId(workspace),
        PublicWorkspaceDeleteRequest(),
        idempotency_key=IdempotencyKey("half-delete"),
    )
    assert isinstance(deleted, Success), deleted


async def _check_finished(root: Path, host: LaneHost, workspace: ContextId) -> None:
    """The helper was created once, and its Workspace can be used and deleted."""

    child = _child(host, workspace)
    assert child.phase is ContextProvisioningPhase.READY
    store = context_store_path(root, child.intent.context_id)
    with closing(sqlite3.connect(store)) as rows:
        opened = rows.execute(
            "SELECT count(*) FROM message_log WHERE name = ?", (CONTEXT_OPENED,)
        )
        assert opened.fetchone() == (1,)
    results = await host.http.get(f"/ui-api/v1/contexts/{workspace}/workspace-results")
    assert results.status_code == 200, results.text
    assert _not_created(await _rested(host, workspace)) == []
    await _archive(host, workspace)
    await _delete(host, workspace)


@pytest.mark.parametrize("step", _STEPS)
async def test_a_half_created_agent_is_finished_whenever_the_host_dies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    root = tmp_path / "instance"
    await kill_host_at_cut(_creating, root, step)
    workspace = ContextId((tmp_path / _WORKSPACE).read_text())
    # The steps that are left are each cut off once more.
    for again in _STEPS[_STEPS.index(step) :]:
        await kill_host_at_cut(_starting, root, again)
    with DelegatedWorkInference(*("Noted.",) * 12, tasks={}) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            await _check_finished(root, host, workspace)


@pytest.mark.parametrize("left", ["stored", "opened"])
async def test_an_agent_a_released_build_left_half_created_is_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    root = tmp_path / "instance"
    released = _RELEASED / left
    shutil.copytree(released / "instance", root)
    identities = json.loads((released / "identities.json").read_text())
    with DelegatedWorkInference(*("Noted.",) * 12, tasks={}) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            await _check_finished(root, host, ContextId(identities["workspace_id"]))


async def _leave_unfinished(
    host: LaneHost,
    inference: DelegatedWorkInference,
    monkeypatch: pytest.MonkeyPatch,
) -> ContextId:
    """A Workspace whose Agent asked for a helper that was only recorded."""

    workspace = ContextId(await permitted_workspace_context(host))

    async def refused(
        _self: LocalContextProvisioning, entry: ContextDirectoryEntry
    ) -> None:
        raise ContextRuntimeUnavailableError(
            entry.intent.context_id,
            cause=ContextUnavailableCause.OWNER_FAILED,
            failure=ContextOwnerFailure.DISK_FULL,
        )

    monkeypatch.setattr(LocalContextProvisioning, "ensure_context", refused)
    inference.answer_when(_ASK, _CREATES)
    await converse(host, workspace, _ASK)
    assert _child(host, workspace).phase is ContextProvisioningPhase.INTENT
    return workspace


async def test_a_half_created_agent_below_a_closed_workspace_is_finished_and_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with DelegatedWorkInference(*("Noted.",) * 12, tasks={}) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        with monkeypatch.context() as full_disk:
            async with open_lane_host(root) as host:
                workspace = await _leave_unfinished(host, inference, full_disk)
                await _archive(host, workspace)
        async with open_lane_host(root) as host:
            child = _child(host, workspace)
            assert child.phase is ContextProvisioningPhase.READY
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=child.intent.context_id,
                predicate=lambda state: (
                    state.record.lifecycle is ContextLifecycle.CLOSED
                ),
                what="the helper to close with its Workspace",
            )
            await _delete(host, workspace)


async def test_a_creation_the_machine_refuses_waits_and_blocks_no_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    with DelegatedWorkInference(*("Noted.",) * 12, tasks={}) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            workspace = await _leave_unfinished(host, inference, monkeypatch)
        async with open_lane_host(root) as host:
            child = _child(host, workspace)
            assert child.phase is ContextProvisioningPhase.INTENT
            assert _not_created(await _rested(host, workspace)) == []
            await _archive(host, workspace)
            await _delete(host, workspace)
            directory = host_server_state(host.app).services.runtime.state.contexts
            assert directory.tombstone(child.intent.context_id) is not None


async def test_an_agent_that_cannot_be_created_ends_with_its_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    await kill_host_at_cut(_creating, root, "open")
    workspace = ContextId((tmp_path / _WORKSPACE).read_text())
    (store,) = (
        path
        for path in (root / "contexts").glob("*/domain.db")
        if not (path.parent / "shared").exists()
    )
    store.write_bytes(b"no store " * 512)
    await kill_host_at_cut(_starting, root, "tell")
    with DelegatedWorkInference(*("Noted.",) * 12, tasks={}) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        for _start in range(2):
            async with open_lane_host(root) as host:
                (told,) = _not_created(await _rested(host, workspace))
                assert told.reason == "its store could not be read or written"
                assert told.instructions == "Keep the log"
                child = _child(host, workspace)
                assert child.intent.context_id == told.context_id
                assert child.phase is ContextProvisioningPhase.INTENT
                assert store == context_store_path(root, told.context_id)
        assert any(told.reason in str(sent) for sent in inference.received_payloads)
        async with open_lane_host(root) as host:
            await _archive(host, workspace)
            await _delete(host, workspace)
            assert not store.exists()
