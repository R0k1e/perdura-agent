"""A Context closes with its children, and only an explicit delete removes it.

One real Host on a temporary Instance: an Agent provisions three children and
closes one, the operator closes the parent through the Public plane and the
whole subtree follows, and an explicit delete removes the subtree while the
Instance keeps only the deleted Contexts' identities.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Awaitable, Callable, Iterable, Mapping
from hashlib import sha256
from pathlib import Path

import aiosqlite
import anyio
import httpx
import pytest
from anyio.abc import TaskStatus
from helpers import http_app
from helpers.host_context_observation import wait_for_context_state, wait_for_run_phase
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import json_object
from perdura.abi.context import ContextExecutionStatus, ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.api.http.deps import HostServerState
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    ConflictBoundaryError,
    MutationCallContext,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_close_completion import ContextCloseCompletion
from perdura.app.context_run_closing import ContextRunClosing
from perdura.app.context_step_admission import ContextStepAdmission
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_store_path,
    context_store_root,
    runtime_environment_root,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_cache_root,
    instance_message_log_path,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime.context_deletion import LocalContextDeletion
from perdura.infra.runtime.context_execution import ContextRunLoop
from perdura.infra.runtime.execution.task_environment import TaskEnvironmentManager
from perdura.infra.runtime.execution.task_environment_registry import (
    TaskEnvironmentRegistry,
)
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.execution.models import StepTerminalKind
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.idempotency import IdempotencyKey as AppIdempotencyKey
from perdura.primitive.identities import ContextId, PrincipalId, RequestId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    PublicWorkspaceArchiveRequest,
    PublicWorkspaceDeleteRequest,
)
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import ContextLifecycle as SdkContextLifecycle
from returns.result import Failure, Success

pytestmark = pytest.mark.contract_family("runtime.context")

_MARKER = "quartzfalcon"
_REPORT = "lifecycle-report.json"

_PARENT_STEP = execute_python_turn(
    "Provisioning three children, closing the first, and parking.",
    f"""import json
from pathlib import Path

children = [
    await agents.create("{_MARKER} child one: park until its Context closes."),
    await agents.create("{_MARKER} child two: park until its Context closes."),
    await agents.create("{_MARKER} child three: park until its Context closes."),
]
first_child = children[0]
closed = await first_child.close()


async def refusal(call):
    try:
        await call()
    except OperationFailed as error:
        return {{
            "code": str(error.error.code),
            "context_id": error.error.details.get("context_id"),
            "lifecycle": error.error.details.get("lifecycle"),
            "exception_type": error.error.details.get("exception_type"),
        }}
    return {{"code": "accepted"}}


own = me.context
parent = type(own)(
    context_id=(await own.capabilities())["lineage"][-2]["context_id"]
)
report = {{
    "children": [
        {{"context_id": str(child.context_id)}}
        for child in children
    ],
    "closed": closed,
    "closed_send": await refusal(lambda: children[0].send("Continue the closed child.")),
    "ancestor": await refusal(parent.close),
}}
Path(me.agentdir, "{_REPORT}").write_text(json.dumps(report), encoding="utf-8")
await suspend()""",
)
_PARK = execute_python_turn(
    "Waiting until the owning Context closes.", "await suspend()"
)


def _headers(key: str | None = None) -> dict[str, str]:
    headers = {"X-Request-ID": "context-closes-with-its-children"}
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


async def _json(
    http: httpx.AsyncClient, method: str, path: str, *, key: str | None = None
) -> tuple[int, dict[str, object]]:
    response = await http.request(
        method,
        path,
        headers=_headers(key),
        json={} if method == "POST" else None,
    )
    return response.status_code, response.json()


def _problem(body: Mapping[str, object]) -> Mapping[str, object]:
    return json_object(body["detail"], context="HTTP problem detail")


def _files(root: Path) -> frozenset[str]:
    return frozenset(
        str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()
    )


def _files_close_keeps(root: Path) -> frozenset[str]:
    """Context files a close keeps: all but the venv a close evicts."""
    venv = runtime_environment_root(Path("environment"))
    return frozenset(
        path
        for path in _files(root)
        if not Path(path).is_relative_to(venv) and path != ".environment-birth.json"
    )


def _digest(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


async def _wait_for_closed_environments_evicted(
    roots: Mapping[ContextId, Path], members: Iterable[ContextId]
) -> None:
    """Wait until every closed member's venv eviction has finished.

    A closed Context's venv is evicted by the Host in the background, so the
    bytes under its store change until the install record is published, the
    venv is gone and the birth receipt is removed, which is the last step.
    """

    def evicted(member: ContextId) -> bool:
        root = roots[member]
        return (
            not runtime_environment_root(root / "environment").exists()
            and not (root / ".environment-birth.json").exists()
        )

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not all(evicted(member) for member in members):
            await anyio.sleep(0.05)


async def _history(http: httpx.AsyncClient, path: str) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    after = 0
    while True:
        status, page = await _json(
            http, "GET", f"{path}?after_position={after}&limit=200"
        )
        assert status == 200, page
        batch = page["records"]
        assert isinstance(batch, list)
        records.extend(batch)
        cursor = page["next_after_position"]
        if cursor is None:
            return records
        assert isinstance(cursor, int)
        after = cursor


async def _closed_at(http: httpx.AsyncClient, context_id: ContextId) -> float:
    records = await _history(http, f"/ui-api/v1/contexts/{context_id}/history/messages")
    times = [
        record["occurred_at"]
        for record in records
        if record["message_name"] == "context.closed"
    ]
    assert len(times) == 1, records
    closed_at = times[0]
    assert isinstance(closed_at, float | int)
    return float(closed_at)


async def _bytes(view: Mapping[str, object], field: str) -> int:
    figure = view[field]
    assert isinstance(figure, dict)
    assert figure["unavailable_reason"] is None, figure
    measured = figure["bytes"]
    assert isinstance(measured, int)
    return measured


async def _observability(http: httpx.AsyncClient, context_id: ContextId):
    status, view = await _json(
        http, "GET", f"/ui-api/v1/contexts/{context_id}/observability"
    )
    assert status == 200, view
    return view


async def _wait_lifecycle(
    state: HostServerState, context_id: ContextId, lifecycle: ContextLifecycle
) -> None:
    await wait_for_context_state(
        state,
        context_id=str(context_id),
        predicate=lambda snapshot: snapshot.record.lifecycle is lifecycle
        and all(run.phase in SETTLED_RUN_PHASES for run in snapshot.runs),
        what=f"lifecycle {lifecycle.value}",
    )


@pytest.mark.anyio
async def test_a_context_closes_with_its_children_and_only_delete_removes_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    diagnostic_runtime_cache: Path,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        # Three children park; the parent parks again once the first child's
        # close, before any outcome, makes its result ready and wakes it.
        (_PARENT_STEP, _PARK, _PARK, _PARK, _PARK),
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with (
                Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=http_app_token(app),
                ) as client,
                httpx.AsyncClient(
                    transport=transport,
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as http,
            ):
                started = await client.contexts.create(
                    ContextCreateRequest(
                        goal=f"{_MARKER} parent provisions three children",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:closes-with-its-children"),
                )
                assert isinstance(started, Success), started
                parent_run = started.unwrap()
                parent = ContextId(parent_run.context_id)
                await wait_for_context_state(
                    state,
                    context_id=parent_run.context_id,
                    predicate=lambda snapshot: context_execution_status(snapshot)
                    is ContextExecutionStatus.WAITING,
                    what="the parent Context to wait",
                )
                report_response = await http.get(
                    f"/api/v1/contexts/{parent}/files/content",
                    params={"root": "agent", "path": _REPORT},
                    headers=_headers(),
                )
                assert report_response.status_code == 200, report_response.text
                report = json.loads(report_response.content)
                first, second, third = (
                    ContextId(child["context_id"]) for child in report["children"]
                )
                directory = state.services.runtime.state.contexts
                personal = directory.personal_context_id
                assert personal is not None
                assert set(directory.descendant_context_ids(parent)) == {
                    first,
                    second,
                    third,
                }

                # AGENT-CLOSES-DESCENDANTS and RUN-ON-CLOSED-CONTEXT-STATES-IT
                assert report["closed"]["context_id"] == first
                assert report["closed"]["lifecycle"] in {"closing", "closed"}
                assert report["closed_send"]["code"] == "context_not_open"
                assert report["closed_send"]["context_id"] == first
                assert report["closed_send"]["lifecycle"] in {"closing", "closed"}
                assert report["ancestor"]["exception_type"] == "ContextAccessDenied", (
                    report
                )
                await _wait_lifecycle(state, first, ContextLifecycle.CLOSED)
                assert len(state.services.runtime.resident_state(first).runs) == 1
                for open_child in (second, third):
                    await wait_for_context_state(
                        state,
                        context_id=str(open_child),
                        predicate=lambda snapshot: any(
                            run.phase is RunPhase.WAITING for run in snapshot.runs
                        ),
                        what="a parked child Run",
                    )
                    assert (
                        state.services.runtime.resident_state(
                            open_child
                        ).record.lifecycle
                        is ContextLifecycle.OPEN
                    )
                own_after = await wait_for_context_state(
                    state,
                    context_id=str(parent),
                    predicate=lambda snapshot: len(snapshot.runs) == 2
                    and snapshot.runs[-1].phase is RunPhase.WAITING,
                    what="the parent woken by its closed child, then parked",
                )
                assert own_after.record.lifecycle is ContextLifecycle.OPEN
                assert (
                    context_execution_status(own_after)
                    is ContextExecutionStatus.WAITING
                )
                assert (
                    state.services.runtime.resident_state(personal).record.lifecycle
                    is ContextLifecycle.OPEN
                )

                subtree = (parent, first, second, third)
                roots = {
                    member: context_store_root(store_root, member) for member in subtree
                }
                environments = {
                    member: context_environment_root(store_root, member)
                    for member in (parent, second, third)
                }
                for environment in environments.values():
                    assert runtime_environment_root(environment).is_dir()
                files_before_close = {
                    member: _files_close_keeps(root) for member, root in roots.items()
                }
                packages = instance_cache_root(store_root) / "plugin-packages"
                held_before_close = frozenset(
                    child.name for child in packages.iterdir() if child.is_dir()
                )
                historical_runs = {
                    member: state.services.runtime.resident_state(member).runs
                    for member in subtree
                }

                # CASCADE-CLOSE
                closed = await client.workspaces.archive(
                    SdkContextId(str(parent)),
                    PublicWorkspaceArchiveRequest(
                        expected_revision=own_after.record.revision
                    ),
                    wait_for_archived=True,
                    idempotency_key=IdempotencyKey("close:parent"),
                )
                assert isinstance(closed, Success), closed
                assert closed.unwrap().lifecycle is SdkContextLifecycle.CLOSED
                for member in subtree:
                    settled = state.services.runtime.resident_state(member)
                    assert settled.record.lifecycle is ContextLifecycle.CLOSED
                    assert all(run.phase in SETTLED_RUN_PHASES for run in settled.runs)
                # Already-ended work remains historical when its Context closes.
                # The parent parked twice: once after starting its children and
                # once after the closed first child's result woke it.
                for member, parked in ((parent, 2), (second, 1), (third, 1)):
                    assert [run.phase for run in historical_runs[member]] == [
                        RunPhase.WAITING
                    ] * parked
                    assert (
                        state.services.runtime.resident_state(member).runs
                        == historical_runs[member]
                    )
                parent_closed_at = await _closed_at(http, parent)
                for child in (first, second, third):
                    assert await _closed_at(http, child) <= parent_closed_at

                # STORAGE-CLASSES: close retains Context state and environments.
                for member, root in roots.items():
                    before = files_before_close[member]
                    if member == parent:
                        # The parent's wake superseded its first namespace
                        # generation; generation retention, not close, drops it.
                        before = frozenset(
                            path for path in before if not path.startswith("namespace/")
                        )
                    assert before <= _files(root)
                for environment in environments.values():
                    assert environment.is_dir()
                # CLOSE-TRIGGERS-LEASE-RECLAIM: every entry the Host holds stays
                assert held_before_close <= frozenset(
                    child.name for child in packages.iterdir() if child.is_dir()
                )

                # CLOSED-PARENT-HAS-NO-OPEN-CHILD: no reopen under a closed parent
                second_revision = state.services.runtime.resident_state(
                    second
                ).record.revision
                reopened = await state.services.context_lifecycle.reopen(
                    MutationCallContext(
                        call=BoundaryCallContext(
                            request_id=RequestId("reopen:second"),
                            principal_id=PrincipalId("local:operator"),
                            capabilities=frozenset(),
                            source_plane=BoundarySourcePlane.PUBLIC,
                            trace_context=BoundaryTraceContext(),
                        ),
                        idempotency_key=AppIdempotencyKey("reopen:second"),
                    ),
                    second,
                    second_revision,
                )
                assert isinstance(reopened, Failure), reopened
                refusal = reopened.failure()
                assert isinstance(refusal, ConflictBoundaryError)
                assert refusal.problem.detail == {
                    "reason": "ancestor_not_open",
                    "context_id": parent,
                    "lifecycle": "closed",
                }
                assert (
                    state.services.runtime.resident_state(second).record.lifecycle
                    is ContextLifecycle.CLOSED
                )

                # STORE-USAGE-OBSERVABLE: sampled once the Host has stopped
                # changing the closed members' stores.
                await _wait_for_closed_environments_evicted(roots, subtree)
                parent_view = await _observability(http, parent)
                member_bytes = [
                    await _bytes(await _observability(http, member), "state_bytes")
                    for member in subtree
                ]
                subtree_bytes = await _bytes(parent_view, "subtree_state_bytes")
                assert subtree_bytes == sum(member_bytes)
                status, system = await _json(
                    http, "GET", "/ui-api/v1/diagnostics/system"
                )
                assert status == 200, system
                storage = system["storage"]
                assert isinstance(storage, dict)
                state_before_delete = await _bytes(storage, "state_bytes")
                assert state_before_delete >= subtree_bytes
                cache_roots = storage["cache_roots"]
                assert isinstance(cache_roots, list)
                cache_root_names: set[str] = set()
                for row in cache_roots:
                    cache_root = json_object(row, context="Instance storage cache root")
                    root_name = cache_root["root"]
                    assert isinstance(root_name, str)
                    cache_root_names.add(root_name)
                assert "plugin-packages" in cache_root_names
                assert storage["shared_task_environment_bytes"]["sampled_at"]
                assert storage["shared_task_environment_bytes"]["bytes"] > 0

                personal_root = context_store_root(store_root, personal)
                personal_before = _digest(personal_root)
                provisioning_ids = {
                    member: directory_entry.provisioning_message_id
                    for member in subtree
                    if (
                        directory_entry := state.services.runtime.state.contexts.entry(
                            member
                        )
                    )
                    is not None
                }

                # DELETE-CLOSED-SUBTREE and DELETE-IS-RECOVERABLE (a retry)
                deleted = await client.workspaces.delete(
                    SdkContextId(str(parent)),
                    PublicWorkspaceDeleteRequest(),
                    idempotency_key=IdempotencyKey("delete:parent"),
                )
                assert isinstance(deleted, Success), deleted
                deletion = deleted.unwrap()
                assert str(deletion.workspace_id) == parent
                assert [member.root for member in deletion.deleted_context_ids] == [
                    *subtree
                ]
                retried = await client.workspaces.delete(
                    SdkContextId(str(parent)),
                    PublicWorkspaceDeleteRequest(),
                    idempotency_key=IdempotencyKey("delete:parent"),
                )
                assert isinstance(retried, Success), retried
                assert retried.unwrap() == deletion
                directory = state.services.runtime.state.contexts
                for member, root in roots.items():
                    assert not root.exists()
                    tombstone = directory.tombstone(member)
                    assert tombstone is not None
                    assert tombstone.provisioning_message_id == provisioning_ids[member]
                    assert directory.entry(member) is None
                for environment in environments.values():
                    assert not environment.exists()
                assert _digest(personal_root) == personal_before

                # DELETED-CONTEXT-READS
                status, body = await _json(
                    http, "GET", f"/api/v1/workspaces/{parent}/lifecycle"
                )
                assert status == 410, body
                assert _problem(body)["code"] == "context_deleted"
                status, body = await _json(http, "GET", f"/ui-api/v1/contexts/{second}")
                assert status == 410, body
                assert await _history(
                    http, f"/ui-api/v1/contexts/{personal}/history/messages"
                )

                # STORE-USAGE-OBSERVABLE after delete
                status, system = await _json(
                    http, "GET", "/ui-api/v1/diagnostics/system"
                )
                assert status == 200, system
                storage_after = system["storage"]
                assert isinstance(storage_after, dict)
                assert await _bytes(storage_after, "state_bytes") == (
                    state_before_delete - subtree_bytes
                )

                # INSTANCE-HISTORY-REDACTION through the raw history read
                tombstones = {
                    record["message_id"]: record
                    for record in await _history(
                        http, "/ui-api/v1/instance/history/messages"
                    )
                    if record["message_id"] in provisioning_ids.values()
                }
                assert set(tombstones) == set(provisioning_ids.values())
                for member, message_id in provisioning_ids.items():
                    record = tombstones[message_id]
                    assert record["message_name"] == "instance.context_tombstone"
                    data = record["data"]
                    assert isinstance(data, dict)
                    assert set(data) == {"context_id", "deleted_at"}
                    assert data["context_id"] == member
        # INSTANCE-HISTORY-REDACTION in the stopped store's bytes
        log_path = instance_message_log_path(store_root)
        stored = b"".join(
            path.read_bytes()
            for path in (log_path, log_path.with_name(f"{log_path.name}-wal"))
            if path.exists()
        )
        assert _MARKER.encode() not in stored
        await anyio.lowlevel.checkpoint()


async def _create(http: httpx.AsyncClient, name: str) -> ContextId:
    response = await http.post(
        "/ui-api/v1/contexts",
        headers=_headers(f"create:{name}"),
        json={"name": f"{_MARKER} {name}"},
    )
    assert response.status_code == 200, response.text
    return ContextId(response.json()["context_id"])


async def _close(
    http: httpx.AsyncClient, state: HostServerState, context_id: ContextId
) -> None:
    revision = state.services.runtime.resident_state(context_id).record.revision
    response = await http.post(
        f"/api/v1/workspaces/{context_id}:archive",
        params={"wait_for_archived": "true"},
        headers=_headers(f"close:{context_id}:{revision}"),
        json={"expected_revision": revision},
    )
    assert response.status_code == 200, response.text
    assert response.json()["lifecycle"] == "closed"


@pytest.mark.anyio
async def test_cancelled_delete_retry_joins_the_owner_log_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    close_started = anyio.Event()
    release_close = anyio.Event()
    close_finished = anyio.Event()
    first_finished = anyio.Event()
    retry_entered = anyio.Event()
    original_close = SQLiteMessageLog.close
    original_retire = LocalContextDeletion.retire
    original_remove = LocalContextDeletion.remove_store
    replies: list[tuple[int, dict[str, object]]] = []

    async with scripted_inference(store_root, monkeypatch, ()):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://perdura.test",
                headers={"Authorization": f"Bearer {http_app_token(app)}"},
            ) as http:
                target = await _create(http, "cancelled-retirement")
                await _close(http, state, target)

                async def gated_close(log: SQLiteMessageLog) -> None:
                    if str(log.owner_id) == str(target):
                        close_started.set()
                        await release_close.wait()
                        await original_close(log)
                        close_finished.set()
                    else:
                        await original_close(log)

                async def observe_retry(
                    deletion: LocalContextDeletion, context_id: ContextId
                ) -> None:
                    retry_entered.set()
                    await original_retire(deletion, context_id)

                async def remove_after_close(
                    deletion: LocalContextDeletion, context_id: ContextId
                ) -> None:
                    if not close_finished.is_set():
                        raise RuntimeError("Context removal preceded owner log closure")
                    await original_remove(deletion, context_id)

                async def first_delete(scope: anyio.CancelScope) -> None:
                    with scope:
                        await _json(
                            http,
                            "POST",
                            f"/api/v1/workspaces/{target}:delete",
                            key="delete:cancelled-retirement",
                        )
                    first_finished.set()

                async def retry_delete() -> None:
                    replies.append(
                        await _json(
                            http,
                            "POST",
                            f"/api/v1/workspaces/{target}:delete",
                            key="delete:cancelled-retirement",
                        )
                    )

                with monkeypatch.context() as retirement:
                    retirement.setattr(SQLiteMessageLog, "close", gated_close)
                    retirement.setattr(
                        LocalContextDeletion, "remove_store", remove_after_close
                    )
                    async with anyio.create_task_group() as group:
                        try:
                            scope = anyio.CancelScope()
                            group.start_soon(first_delete, scope)
                            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                                await close_started.wait()
                                scope.cancel()
                                await first_finished.wait()
                            retirement.setattr(
                                LocalContextDeletion, "retire", observe_retry
                            )
                            group.start_soon(retry_delete)
                            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                                await retry_entered.wait()
                                await anyio.wait_all_tasks_blocked()
                            assert context_store_root(store_root, target).exists()
                            assert replies == []
                        finally:
                            release_close.set()
                assert len(replies) == 1
                status, body = replies[0]
                assert status == 200, body
                assert body["deleted_context_ids"] == [target]
                assert not context_store_root(store_root, target).exists()


@pytest.mark.anyio
@pytest.mark.parametrize("failure", (sqlite3.OperationalError, TimeoutError))
async def test_delete_preserves_the_store_after_owner_log_close_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: type[Exception]
) -> None:
    store_root = tmp_path / "instance"
    original_close = aiosqlite.Connection.close
    failed_connections: list[aiosqlite.Connection] = []
    async with scripted_inference(store_root, monkeypatch, ()):
        app = create_test_http_app(store_root)
        try:
            async with app.router.lifespan_context(app):
                state = host_server_state(app)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as http:
                    target = await _create(http, "failed-retirement")
                    await _close(http, state, target)

                    async def failed_close(connection: aiosqlite.Connection) -> None:
                        databases = await connection.execute_fetchall(
                            "PRAGMA database_list"
                        )
                        if any(
                            row[2] == str(context_store_path(store_root, target))
                            for row in databases
                        ):
                            failed_connections.append(connection)
                            raise failure("injected log close failure")
                        await original_close(connection)

                    with monkeypatch.context() as retirement:
                        retirement.setattr(aiosqlite.Connection, "close", failed_close)
                        for _ in range(2):
                            status, body = await _json(
                                http,
                                "POST",
                                f"/api/v1/workspaces/{target}:delete",
                                key="delete:failed-retirement",
                            )
                            assert status == 503, body
                            assert context_store_root(store_root, target).exists()
                            entry = state.services.runtime.state.contexts.entry(target)
                            assert entry is not None
                            assert entry.phase.value == "deleting"
        finally:
            for connection in failed_connections:
                await original_close(connection)
        recovered = create_test_http_app(store_root)
        recovery_refused = False
        try:
            async with recovered.router.lifespan_context(recovered):
                pass
        except* ContextRuntimeUnavailableError:
            recovery_refused = True
        assert recovery_refused
        assert context_store_root(store_root, target).exists()


@pytest.mark.anyio
async def test_a_stalled_retirement_log_close_does_not_hold_host_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    close_started = anyio.Event()
    release_close = anyio.Event()
    retirement_ready = anyio.Event()
    host_exited = anyio.Event()
    original_close = aiosqlite.Connection.close
    connection_closed = anyio.Event()
    replies: list[tuple[int, dict[str, object]]] = []
    targets: list[ContextId] = []

    async with scripted_inference(store_root, monkeypatch, ()):
        monkeypatch.setattr(http_app, "_TEST_SHUTDOWN_DEADLINE_SECONDS", 0.1)
        app = create_test_http_app(store_root)

        async def delete_then_exit() -> None:
            async with app.router.lifespan_context(app):
                state = host_server_state(app)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://perdura.test",
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as http:
                    target = await _create(http, "stalled-retirement")
                    targets.append(target)
                    await _close(http, state, target)

                    async def stalled_close(connection: aiosqlite.Connection) -> None:
                        databases = await connection.execute_fetchall(
                            "PRAGMA database_list"
                        )
                        if any(
                            row[2] == str(context_store_path(store_root, target))
                            for row in databases
                        ):
                            close_started.set()
                            await release_close.wait()
                            await original_close(connection)
                            connection_closed.set()
                        else:
                            await original_close(connection)

                    monkeypatch.setattr(aiosqlite.Connection, "close", stalled_close)
                    retirement_ready.set()
                    replies.append(
                        await _json(
                            http,
                            "POST",
                            f"/api/v1/workspaces/{target}:delete",
                            key="delete:stalled-retirement",
                        )
                    )
                    assert context_store_root(store_root, target).exists()
                    entry = state.services.runtime.state.contexts.entry(target)
                    assert entry is not None
                    assert entry.phase.value == "deleting"
            host_exited.set()

        async with anyio.create_task_group() as group:
            try:
                group.start_soon(delete_then_exit)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await retirement_ready.wait()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await close_started.wait()
                with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await host_exited.wait()
                exited_with_stalled_log = host_exited.is_set()
                if exited_with_stalled_log:
                    recovered = create_test_http_app(store_root)
                    recovery_refused = False
                    try:
                        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                            async with recovered.router.lifespan_context(recovered):
                                pass
                    except* ContextRuntimeUnavailableError:
                        recovery_refused = True
                    assert recovery_refused
                    assert context_store_root(store_root, targets[0]).exists()
            finally:
                release_close.set()
                if close_started.is_set():
                    with anyio.fail_after(
                        RUNTIME_OBSERVATION_BUDGET_SECONDS, shield=True
                    ):
                        await connection_closed.wait()
        assert exited_with_stalled_log
        assert len(replies) == 1
        status, body = replies[0]
        assert status == 503, body
        recovered = create_test_http_app(store_root)
        async with recovered.router.lifespan_context(recovered):
            directory = host_server_state(recovered).services.runtime.state.contexts
            assert directory.tombstone(targets[0]) is not None
            assert not context_store_root(store_root, targets[0]).exists()


@pytest.mark.anyio
async def test_a_delete_refuses_without_changing_anything_until_nothing_reads_the_subtree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, ()):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://perdura.test",
                headers={"Authorization": f"Bearer {http_app_token(app)}"},
            ) as http:
                personal = state.services.runtime.state.contexts.personal_context_id
                assert personal is not None
                source = await _create(http, "source")
                reader = await _create(http, "reader")
                uploaded = await http.post(
                    f"/api/v1/contexts/{source}/upload",
                    headers=_headers("upload:source"),
                    files={"file": ("shared.txt", b"shared bytes", "text/plain")},
                )
                assert uploaded.status_code == 200, uploaded.text
                published = await http.post(
                    f"/ui-api/v1/contexts/{source}/exports",
                    headers=_headers("publish:source"),
                    json={
                        "export_id": "shared",
                        "resource_id": uploaded.json()["resource_id"],
                        "expected_version": None,
                        "label": "Shared file",
                    },
                )
                assert published.status_code == 200, published.text
                granted = await http.patch(
                    f"/ui-api/v1/contexts/{source}/resource-grants",
                    headers=_headers("grant:source"),
                    json={
                        "expected_revision": state.services.runtime.resident_state(
                            source
                        ).record.revision,
                        "resource_grants": [
                            {
                                "resource": "export",
                                "audience": "context",
                                "grantee_context_id": reader,
                                "export_id": "shared",
                                "access": "read_only",
                            }
                        ],
                    },
                )
                assert granted.status_code == 200, granted.text
                attached = await http.post(
                    f"/ui-api/v1/contexts/{reader}/references",
                    headers=_headers("attach:reader"),
                    json={
                        "source_context_id": source,
                        "export_id": "shared",
                        "mode": "live",
                        "version": None,
                        "label": "Shared file",
                    },
                )
                assert attached.status_code == 200, attached.text
                reference_id = attached.json()["reference_id"]
                source_root = context_store_root(store_root, source)

                async def refused(target: ContextId, key: str) -> Mapping[str, object]:
                    before = _digest(source_root)
                    status, body = await _json(
                        http, "POST", f"/api/v1/workspaces/{target}:delete", key=key
                    )
                    assert status == 409, body
                    assert (
                        state.services.runtime.state.contexts.entry(target) is not None
                    )
                    assert _digest(source_root) == before
                    return json_object(
                        _problem(body)["detail"],
                        context="Context delete refusal detail",
                    )

                # DELETE-CLOSED-SUBTREE: the personal root and an open Context
                assert (await refused(personal, "delete:personal"))["reason"] == (
                    "personal_root"
                )
                not_closed = await refused(source, "delete:open-source")
                assert not_closed["reason"] == "member_not_closed"
                assert not_closed["blockers"] == [
                    {"context_id": source, "lifecycle": "open"}
                ]

                # DELETE-RESPECTS-LIVE-REFERENCES
                await _close(http, state, source)
                live = await refused(source, "delete:referenced-source")
                assert live["reason"] == "live_reference"
                assert live["blockers"] == [
                    {
                        "context_id": reader,
                        "lifecycle": "open",
                        "reference_id": reference_id,
                        "export_id": "shared",
                        "source_context_id": source,
                    }
                ]
                await _close(http, state, reader)
                status, body = await _json(
                    http,
                    "POST",
                    f"/api/v1/workspaces/{source}:delete",
                    key="delete:source",
                )
                assert status == 200, body
                assert body["deleted_context_ids"] == [source]
                assert not source_root.exists()

                # DELETED-CONTEXT-READS: the reader's reference states the deletion
                revision = state.services.runtime.resident_state(reader).record.revision
                reopened = await http.post(
                    f"/api/v1/workspaces/{reader}:restore",
                    headers=_headers("reopen:reader"),
                    json={"expected_revision": revision},
                )
                assert reopened.status_code == 200, reopened.text
                status, body = await _json(
                    http,
                    "GET",
                    f"/ui-api/v1/contexts/{reader}/references/{reference_id}",
                )
                assert status == 410, body
                assert _problem(body)["code"] == "context_deleted"


@pytest.mark.anyio
async def test_an_interrupted_delete_completes_at_the_next_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    removals: list[ContextId] = []
    original_remove = LocalContextDeletion.remove_store

    async def remove_then_stop(
        self: LocalContextDeletion, context_id: ContextId
    ) -> None:
        await original_remove(self, context_id)
        removals.append(context_id)
        raise RuntimeError("the Host stopped after removing one root")

    async with scripted_inference(store_root, monkeypatch, ()):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://perdura.test",
                headers={"Authorization": f"Bearer {http_app_token(app)}"},
            ) as http:
                target = await _create(http, "interrupted")
                await _close(http, state, target)
                with monkeypatch.context() as interrupted:
                    interrupted.setattr(
                        LocalContextDeletion, "remove_store", remove_then_stop
                    )
                    status, body = await _json(
                        http,
                        "POST",
                        f"/api/v1/workspaces/{target}:delete",
                        key="delete:interrupted",
                    )
                assert status == 500, body
                assert removals == [target]
                entry = state.services.runtime.state.contexts.entry(target)
                assert entry is not None
                assert entry.phase.value == "deleting"
                status, body = await _json(
                    http, "GET", f"/api/v1/workspaces/{target}/lifecycle"
                )
                assert status == 410, body

        # DELETE-IS-RECOVERABLE: the next start finishes before any owner opens
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            directory = state.services.runtime.state.contexts
            assert directory.entry(target) is None
            assert directory.tombstone(target) is not None
            assert not context_store_root(store_root, target).exists()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://perdura.test",
                headers={"Authorization": f"Bearer {http_app_token(app)}"},
            ) as http:
                status, body = await _json(
                    http,
                    "POST",
                    f"/api/v1/workspaces/{target}:delete",
                    key="delete:interrupted",
                )
                assert status == 200, body
                assert body["deleted_context_ids"] == [target]


_SPAWN_AND_PARK = execute_python_turn(
    "Provisioning one child and parking.",
    """child = await agents.create("Park until its Context closes.")
await suspend()""",
)


@pytest.mark.anyio
async def test_host_start_closes_an_open_child_left_under_a_closed_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, (_SPAWN_AND_PARK, _PARK)):
        app = create_test_http_app(store_root)
        with monkeypatch.context() as before_cascade:
            # Data written before close cascaded: the parent closes alone.
            async def no_cascade(*_args: object, **_kwargs: object) -> None:
                return None

            initialize = ContextCloseCompletion.__init__

            class HistoricalSnapshots:
                def __init__(self, contexts):
                    self.contexts = contexts

                async def current(self, context_id):
                    return (await self.snapshot(context_id)).current_view()

                async def snapshot(self, context_id):
                    snapshot = await self.contexts.snapshot(context_id)
                    if context_id != parent:
                        return snapshot.model_copy(
                            update={
                                "record": snapshot.record.model_copy(
                                    update={
                                        "lifecycle": ContextLifecycle.CLOSED,
                                    }
                                ),
                            }
                        )
                    return snapshot

            def historical_completion(completion, *, contexts, **arguments):
                initialize(
                    completion, contexts=HistoricalSnapshots(contexts), **arguments
                )

            before_cascade.setattr(
                ContextRunClosing, "close_open_descendants_held", no_cascade
            )
            before_cascade.setattr(
                ContextCloseCompletion, "__init__", historical_completion
            )
            async with app.router.lifespan_context(app):
                state = host_server_state(app)
                transport = httpx.ASGITransport(app=app)
                async with Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=http_app_token(app),
                ) as client:
                    started = await client.contexts.create(
                        ContextCreateRequest(
                            goal="provision one child that parks",
                            spec=ContextCreateSpec(
                                model_id="fake-model",
                                mcp_servers=(),
                            ),
                        ),
                        idempotency_key=IdempotencyKey("run:repair-parent"),
                    )
                    assert isinstance(started, Success), started
                    parent_run = started.unwrap()
                    parent = ContextId(parent_run.context_id)
                    await wait_for_context_state(
                        state,
                        context_id=parent_run.context_id,
                        predicate=lambda snapshot: context_execution_status(snapshot)
                        is ContextExecutionStatus.WAITING,
                        what="the parent Context to wait",
                    )
                    (child,) = (
                        state.services.runtime.state.contexts.descendant_context_ids(
                            parent
                        )
                    )
                    child_before_close = await wait_for_context_state(
                        state,
                        context_id=str(child),
                        predicate=lambda snapshot: any(
                            run.phase is RunPhase.WAITING for run in snapshot.runs
                        ),
                        what="a parked child Run",
                    )
                    async with httpx.AsyncClient(
                        transport=transport,
                        base_url="http://perdura.test",
                        headers={"Authorization": f"Bearer {http_app_token(app)}"},
                    ) as http:
                        await _close(http, state, parent)
                    assert (
                        state.services.runtime.resident_state(child).record.lifecycle
                        is ContextLifecycle.OPEN
                    )

        # STARTUP-REPAIRS-OPEN-CHILDREN
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            await _wait_lifecycle(state, child, ContextLifecycle.CLOSED)
            repaired = state.services.runtime.resident_state(child)
            assert repaired.runs == child_before_close.runs
            assert (
                state.services.runtime.resident_state(parent).record.lifecycle
                is ContextLifecycle.CLOSED
            )
            repaired_position = repaired.log_position
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            await state.services.runtime.snapshot(child)
            assert (
                state.services.runtime.resident_state(child).log_position
                == repaired_position
            )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "barrier", ("admission", "dispatch", "admission-restart", "dispatch-restart")
)
async def test_a_committed_step_closed_before_dispatch_settles_without_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, barrier: str
) -> None:
    committed = anyio.Event()
    release = anyio.Event()
    selected: ContextId | None = None
    lifetimes: dict[ContextId, anyio.CancelScope] = {}
    restarted = anyio.Event()
    serve = ContextRunLoop.run
    admit = ContextStepAdmission.__call__
    initialize = ContextRunLoop.__init__

    async def restartable_run(
        loop: ContextRunLoop,
        *,
        task_status: TaskStatus[None] = anyio.TASK_STATUS_IGNORED,
    ) -> None:
        if loop.context_id in lifetimes:
            restarted.set()
        with anyio.CancelScope() as lifetime:
            lifetimes[loop.context_id] = lifetime
            await serve(loop, task_status=task_status)

    async def gated_admit(admission, command, **arguments):
        nonlocal selected
        receipt = await admit(admission, command, **arguments)
        if selected is None:
            selected = command.data.context_id
            if barrier.startswith("admission"):
                committed.set()
                await release.wait()
        return receipt

    def initialize_loop(loop, *, filesystem, **arguments):
        async def resolve_filesystem(run):
            if loop.context_id == selected and barrier.startswith("dispatch"):
                committed.set()
                await release.wait()
            return await filesystem(run=run)

        initialize(loop, filesystem=resolve_filesystem, **arguments)

    monkeypatch.setattr(ContextRunLoop, "run", restartable_run)
    monkeypatch.setattr(ContextStepAdmission, "__call__", gated_admit)
    monkeypatch.setattr(ContextRunLoop, "__init__", initialize_loop)
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, (_PARK,)) as inference:
        app = create_test_http_app(root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                started = await client.contexts.create(
                    ContextCreateRequest(
                        goal="Close a committed Step before it executes",
                        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                    ),
                    idempotency_key=IdempotencyKey("close-before-dispatch"),
                )
                assert isinstance(started, Success), started
                run = started.unwrap()
                try:
                    await committed.wait()
                    owner = ContextId(run.context_id)
                    before = state.services.runtime.resident_state(owner)
                    run_id = before.runs[-1].invocation.run_id
                    assert before.active_step(run_id) is not None
                    closed = await client.workspaces.archive(
                        SdkContextId(run.context_id),
                        PublicWorkspaceArchiveRequest(
                            expected_revision=before.record.revision
                        ),
                        idempotency_key=IdempotencyKey("close-committed-step"),
                    )
                    assert isinstance(closed, Success), closed
                    await wait_for_run_phase(
                        state,
                        context_id=run.context_id,
                        run_id=run_id,
                        phase=RunPhase.CANCELLING,
                    )
                    if barrier.endswith("restart"):
                        lifetimes[owner].cancel()
                        await restarted.wait()
                finally:
                    release.set()
                await wait_for_run_phase(
                    state,
                    context_id=run.context_id,
                    run_id=run_id,
                    phase=RunPhase.CANCELLED,
                )
                after = state.services.runtime.resident_state(owner)
                assert after.run(run_id).phase is RunPhase.CANCELLED
                (terminal,) = (step.terminal for step in after.steps_of(run_id))
                assert terminal is not None
                assert terminal.kind is StepTerminalKind.CANCELLED, (
                    terminal.model_dump_json()
                )
                assert terminal.execution is not None
                assert terminal.execution.code_began is False
                assert terminal.progress is None
                assert inference.request_count == 0
                await _wait_lifecycle(state, owner, ContextLifecycle.CLOSED)


@pytest.mark.anyio
async def test_delete_joins_a_closed_environment_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eviction_entered = anyio.Event()
    release_eviction = anyio.Event()
    deletion_progress = anyio.Event()
    reclaim_entered = anyio.Event()
    target: Path | None = None
    original_evict = TaskEnvironmentManager.evict
    original_reclaim = TaskEnvironmentRegistry.reclaim

    async def evict(
        self: TaskEnvironmentManager, still_closed: Callable[[], Awaitable[bool]]
    ) -> bool:
        async def held_closed() -> bool:
            closed = await still_closed()
            if self.runtime_root == target and closed:
                eviction_entered.set()
                await release_eviction.wait()
            return closed

        return await original_evict(self, held_closed)

    async def reclaim(self: TaskEnvironmentRegistry, runtime_root: Path) -> None:
        if runtime_root == target:
            reclaim_entered.set()
            deletion_progress.set()
        await original_reclaim(self, runtime_root)

    monkeypatch.setattr(TaskEnvironmentManager, "evict", evict)
    monkeypatch.setattr(TaskEnvironmentRegistry, "reclaim", reclaim)
    async with scripted_inference(tmp_path, monkeypatch, (_PARK,)):
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Park until the operator archives this workspace.",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("eviction-delete-create"),
            )
            assert isinstance(created, Success), created
            owner = ContextId(created.unwrap().context_id)
            state = host_server_state(host.app)
            parked = await wait_for_context_state(
                state,
                context_id=str(owner),
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[-1].phase is RunPhase.WAITING,
                what="the workspace to park before archive",
            )
            target = context_environment_root(tmp_path, owner)
            archived = await host.sdk.workspaces.archive(
                SdkContextId(str(owner)),
                PublicWorkspaceArchiveRequest(expected_revision=parked.record.revision),
                wait_for_archived=True,
                idempotency_key=IdempotencyKey("eviction-delete-archive"),
            )
            assert isinstance(archived, Success), archived
            results = []

            async def delete() -> None:
                results.append(
                    await host.sdk.workspaces.delete(
                        SdkContextId(str(owner)),
                        PublicWorkspaceDeleteRequest(),
                        idempotency_key=IdempotencyKey("eviction-delete-remove"),
                    )
                )
                deletion_progress.set()

            try:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await eviction_entered.wait()
                    async with anyio.create_task_group() as group:
                        group.start_soon(delete)
                        await deletion_progress.wait()
                        assert reclaim_entered.is_set(), results
                        assert not results
                        assert context_store_root(tmp_path, owner).is_dir()
                        release_eviction.set()
            finally:
                release_eviction.set()
            assert len(results) == 1 and isinstance(results[0], Success), results
            assert not context_store_root(tmp_path, owner).exists()
