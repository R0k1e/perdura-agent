"""Explicit damaged deletion preserves bytes before the existing removal protocol."""

import shutil
import tarfile
import threading
from collections.abc import Callable
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.computing_step import COMPUTE_UNTIL_RELEASED, release_computing_step
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.context import ContextExecutionStatus
from perdura.app.context_goal_completion import ContextGoalCompletion
from perdura.infra.persistence.context.layout import (
    context_shared_root,
    context_store_path,
    context_store_root,
)
from perdura.infra.runtime import context_deletion as deletion_runtime
from perdura.infra.runtime.context_deletion import LocalContextDeletion
from perdura.infra.runtime.context_execution import ContextRunLoop
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunRecord
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    PublicDamagedWorkspaceDeleteRequest,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")


def _root_contents(root: Path) -> dict[str, bytes | None]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ("backup", "removal", "ordinary_removal"))
@pytest.mark.parametrize("replacement", (False, True))
async def test_deletion_workers_preserve_observed_instance_root_loss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    replacement: bool,
) -> None:
    store_root = tmp_path / "instance"
    entered = threading.Event()
    release = threading.Event()
    original_backup = deletion_runtime.backup_damaged_workspace
    original_remove = deletion_runtime.remove_context_store

    def pause() -> None:
        entered.set()
        if not release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise TimeoutError("Root-loss test did not release the deletion worker")

    def backup(
        instance_root: Path,
        members: tuple[ContextId, ...],
        require_storage: Callable[[], None],
    ) -> None:
        pause()
        original_backup(instance_root, members, require_storage)

    def remove(root: Path, store: Path, require_storage: Callable[[], None]) -> None:
        pause()
        original_remove(root, store, require_storage)

    monkeypatch.setattr(
        deletion_runtime,
        "backup_damaged_workspace" if phase == "backup" else "remove_context_store",
        backup if phase == "backup" else remove,
    )
    responses: list[httpx.Response] = []
    try:
        async with scripted_inference(store_root, monkeypatch, ()):
            async with open_lane_host(store_root) as host:
                if phase == "ordinary_removal":
                    owner = await _create(host, "Root-loss closed deletion")
                    detail = await host.http.get(f"/ui-api/v1/contexts/{owner}")
                    archived = await host.http.post(
                        f"/api/v1/workspaces/{owner}:archive?wait_for_archived=true",
                        json={"expected_revision": detail.json()["revision"]},
                        headers={"Idempotency-Key": "root-loss-archive"},
                    )
                    assert archived.status_code == 200, archived.text
                    assert archived.json()["lifecycle"] == "closed"
                else:
                    owner = await _damage(host, store_root, "Root-loss deletion")

                async def request() -> None:
                    action = (
                        "delete" if phase == "ordinary_removal" else "delete-damaged"
                    )
                    body = (
                        {}
                        if phase == "ordinary_removal"
                        else {
                            "confirmed_workspace_id": owner,
                            "acknowledge_retained_private_backup": True,
                        }
                    )
                    responses.append(
                        await host.http.post(
                            f"/api/v1/workspaces/{owner}:{action}",
                            json=body,
                            headers={"Idempotency-Key": "root-loss-delete"},
                        )
                    )

                async with anyio.create_task_group() as group:
                    group.start_soon(request)
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        assert await anyio.to_thread.run_sync(
                            entered.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                        )
                    shutil.rmtree(store_root)
                    replacement_source = context_store_root(store_root, owner)
                    if replacement:
                        replacement_source.mkdir(parents=True)
                        (replacement_source / "domain.db").write_bytes(
                            b"replacement owner database"
                        )
                        (replacement_source / "keep.txt").write_bytes(
                            b"replacement owner evidence"
                        )
                    replacement_contents = (
                        _root_contents(store_root) if replacement else {}
                    )
                    unavailable = await host.http.get("/api/v1/workspaces")
                    assert unavailable.status_code == 503, unavailable.text
                    release.set()
                if replacement:
                    assert _root_contents(store_root) == replacement_contents
                else:
                    assert not store_root.exists(), tuple(store_root.rglob("*"))
                assert len(responses) == 1
                assert responses[0].status_code == 503, responses[0].text
        if replacement:
            assert _root_contents(store_root) == replacement_contents
        else:
            assert not store_root.exists(), tuple(store_root.rglob("*"))
    finally:
        release.set()


def _backup_content(backup: Path, owner_root: Path, relative: str) -> bytes:
    with tarfile.open(backup / "contents.tar.gz", "r:gz") as archive:
        content = archive.extractfile(f"{owner_root.name}/{relative}")
        assert content is not None
        return content.read()


async def _damage(host: LaneHost, root: Path, title: str) -> ContextId:
    owner = await _create(host, title)
    await _fault(host, root, owner, title)
    return owner


async def _create(host: LaneHost, title: str) -> ContextId:
    created = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": title},
        headers={"Idempotency-Key": f"create:{title}"},
    )
    assert created.status_code == 200, created.text
    owner = ContextId(created.json()["context_id"])
    return owner


async def _fault(host: LaneHost, root: Path, owner: ContextId, title: str) -> None:
    detail = await host.http.get(f"/ui-api/v1/contexts/{owner}")
    with sqlite_transaction(context_store_path(root, owner)) as connection:
        connection.execute("""CREATE TRIGGER reject_actor_state_root BEFORE UPDATE ON actor_state_root
            BEGIN SELECT RAISE(ABORT, 'injected owner commit failure'); END""")
    failed = await host.http.patch(
        f"/ui-api/v1/contexts/{owner}",
        json={"expected_revision": detail.json()["revision"], "title": "Rejected"},
        headers={"Idempotency-Key": f"damage:{title}"},
    )
    assert failed.status_code == 503, failed.text


@pytest.mark.anyio
async def test_damaged_workspace_requires_explicit_backup_before_removal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ()):
        async with open_lane_host(tmp_path) as host:
            owner = await _damage(host, tmp_path, "Damaged workspace")
            source = context_store_root(tmp_path, owner)
            retained = source / "private-evidence.bin"
            retained.write_bytes(b"private evidence\x00\xff")
            normal = await host.http.post(
                f"/api/v1/workspaces/{owner}:delete",
                json={},
                headers={"Idempotency-Key": "ordinary-delete"},
            )
            assert normal.status_code == 503, normal.text
            for confirmation in (
                {},
                {
                    "confirmed_workspace_id": "different",
                    "acknowledge_retained_private_backup": True,
                },
                {
                    "confirmed_workspace_id": owner,
                    "acknowledge_retained_private_backup": False,
                },
            ):
                refused = await host.http.post(
                    f"/api/v1/workspaces/{owner}:delete-damaged",
                    json=confirmation,
                    headers={"Idempotency-Key": "unconfirmed-damaged-delete"},
                )
                assert refused.status_code in (400, 422), refused.text
                assert retained.read_bytes() == b"private evidence\x00\xff"
            deleted = await host.sdk.workspaces.delete_damaged(
                SdkContextId(owner),
                PublicDamagedWorkspaceDeleteRequest(
                    confirmed_workspace_id=owner,
                    acknowledge_retained_private_backup=True,
                ),
                idempotency_key=IdempotencyKey("explicit-damaged-delete"),
            )
            assert isinstance(deleted, Success), deleted
            result = deleted.unwrap()
            assert result.workspace_id == owner
            assert tuple(identity.root for identity in result.deleted_context_ids) == (
                owner,
            )
            backup = Path(result.backup_location)
            assert not source.exists()
            assert (
                _backup_content(backup, source, "private-evidence.bin")
                == b"private evidence\x00\xff"
            )
            assert backup.stat().st_mode & 0o077 == 0
            assert (backup / "contents.tar.gz").stat().st_mode & 0o077 == 0
            gone = await host.http.get(f"/ui-api/v1/contexts/{owner}")
            assert gone.status_code == 410, gone.text


@pytest.mark.anyio
async def test_unreadable_external_reference_owner_blocks_damaged_deletion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ()):
        async with open_lane_host(tmp_path) as host:
            owner = await _damage(host, tmp_path, "Damaged target")
            external = await _damage(host, tmp_path, "Unknown references")
            result = await host.http.post(
                f"/ui-api/v1/workspaces/{owner}:delete-damaged",
                json={
                    "confirmed_workspace_id": owner,
                    "acknowledge_retained_private_backup": True,
                },
                headers={"Idempotency-Key": "blocked-reference-check"},
            )
            assert result.status_code == 503, result.text
            assert context_store_path(tmp_path, owner).is_file()
            assert context_store_path(tmp_path, external).is_file()


@pytest.mark.anyio
@pytest.mark.parametrize("interrupt_after_removal", (False, True))
async def test_failed_backup_preserves_source_and_committed_deletion_resumes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interrupt_after_removal: bool,
) -> None:
    original_remove = LocalContextDeletion.remove_store
    backup_failure_reached = threading.Event()

    def incomplete_backup(
        instance_root: Path,
        subtree: tuple[ContextId, ...],
        require_storage: Callable[[], None],
    ) -> None:
        require_storage()
        backup_failure_reached.set()
        raise OSError("Injected incomplete backup")

    async def interrupted_remove(
        self: LocalContextDeletion, context_id: ContextId
    ) -> None:
        await original_remove(self, context_id)
        raise RuntimeError("Injected interruption after removal")

    async with scripted_inference(tmp_path, monkeypatch, ()):
        async with open_lane_host(tmp_path) as host:
            owner = await _damage(host, tmp_path, "Interrupted damaged deletion")
            source = context_store_root(tmp_path, owner)
            (source / "keep.bin").write_bytes(b"retained source")
            with monkeypatch.context() as failure:
                if interrupt_after_removal:
                    failure.setattr(
                        LocalContextDeletion, "remove_store", interrupted_remove
                    )
                else:
                    failure.setattr(
                        deletion_runtime, "backup_damaged_workspace", incomplete_backup
                    )
                result = await host.http.post(
                    f"/api/v1/workspaces/{owner}:delete-damaged",
                    json={
                        "confirmed_workspace_id": owner,
                        "acknowledge_retained_private_backup": True,
                    },
                    headers={"Idempotency-Key": "interrupted-damaged-delete"},
                )
            assert result.status_code == (500 if interrupt_after_removal else 400), (
                result.text
            )
            assert source.exists() is not interrupt_after_removal
            if not interrupt_after_removal:
                assert backup_failure_reached.is_set()
                assert (source / "keep.bin").read_bytes() == b"retained source"
                return
        async with open_lane_host(tmp_path) as restarted:
            retried = await restarted.http.post(
                f"/api/v1/workspaces/{owner}:delete-damaged",
                json={
                    "confirmed_workspace_id": owner,
                    "acknowledge_retained_private_backup": True,
                },
                headers={"Idempotency-Key": "interrupted-damaged-delete"},
            )
            assert retried.status_code == 200, retried.text
            backup = Path(retried.json()["backup_location"])
            assert _backup_content(backup, source, "keep.bin") == b"retained source"
            assert not source.exists()


@pytest.mark.anyio
async def test_a_primary_writer_fault_with_released_execution_can_be_deleted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turn = execute_python_turn("Wait for another request", "await suspend()")
    async with scripted_inference(tmp_path, monkeypatch, (turn,)):
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Wait for another request",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("writer-fault-after-execution"),
            )
            assert isinstance(created, Success), created
            owner = ContextId(created.unwrap().context_id)
            state = host_server_state(host.app)
            await wait_for_context_state(
                state,
                context_id=owner,
                predicate=lambda snapshot: context_execution_status(snapshot)
                is ContextExecutionStatus.WAITING,
                what="the workspace execution to suspend",
            )
            await _fault(host, tmp_path, owner, "writer-fault-after-execution")
            removed = await host.http.post(
                f"/api/v1/workspaces/{owner}:delete-damaged",
                json={
                    "confirmed_workspace_id": owner,
                    "acknowledge_retained_private_backup": True,
                },
                headers={"Idempotency-Key": "delete-released-writer-fault"},
            )
            assert removed.status_code == 200, removed.text
            assert not context_store_root(tmp_path, owner).exists()
            assert Path(removed.json()["backup_location"]).is_dir()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Compose only a fixed durable Work create/start marker and the existing marker-controlled computing Step; no caller-supplied source or launch environment is accepted.",
)
def _computing_child_turn():
    return execute_python_turn(
        "Keep the child computing until deletion stops it",
        """active_work = await work.create(
    goal="Remain active until the damaged subtree is removed",
    refs=[],
    done_when=["the deletion protocol stops this child"],
)
await active_work.start()
"""
        + COMPUTE_UNTIL_RELEASED
        + "\nawait suspend()",
    )


def _child_is_computing(snapshot: ContextState) -> bool:
    for step in snapshot.steps:
        if step.terminal is not None and step.terminal.error is not None:
            raise AssertionError(
                f"Child Step failed before deletion: {step.terminal.error}"
            )
    for run in snapshot.runs:
        if run.error is not None:
            raise AssertionError(f"Child Run failed before deletion: {run.error}")
    return snapshot.has_active_step() and any(
        item.phase is WorkPhase.ACTIVE
        and any(
            step.step_id == item.created_from_step_id and step.terminal is None
            for step in snapshot.steps
        )
        for item in snapshot.work.items
    )


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup_fails", (False, True))
async def test_damaged_workspace_deletion_requires_actual_execution_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cleanup_fails: bool,
) -> None:
    cleanup_failure_reached = anyio.Event()
    owner: ContextId | None = None
    initialize = ContextRunLoop.__init__

    def initialize_loop(loop, *, context_id, residency_capacity, **arguments):
        class Capacity:
            async def reserve(self, key):
                return await residency_capacity.reserve(key)

            async def release(self, key):
                await residency_capacity.release(key)

            def subscribe(self, listener):
                unsubscribe = residency_capacity.subscribe(listener)

                def release_subscription():
                    unsubscribe()
                    if cleanup_fails and context_id == owner:
                        cleanup_failure_reached.set()
                        raise OSError("Injected resource cleanup failure")

                return release_subscription

        initialize(
            loop, context_id=context_id, residency_capacity=Capacity(), **arguments
        )

    monkeypatch.setattr(ContextRunLoop, "__init__", initialize_loop)
    parent_turn = execute_python_turn(
        "Create a continuing child",
        'await agents.create("Remain active until stopped")\nawait suspend()',
    )
    child_turn = _computing_child_turn()
    async with scripted_inference(tmp_path, monkeypatch, (parent_turn, child_turn)):
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Create the child and wait",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("active-damaged-subtree"),
            )
            assert isinstance(created, Success), created
            owner = ContextId(created.unwrap().context_id)
            state = host_server_state(host.app)
            await wait_for_context_state(
                state,
                context_id=owner,
                predicate=lambda snapshot: context_execution_status(snapshot)
                is ContextExecutionStatus.WAITING,
                what="the parent to suspend after child creation",
            )
            children = state.services.runtime.state.contexts.descendant_context_ids(
                owner
            )
            assert len(children) == 1
            child = children[0]
            await wait_for_context_state(
                state,
                context_id=child,
                predicate=_child_is_computing,
                what="the healthy child to commit its started Work while executing",
            )
            child_shared = context_shared_root(tmp_path, child)
            try:
                with monkeypatch.context():
                    await _fault(host, tmp_path, owner, "active-subtree-parent")
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        removed = await host.http.post(
                            f"/api/v1/workspaces/{owner}:delete-damaged",
                            json={
                                "confirmed_workspace_id": owner,
                                "acknowledge_retained_private_backup": True,
                            },
                            headers={
                                "Idempotency-Key": "remove-active-damaged-subtree"
                            },
                        )
                    assert removed.status_code == (503 if cleanup_fails else 200), (
                        removed.text
                    )
                    if cleanup_fails:
                        assert cleanup_failure_reached.is_set()
                    assert context_store_root(tmp_path, owner).exists() is cleanup_fails
                    assert context_store_root(tmp_path, child).exists() is cleanup_fails
            finally:
                if child_shared.is_dir():
                    release_computing_step(child_shared)
                    await wait_for_context_state(
                        state,
                        context_id=child,
                        predicate=lambda snapshot: not snapshot.has_active_step(),
                        what="the released child Step to settle before Host teardown",
                    )


@pytest.mark.anyio
async def test_damaged_deletion_abandons_a_run_completion_that_needs_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A healthy child's settled Run completes under the admission hold deletion holds.

    The child's completion is held until deletion has started quiescing, which
    is the order a loaded Host produces when the child settles just before the
    operator deletes its damaged workspace.
    """
    deletion_quiescing = anyio.Event()
    original_quiesce = LocalContextDeletion.quiesce
    original_completion = ContextGoalCompletion.__call__

    async def quiesce(self: LocalContextDeletion, context_id: ContextId) -> None:
        deletion_quiescing.set()
        await original_quiesce(self, context_id)

    async def completion(self: ContextGoalCompletion, run: RunRecord) -> None:
        await deletion_quiescing.wait()
        await original_completion(self, run)

    monkeypatch.setattr(LocalContextDeletion, "quiesce", quiesce)
    monkeypatch.setattr(ContextGoalCompletion, "__call__", completion)
    parent_turn = execute_python_turn(
        "Create a child",
        'await agents.create("Finish at once")\nawait suspend()',
    )
    child_turn = execute_python_turn("Finish", "return")
    async with scripted_inference(tmp_path, monkeypatch, (parent_turn, child_turn)):
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Create the child and wait",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("settled-damaged-subtree"),
            )
            assert isinstance(created, Success), created
            owner = ContextId(created.unwrap().context_id)
            state = host_server_state(host.app)
            await wait_for_context_state(
                state,
                context_id=owner,
                predicate=lambda snapshot: context_execution_status(snapshot)
                is ContextExecutionStatus.WAITING,
                what="the parent to suspend after child creation",
            )
            (child,) = state.services.runtime.state.contexts.descendant_context_ids(
                owner
            )
            await wait_for_context_state(
                state,
                context_id=child,
                predicate=lambda snapshot: bool(snapshot.runs)
                and all(run.phase in SETTLED_RUN_PHASES for run in snapshot.runs),
                what="the child Run to settle",
            )
            await _fault(host, tmp_path, owner, "settled-subtree-parent")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                removed = await host.http.post(
                    f"/api/v1/workspaces/{owner}:delete-damaged",
                    json={
                        "confirmed_workspace_id": owner,
                        "acknowledge_retained_private_backup": True,
                    },
                    headers={"Idempotency-Key": "remove-settled-damaged-subtree"},
                )
            assert removed.status_code == 200, removed.text
            assert not context_store_root(tmp_path, owner).exists()
            assert not context_store_root(tmp_path, child).exists()
