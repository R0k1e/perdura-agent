"""Task permission listing and revocation over rows, HTTP planes, and the Public SDK."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import cast

import anyio
import httpx
import pytest
from fastapi import FastAPI, Request
from helpers.held_contexts import HeldContext
from helpers.plugin_removal import held_context
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.settings_rows import SettingsRows
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    CommandSelector,
    EscalationKind,
    GrantExtent,
)
from perdura.abi.observability import ContextOwnerFailure, ContextUnavailableCause
from perdura.abi.tool.availability import AgentRole
from perdura.api.http.dashboard.context_settings import (
    router as dashboard_context_router,
)
from perdura.api.http.dashboard.settings import router as dashboard_settings_router
from perdura.api.http.deps import get_application_services
from perdura.api.http.public.task_permissions import router as public_router
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.context_actor_access import (
    ContextNotFoundError,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_settings_use_cases import (
    ContextSettingsRuntime,
    ContextSettingsUseCases,
)
from perdura.app.settings_use_cases import SettingsConfig, SettingsUseCases
from perdura.app.task_permissions import TaskPermissionsRuntime, read_task_permissions
from perdura.kernel.context.current_state_records import ContextWorkspaceGrants
from perdura.kernel.context.declaration_commands import DECLARATION_COMMANDS
from perdura.kernel.context.now import context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    CONTEXT,
    WORKSPACE_GRANTS,
    ContextTransaction,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDeletedError,
    ContextDirectory,
    ContextDirectoryEntry,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandIdReuseDetected,
    PositionedMessage,
)
from perdura.kernel.messaging.rows import RowKind
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    PrincipalId,
    RequestId,
)
from perdura.sdk import (
    AlwaysAllowEntry as SdkAlwaysAllowEntry,
)
from perdura.sdk import (
    Client,
    IdempotencyKey,
    RevokeTaskPermissionRequest,
)
from perdura.sdk import (
    ContextId as SdkContextId,
)
from perdura.sdk import (
    EscalationKind as SdkEscalationKind,
)
from perdura.sdk import (
    GrantExtent as SdkGrantExtent,
)
from returns.result import Success

pytestmark = pytest.mark.anyio

_PERSONAL = ContextId("personal")
_WORKSPACE = ContextId("workspace-1")
_HELPER = ContextId("helper-1")
_CLOSED = ContextId("closed-1")
_DAMAGED = ContextId("damaged-1")
_BUSY = ContextId("busy-1")

_HOST = AlwaysAllowEntry(
    kind=EscalationKind.NETWORK,
    target="api.example.test",
    extent=GrantExtent.CONTAINING,
)
_FILE = AlwaysAllowEntry(
    kind=EscalationKind.WRITE_OUTSIDE,
    target="/srv/out/report.txt",
)
_CMD = AlwaysAllowEntry(
    kind=EscalationKind.SHELL_EXTERNAL,
    target="/bin/echo hi",
    command=CommandSelector(argv=("/bin/echo", "hi"), cwd="/tmp"),
)


class _SpyRows:
    """Forwards row reads while recording every RowKind touched."""

    def __init__(self, inner: ContextRows, seen: list[str]) -> None:
        self._inner = inner
        self._seen = seen

    @property
    def position(self) -> LogPosition:
        return self._inner.position

    @property
    def context(self):
        self._seen.append(CONTEXT.name)
        return self._inner.context

    def get(self, kind: RowKind, *parts: str):
        self._seen.append(kind.name)
        return self._inner.get(kind, *parts)

    def all(self, kind: RowKind):
        self._seen.append(kind.name)
        return self._inner.all(kind)

    def where(self, kind: RowKind, lookup: str, value: str):
        self._seen.append(kind.name)
        return self._inner.where(kind, lookup, value)

    def page(self, kind: RowKind, page):
        self._seen.append(kind.name)
        return self._inner.page(kind, page)


class _CommandBackingStore:
    """In-memory CommandStore over one HeldContext's RowStore with idempotency."""

    def __init__(self, context: HeldContext) -> None:
        self._context = context
        self._lock = anyio.Lock()
        self._position = LogPosition(0)
        self._receipts: dict[str, tuple[object, AppendReceipt]] = {}
        self._messages: dict[MessageId, PositionedMessage] = {}

    async def execute(self, command: Command) -> AppendReceipt:
        definition = DECLARATION_COMMANDS[command.name]
        fingerprint = definition.fingerprint(command)
        async with self._lock:
            prior = self._receipts.get(str(command.command_id))
            if prior is not None:
                stored_fp, receipt = prior
                if stored_fp != fingerprint:
                    raise CommandIdReuseDetected(
                        command_id=command.command_id,
                        command_name=command.name,
                        stored_fingerprint=stored_fp,
                        requested_fingerprint=fingerprint,
                    )
                return receipt
            recorded: list[ContextTransaction] = []

            def apply(tx: ContextTransaction) -> None:
                definition.write(tx, command.data)
                recorded.append(tx)

            self._context.write(apply)
            (tx,) = recorded
            positions = []
            for message in tx.facts:
                self._position = LogPosition(self._position + 1)
                positions.append(self._position)
                self._messages[message.meta.id] = (self._position, 0, message)
            receipt = AppendReceipt(
                first_position=positions[0],
                last_position=positions[-1],
                message_ids=tuple(message.meta.id for message in tx.facts),
            )
            self._receipts[str(command.command_id)] = (fingerprint, receipt)
            return receipt

    def get_message(self, message_id: MessageId) -> PositionedMessage | None:
        return self._messages.get(message_id)


class _TaskPermissionRuntime(SettingsRows):
    def __init__(
        self,
        *contexts: HeldContext,
        fail_reads: dict[ContextId, Exception] | None = None,
        hide_messages: bool = False,
    ) -> None:
        super().__init__(*contexts)
        self._by_id = {ctx.context_id: ctx for ctx in contexts}
        self._fail_reads = fail_reads or {}
        self._hide_messages = hide_messages
        self._stores = {ctx.context_id: _CommandBackingStore(ctx) for ctx in contexts}
        self._clock = 5000.0
        self.kinds_read: dict[ContextId, list[str]] = {}

    def workspace_grants(self, context_id: ContextId) -> tuple[AlwaysAllowEntry, ...]:
        return self._by_id[context_id].ask(context_now).workspace_grants

    def command_time(self) -> OccurredAt:
        self._clock += 1.0
        return OccurredAt(self._clock)

    @asynccontextmanager
    async def hold(self):
        yield

    async def snapshot_directory(
        self, call_context: BoundaryCallContext
    ) -> ContextDirectory:
        base = await super().snapshot_directory(call_context)
        updated: list[ContextDirectoryEntry] = []
        for entry in base.entries:
            held = self._by_id.get(entry.intent.context_id)
            if held is not None:
                meta = held.ask(lambda rows: rows.context)
                entry = entry.model_copy(
                    update={
                        "intent": entry.intent.model_copy(
                            update={
                                "parent_context_id": meta.parent_context_id,
                                "layer": meta.layer,
                                "title": meta.title,
                            }
                        )
                    }
                )
            updated.append(entry)
        return ContextDirectory(
            personal_context_id=base.personal_context_id, entries=tuple(updated)
        )

    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT:
        if context_id in self._fail_reads:
            raise self._fail_reads[context_id]
        seen = self.kinds_read.setdefault(context_id, [])

        def wrapped(rows: ContextRows) -> AnswerT:
            return question(cast("ContextRows", _SpyRows(rows, seen)))

        return await super().read(call, context_id, wrapped)

    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None:
        del call
        if context_id == _DAMAGED:
            return "Damaged Workspace"
        return None

    async def submit(
        self,
        call_context: MutationCallContext,
        context_id: ContextId,
        command: Command,
    ) -> AppendReceipt:
        del call_context
        store = self._stores.get(context_id)
        if store is None:
            raise LookupError(f"Unknown context {context_id}")
        return await store.execute(command)

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        if self._hide_messages:
            return None
        store = self._stores.get(context_id)
        return None if store is None else store.get_message(message_id)


def _app(
    runtime: _TaskPermissionRuntime,
    *,
    principal: str | None = "local:operator",
) -> FastAPI:
    use_cases = ContextSettingsUseCases(
        cast("ContextSettingsRuntime", runtime),
        cast("SettingsConfig", None),
        settings=cast("SettingsUseCases", None),
    )

    class Services:
        context_settings = use_cases

    app = FastAPI()
    app.include_router(public_router)
    app.include_router(dashboard_settings_router)
    app.include_router(dashboard_context_router)
    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.principal_id = principal
        request.state.capabilities = frozenset()
        request.state.request_id = "task-permissions-test"
        return await call_next(request)

    return app


def _seed_contexts() -> _TaskPermissionRuntime:
    personal = held_context(_PERSONAL)
    workspace = held_context(_WORKSPACE, parent_context_id=_PERSONAL)
    workspace.write(
        lambda tx: tx.put(
            tx.context.model_copy(update={"title": "Research"}),
            ContextWorkspaceGrants(
                entries=(_HOST, _FILE),
                granted_at=(OccurredAt(1000.0), OccurredAt(2000.0)),
            ),
        )
    )
    helper = held_context(_HELPER, parent_context_id=_WORKSPACE)
    helper.write(
        lambda tx: tx.put(
            tx.context.model_copy(
                update={"title": "Fetcher", "layer": AgentRole.CHILD}
            ),
            ContextWorkspaceGrants(entries=(_CMD,)),
        )
    )
    closed = held_context(
        _CLOSED, parent_context_id=_PERSONAL, lifecycle=ContextLifecycle.CLOSED
    )
    closed.write(
        lambda tx: tx.put(
            tx.context.model_copy(update={"title": "Archived"}),
            ContextWorkspaceGrants(entries=(_FILE,)),
        )
    )
    damaged = held_context(_DAMAGED, parent_context_id=_PERSONAL)
    damaged.write(
        lambda tx: tx.put(tx.context.model_copy(update={"title": "Damaged Workspace"}))
    )
    busy = held_context(_BUSY, parent_context_id=_PERSONAL)
    busy.write(
        lambda tx: tx.put(tx.context.model_copy(update={"title": "Busy Workspace"}))
    )
    damaged_error = ContextRuntimeUnavailableError(
        context_id=_DAMAGED,
        cause=ContextUnavailableCause.OWNER_FAILED,
        failure=ContextOwnerFailure.STORE_FAILED,
    )
    return _TaskPermissionRuntime(
        personal,
        workspace,
        helper,
        closed,
        damaged,
        busy,
        fail_reads={
            _DAMAGED: damaged_error,
            _BUSY: TimeoutError("database is locked"),
        },
    )


async def test_listing_reads_only_grant_rows_omits_closed_and_names_unreadable() -> (
    None
):
    runtime = _seed_contexts()
    app = _app(runtime)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        public_res = await client.get("/api/v1/task-permissions")
        dash_res = await client.get("/ui-api/v1/settings/instance/task-permissions")

    assert public_res.status_code == 200, public_res.text
    assert dash_res.status_code == 200, dash_res.text
    assert public_res.json() == dash_res.json()

    body = public_res.json()
    assert [group["context_id"] for group in body["contexts"]] == [
        str(_WORKSPACE),
        str(_HELPER),
    ]
    ws_group, helper_group = body["contexts"]
    assert ws_group["display_name"] == "Research"
    assert ws_group["layer"] == "workspace"
    assert ws_group["workspace_context_id"] == str(_WORKSPACE)
    assert [item["granted_at"] for item in ws_group["entries"]] == [1000.0, 2000.0]

    assert helper_group["display_name"] == "Fetcher"
    assert helper_group["layer"] == "child"
    assert helper_group["parent_context_id"] == str(_WORKSPACE)
    assert helper_group["workspace_context_id"] == str(_WORKSPACE)
    assert helper_group["entries"][0]["granted_at"] is None

    # Closed Agents do not appear.
    assert str(_CLOSED) not in {g["context_id"] for g in body["contexts"]}

    # Damaged and busy Contexts do not break listing and are named as unreadable.
    unreadable = {item["context_id"]: item for item in body["unavailable"]}
    assert set(unreadable) == {str(_DAMAGED), str(_BUSY)}
    assert unreadable[str(_DAMAGED)]["title"] == "Damaged Workspace"
    assert unreadable[str(_DAMAGED)]["cause"] == "owner_failed"
    assert unreadable[str(_DAMAGED)]["failure"] == "store_failed"
    assert unreadable[str(_BUSY)]["title"] == "Busy Workspace"
    assert unreadable[str(_BUSY)]["cause"] is None

    # Listing only asked each Context for its CONTEXT metadata and WORKSPACE_GRANTS row.
    for context_id, kinds in runtime.kinds_read.items():
        assert set(kinds) <= {CONTEXT.name, WORKSPACE_GRANTS.name}, (context_id, kinds)


async def test_revoke_is_authenticated_idempotent_concurrent_safe_and_removes_the_grant() -> (
    None
):
    runtime = _seed_contexts()
    app = _app(runtime)
    unauthed = _app(runtime, principal=None)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=unauthed), base_url="http://testserver"
    ) as client:
        assert (await client.get("/api/v1/task-permissions")).status_code == 403
        assert (
            await client.post(
                f"/api/v1/contexts/{_WORKSPACE}/task-permissions/revoke",
                json={"entry": _HOST.model_dump(mode="json")},
                headers={"Idempotency-Key": "unauth-1"},
            )
        ).status_code == 403

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Missing Idempotency-Key is rejected.
        missing_key = await client.post(
            f"/api/v1/contexts/{_WORKSPACE}/task-permissions/revoke",
            json={"entry": _HOST.model_dump(mode="json")},
        )
        assert missing_key.status_code == 422

        # Revoking one entry leaves the other, and its replay is idempotent.
        first = await client.post(
            f"/api/v1/contexts/{_WORKSPACE}/task-permissions/revoke",
            json={"entry": _HOST.model_dump(mode="json")},
            headers={"Idempotency-Key": "revoke-host"},
        )
        assert first.status_code == 200, first.text
        assert first.json()["revoked"] is True
        assert runtime.workspace_grants(_WORKSPACE) == (_FILE,)

        replay = await client.post(
            f"/api/v1/contexts/{_WORKSPACE}/task-permissions/revoke",
            json={"entry": _HOST.model_dump(mode="json")},
            headers={"Idempotency-Key": "revoke-host"},
        )
        assert replay.status_code == 200
        assert replay.json() == first.json()

        conflict = await client.post(
            f"/api/v1/contexts/{_WORKSPACE}/task-permissions/revoke",
            json={"entry": _FILE.model_dump(mode="json")},
            headers={"Idempotency-Key": "revoke-host"},
        )
        assert conflict.status_code == 409

        # Revoking an entry that is already gone succeeds without a change.
        already_gone = await client.post(
            f"/api/v1/contexts/{_WORKSPACE}/task-permissions/revoke",
            json={"entry": _HOST.model_dump(mode="json")},
            headers={"Idempotency-Key": "revoke-host-again"},
        )
        assert already_gone.status_code == 200
        assert already_gone.json()["revoked"] is False

        # Two callers revoking concurrently do no harm.
        results: list[httpx.Response] = []

        async def call_revoke(key: str) -> None:
            response = await client.post(
                f"/ui-api/v1/contexts/{_WORKSPACE}/task-permissions/revoke",
                json={"entry": _FILE.model_dump(mode="json")},
                headers={"Idempotency-Key": key},
            )
            results.append(response)

        async with anyio.create_task_group() as tg:
            tg.start_soon(call_revoke, "concurrent-1")
            tg.start_soon(call_revoke, "concurrent-2")

        assert [r.status_code for r in results] == [200, 200]
        assert sorted(r.json()["revoked"] for r in results) == [False, True]

        # Revoking on a closed Context is refused.
        closed = await client.post(
            f"/api/v1/contexts/{_CLOSED}/task-permissions/revoke",
            json={"entry": _FILE.model_dump(mode="json")},
            headers={"Idempotency-Key": "revoke-closed"},
        )
        assert closed.status_code == 409

        # Workspace now has no entries; helper's own entry is untouched.
        after = await client.get("/api/v1/task-permissions")
        assert after.status_code == 200
        assert [g["context_id"] for g in after.json()["contexts"]] == [str(_HELPER)]


async def test_public_sdk_lists_and_revokes_task_permissions() -> None:
    runtime = _seed_contexts()
    app = _app(runtime)

    async with Client.connect(
        "http://testserver",
        transport=httpx.ASGITransport(app=app),
    ) as client:
        listed = await client.contexts.list_task_permissions()
        assert isinstance(listed, Success)
        view = listed.unwrap()
        assert [group.context_id for group in view.contexts] == [
            str(_WORKSPACE),
            str(_HELPER),
        ]

        revoked = await client.contexts.revoke_task_permission(
            SdkContextId(str(_WORKSPACE)),
            RevokeTaskPermissionRequest(
                entry=SdkAlwaysAllowEntry(
                    kind=SdkEscalationKind.NETWORK,
                    target="api.example.test",
                    extent=SdkGrantExtent.CONTAINING,
                )
            ),
            idempotency_key=IdempotencyKey("sdk-revoke-1"),
        )
        assert isinstance(revoked, Success)
        assert revoked.unwrap().revoked is True


async def test_revoke_fails_when_committed_fact_cannot_be_read_back() -> None:
    personal = held_context(_PERSONAL)
    workspace = held_context(_WORKSPACE, parent_context_id=_PERSONAL)
    workspace.write(
        lambda tx: tx.put(
            tx.context.model_copy(update={"title": "Research"}),
            ContextWorkspaceGrants(entries=(_HOST,)),
        )
    )
    runtime = _TaskPermissionRuntime(personal, workspace, hide_messages=True)
    app = _app(runtime)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.post(
            f"/api/v1/contexts/{_WORKSPACE}/task-permissions/revoke",
            json={"entry": _HOST.model_dump(mode="json")},
            headers={"Idempotency-Key": "revoke-unreadable-fact"},
        )

    assert response.status_code == 500, response.text
    assert runtime.workspace_grants(_WORKSPACE) == ()


async def test_listing_bounds_concurrency_and_isolates_non_answering_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    personal = held_context(_PERSONAL)
    workspaces: list[HeldContext] = []
    for index in range(200):
        workspace_id = ContextId(f"workspace-{index:03d}")
        workspace = held_context(workspace_id, parent_context_id=_PERSONAL)
        workspace.write(
            lambda tx, idx=index: tx.put(
                tx.context.model_copy(update={"title": f"Workspace {idx:03d}"}),
                ContextWorkspaceGrants(
                    entries=(_HOST,), granted_at=(OccurredAt(1000.0 + idx),)
                ),
            )
        )
        workspaces.append(workspace)

    hung_id = ContextId("workspace-000")
    hung_started = anyio.Event()
    all_others_finished = anyio.Event()
    others_finished_while_hung_active = False
    completed_before_timeout = 0
    in_flight = 0
    peak_in_flight = 0
    max_concurrency = 8
    budgets: dict[int, anyio.CancelScope] = {}
    fail_after = anyio.fail_after

    @contextmanager
    def budgeted(seconds: float) -> Iterator[anyio.CancelScope]:
        with fail_after(seconds) as budget:
            budgets[anyio.get_current_task().id] = budget
            yield budget

    monkeypatch.setattr(anyio, "fail_after", budgeted)

    class _ConcurrentRuntime(_TaskPermissionRuntime):
        async def read[AnswerT](
            self,
            call: BoundaryCallContext,
            context_id: ContextId,
            question: Callable[[ContextRows], AnswerT],
        ) -> AnswerT:
            nonlocal completed_before_timeout, in_flight, peak_in_flight
            nonlocal others_finished_while_hung_active
            in_flight += 1
            peak_in_flight = max(peak_in_flight, in_flight)
            try:
                if context_id == hung_id:
                    hung_started.set()
                    try:
                        # Its budget runs out once every other read has ended.
                        await all_others_finished.wait()
                        budget = budgets[anyio.get_current_task().id]
                        budget.deadline = anyio.current_time()
                        await anyio.Event().wait()
                    finally:
                        others_finished_while_hung_active = all_others_finished.is_set()
                await anyio.lowlevel.checkpoint()
                result = await super().read(call, context_id, question)
                if context_id != _PERSONAL:
                    completed_before_timeout += 1
                    if completed_before_timeout == 199:
                        all_others_finished.set()
                return result
            finally:
                in_flight -= 1

    runtime = _ConcurrentRuntime(personal, *workspaces)
    call = BoundaryCallContext(
        request_id=RequestId("task-permissions-concurrency"),
        principal_id=PrincipalId("local:operator"),
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.PUBLIC,
        trace_context=BoundaryTraceContext(),
    )
    listing = await read_task_permissions(
        cast("TaskPermissionsRuntime", runtime),
        call,
        max_concurrency=max_concurrency,
        read_timeout_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )

    assert hung_started.is_set()
    assert all_others_finished.is_set()
    assert others_finished_while_hung_active
    assert completed_before_timeout == 199
    assert 1 < peak_in_flight <= max_concurrency
    assert len(listing.contexts) == 199
    assert [str(group.context_id) for group in listing.contexts] == [
        f"workspace-{index:03d}" for index in range(1, 200)
    ]
    assert [str(item.context_id) for item in listing.unavailable] == [str(hung_id)]


@pytest.mark.parametrize("gone", [ContextDeletedError, ContextNotFoundError])
@pytest.mark.parametrize("while_naming", [False, True], ids=["read", "title"])
async def test_a_context_deleted_during_the_listing_is_left_out(
    gone: type[ContextDeletedError | ContextNotFoundError], while_naming: bool
) -> None:
    class _Deleting(_TaskPermissionRuntime):
        async def read[AnswerT](
            self,
            call: BoundaryCallContext,
            context_id: ContextId,
            question: Callable[[ContextRows], AnswerT],
        ) -> AnswerT:
            if context_id == _HELPER:
                raise (
                    ContextRuntimeUnavailableError(_HELPER)
                    if while_naming
                    else gone(_HELPER)
                )
            return await super().read(call, context_id, question)

        async def stored_title(
            self, call: BoundaryCallContext, context_id: ContextId
        ) -> str | None:
            raise gone(context_id)

    workspace = held_context(_WORKSPACE, parent_context_id=_PERSONAL)
    workspace.write(lambda tx: tx.put(ContextWorkspaceGrants(entries=(_HOST,))))
    app = _app(
        _Deleting(
            held_context(_PERSONAL),
            workspace,
            held_context(_HELPER, parent_context_id=_WORKSPACE),
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        listed = await client.get("/api/v1/task-permissions")
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert [group["context_id"] for group in body["contexts"]] == [str(_WORKSPACE)]
    assert body["unavailable"] == []
