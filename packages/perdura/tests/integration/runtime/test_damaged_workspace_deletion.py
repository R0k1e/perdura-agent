"""Explicit damaged deletion preserves bytes before the existing removal protocol."""

import shutil
import sqlite3
import tarfile
import threading
from collections.abc import Callable
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.computing_step import COMPUTE_UNTIL_RELEASED, release_computing_step
from helpers.context_faults import damage_rows
from helpers.context_view import ContextView
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.power_loss import Drive
from helpers.queued_inference import (
    code_tool_turn,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.rejected_commits import reject_commits
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.inbox.scheduler import ContextLanes
from perdura.infra.persistence.context.layout import (
    context_shared_root,
    context_store_path,
    context_store_root,
)
from perdura.infra.persistence.message_log.schema import readonly_uri
from perdura.infra.runtime import context_deletion as deletion_runtime
from perdura.infra.runtime.context_deletion import LocalContextDeletion
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.work.records import WorkPhase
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
                    owner = await _create_closed(host, "Root-loss closed deletion")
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


class _HeldRead:
    """Holds one read of a store."""

    def __init__(self) -> None:
        self.reached = threading.Event()
        self.released = threading.Event()

    def hold(self) -> None:
        self.reached.set()
        if not self.released.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise TimeoutError("The test did not release the read")

    def question(self, rows: ContextRows) -> ContextId:
        self.hold()
        return rows.context.context_id

    def before_a_connection(self, monkeypatch: pytest.MonkeyPatch, store: Path) -> None:
        connect = sqlite3.connect

        def held(
            database: str | Path, *arguments: object, **options: object
        ) -> sqlite3.Connection:
            if database == readonly_uri(store) and not self.reached.is_set():
                self.hold()
            return connect(database, *arguments, **options)

        monkeypatch.setattr(sqlite3, "connect", held)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("damaged", "curve"),
    ((True, False), (True, True), (False, False)),
    ids=("damaged-question", "damaged-resource-curve", "closed-question"),
)
async def test_a_delete_touches_no_store_that_is_being_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damaged: bool, curve: bool
) -> None:
    """A reader makes the index of the log again, beside or after the copy."""

    title = "Read while deleted"
    held, touched = _HeldRead(), threading.Event()
    effect = "backup_damaged_workspace" if damaged else "remove_context_store"
    original = getattr(deletion_runtime, effect)

    def touching(*arguments: object) -> None:
        touched.set()
        original(*arguments)

    monkeypatch.setattr(deletion_runtime, effect, touching)
    async with scripted_inference(tmp_path, monkeypatch, ()):
        async with open_lane_host(tmp_path) as host:
            contexts = host_server_state(host.app).services.runtime.contexts
            owner = await (_create if damaged else _create_closed)(host, title)
            answered: list[object] = []
            deleted: list[httpx.Response] = []

            async def read() -> None:
                answered.append(
                    await host.http.get("/ui-api/v1/observability/resources")
                    if curve
                    else await contexts.read(owner, held.question)
                )

            async def delete() -> None:
                deleted.append(
                    await host.http.post(
                        f"/api/v1/workspaces/{owner}:"
                        f"{'delete-damaged' if damaged else 'delete'}",
                        json={
                            "confirmed_workspace_id": owner,
                            "acknowledge_retained_private_backup": True,
                        }
                        if damaged
                        else {},
                        headers={"Idempotency-Key": "delete-while-read"},
                    )
                )

            if curve:
                # The open Context keeps a connection for its own questions, so
                # only the curve opens another.
                held.before_a_connection(
                    monkeypatch, context_store_path(tmp_path, owner)
                )
            async with anyio.create_task_group() as group:
                group.start_soon(read)
                try:
                    assert await anyio.to_thread.run_sync(
                        held.reached.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                    )
                    if damaged:
                        await _fault(host, tmp_path, owner, title)
                    group.start_soon(delete)
                    assert not await anyio.to_thread.run_sync(touched.wait, 0.5)
                finally:
                    held.released.set()
            assert answered
            assert deleted[0].status_code == 200, deleted[0].text
            assert touched.is_set()
            assert not context_store_root(tmp_path, owner).exists()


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


async def _create_closed(host: LaneHost, title: str) -> ContextId:
    owner = await _create(host, title)
    detail = await host.http.get(f"/ui-api/v1/contexts/{owner}")
    archived = await host.http.post(
        f"/api/v1/workspaces/{owner}:archive?wait_for_archived=true",
        json={"expected_revision": detail.json()["revision"]},
        headers={"Idempotency-Key": f"archive:{title}"},
    )
    assert archived.status_code == 200, archived.text
    assert archived.json()["lifecycle"] == "closed"
    return owner


@pytest.mark.anyio
async def test_a_power_loss_leaves_no_workspace_whose_files_are_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    drive = Drive(root, tmp_path / "drive")
    original_remove = deletion_runtime.remove_context_store

    def remove(folder: Path, store: Path, require_storage: Callable[[], None]) -> None:
        original_remove(folder, store, require_storage)
        drive.fail()

    async with scripted_inference(root, monkeypatch, ()):
        async with open_lane_host(root) as host:
            owner = await _create_closed(host, "Power-loss deletion")
            drive.attach(monkeypatch)
            with monkeypatch.context() as patched:
                patched.setattr(deletion_runtime, "remove_context_store", remove)
                deleted = await host.http.post(
                    f"/api/v1/workspaces/{owner}:delete",
                    json={},
                    headers={"Idempotency-Key": "power-loss-delete"},
                )
            assert deleted.status_code == 200, deleted.text
        drive.restore()
        assert not context_store_root(root, owner).exists()

        async with open_lane_host(root) as host:
            contexts = host_server_state(host.app).services.runtime.state.contexts
            assert contexts.tombstone(owner) is not None


async def _fault(host: LaneHost, root: Path, owner: ContextId, title: str) -> None:
    detail = await host.http.get(f"/ui-api/v1/contexts/{owner}")
    reject_commits(context_store_path(root, owner))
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
@pytest.mark.parametrize("readable", (False, True))
async def test_an_external_reader_blocks_damaged_deletion_only_while_unreadable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    readable: bool,
) -> None:
    """Whether a Context refers to the damaged one is asked of its rows.

    One that cannot answer blocks. One whose owner failed still answers.
    """

    async with scripted_inference(tmp_path, monkeypatch, ()):
        async with open_lane_host(tmp_path) as host:
            owner = await _damage(host, tmp_path, "Damaged target")
            external = await _create(host, "Unknown references")
            if readable:
                await _fault(host, tmp_path, external, "Unknown references")
            else:
                damage_rows(tmp_path, external)
            result = await host.http.post(
                f"/ui-api/v1/workspaces/{owner}:delete-damaged",
                json={
                    "confirmed_workspace_id": owner,
                    "acknowledge_retained_private_backup": True,
                },
                headers={"Idempotency-Key": "reference-check"},
            )
            assert result.status_code == (200 if readable else 503), result.text
            assert context_store_path(tmp_path, owner).is_file() is not readable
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
    turn = "Wait for another request."
    async with scripted_inference(tmp_path, monkeypatch, (turn,)):
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Wait for another request",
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
                predicate=lambda snapshot: any(
                    note.text == turn for note in snapshot.notes
                )
                and not snapshot.open_code_runs,
                what="the workspace inference to conclude",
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
    reason="Compose only a fixed durable Work create/start marker and the existing marker-controlled computing loop; no caller-supplied source or launch environment is accepted.",
)
def _computing_child_turn():
    return code_tool_turn(
        "Keep the child computing until deletion stops it",
        """active_work = await work.create(
    goal="Remain active until the damaged subtree is removed",
    refs=[],
    done_when=["the deletion protocol stops this child"],
)
"""
        + COMPUTE_UNTIL_RELEASED,
        background=True,
    )


def _child_is_computing(snapshot: ContextView) -> bool:
    for fact in snapshot.inference_facts:
        if fact.error is not None:
            raise AssertionError(
                f"Child inference failed before deletion: {fact.error}"
            )
    for settled in snapshot.code_run_ends:
        if settled.outcome is not CodeRunOutcome.SUCCEEDED:
            raise AssertionError(
                f"Child code ended before deletion: {settled.traceback}"
            )
    return bool(snapshot.running_code) and any(
        item.phase is WorkPhase.ACTIVE for item in snapshot.work_items
    )


class _Subscription:
    """A Context log subscription whose close fails once deletion began."""

    def __init__(self, inner, fails: Callable[[], bool], reached: anyio.Event):
        self._inner = inner
        self._fails = fails
        self._reached = reached

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    async def aclose(self) -> None:
        await self._inner.aclose()
        if self._fails():
            self._reached.set()
            raise OSError("Injected resource cleanup failure")


@pytest.mark.anyio
@pytest.mark.parametrize("cleanup_fails", (False, True))
async def test_damaged_workspace_deletion_requires_actual_execution_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cleanup_fails: bool,
) -> None:
    cleanup_failure_reached = anyio.Event()
    deleting = False
    owner: ContextId | None = None
    initialize = ContextLanes.__init__

    def initialize_loop(loop, *, context_id, contexts, **arguments):
        class Contexts:
            def __getattr__(self, name: str):
                return getattr(contexts, name)

            def subscribe(self, subscribed: ContextId):
                return _Subscription(
                    contexts.subscribe(subscribed),
                    lambda: cleanup_fails and deleting and context_id == owner,
                    cleanup_failure_reached,
                )

        initialize(loop, context_id=context_id, contexts=Contexts(), **arguments)

    monkeypatch.setattr(ContextLanes, "__init__", initialize_loop)
    parent_turn = execute_python_turn(
        "Create a continuing child",
        'await agents.create("Remain active until stopped")\n' + return_expression(),
    )
    async with scripted_inference(tmp_path, monkeypatch, (parent_turn,)) as inference:
        # The child asks while its parent's request may be open, so its turns
        # are named by its instructions; the last one answers the end of its
        # code when deletion left it running.
        inference.answer_when("Remain active until stopped", _computing_child_turn())
        inference.answer_when("Remain active until stopped", "The child computes.")
        inference.answer_when("Remain active until stopped", "The child stopped.")
        # A child that deletion left goes on being told of its code and its item.
        inference.answer_when("code_run_settled", "The code ended.")
        inference.answer_when("work.idle_reminded", "The item stays open.")
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Create the child and wait",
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
                predicate=lambda snapshot: bool(
                    state.services.runtime.state.contexts.descendant_context_ids(
                        snapshot.record.context_id
                    )
                ),
                what="the parent to create its child",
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
                    deleting = True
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
                deleting = False
                if child_shared.is_dir():
                    release_computing_step(child_shared)
                    await wait_for_context_state(
                        state,
                        context_id=child,
                        predicate=lambda snapshot: not snapshot.running_code,
                        what="the released child code to end before Host teardown",
                    )
