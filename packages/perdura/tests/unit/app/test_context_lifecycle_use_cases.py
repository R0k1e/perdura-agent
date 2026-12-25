"""Operator closure preserves authorization, receipt identity and real completion."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from helpers.context_execution import responsible_descriptor
from helpers.context_stream_reads import TrackedSubscription
from helpers.lived_context import CONTEXT_COMMANDS, LivedContext, open_lived_context
from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.api.http.dashboard.workspace_lifecycle import router as dashboard_router
from perdura.api.http.deps import get_application_services
from perdura.api.http.public.workspace_lifecycle import router as public_router
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
    TimeoutBoundaryError,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_lifecycle_use_cases import ContextLifecycleUseCases
from perdura.app.context_run_closing import cascade_close_command_id
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.context.lifecycle_commands import (
    FINALIZE_CONTEXT_CLOSE,
    REQUEST_CONTEXT_CLOSE,
    FinalizeContextClose,
    RequestContextClose,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.rows import context_record
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RequestId,
    RuntimeComponentId,
)
from returns.result import Failure, Success

PERSONAL = ContextId("personal")
OWNER = ContextId("research")


pytestmark = pytest.mark.anyio


def call(
    *,
    plane: BoundarySourcePlane = BoundarySourcePlane.DASHBOARD,
    principal: str | None = "local:operator",
) -> MutationCallContext:
    return MutationCallContext(
        call=BoundaryCallContext(
            request_id=RequestId("close-test"),
            principal_id=principal,
            capabilities=frozenset(),
            source_plane=plane,
            trace_context=BoundaryTraceContext(),
        ),
        idempotency_key=IdempotencyKey("close-test"),
    )


class Runtime:
    """The use cases' ports on real Context stores, opened when first asked."""

    def __init__(self, path: Path, *, finalize_on_hint: bool = False):
        self.path = path
        self.parents: dict[ContextId, tuple[ContextId, AgentRole]] = {
            OWNER: (PERSONAL, AgentRole.WORKSPACE)
        }
        self.contexts: dict[ContextId, LivedContext] = {}
        # Every Command that committed once, by its identity.
        self.receipts: dict[CommandId, AppendReceipt] = {}
        self.coordinator = ContextAdmissionCoordinator()
        self.hub = LogAdvanceHub(location="test.context.close")
        self.subscriptions: list[TrackedSubscription] = []
        self.events: list[str] = []
        self.planes: list[BoundarySourcePlane] = []
        self.finalize_on_hint = finalize_on_hint

    def add(self, child: ContextId, layer: AgentRole) -> None:
        self.parents[child] = (OWNER, layer)

    async def context(self, context_id: ContextId) -> LivedContext:
        if context_id not in self.parents:
            raise LookupError("Unknown Context")
        if context_id not in self.contexts:
            parent, layer = self.parents[context_id]
            self.contexts[context_id] = await open_lived_context(
                self.path / f"{context_id}.db",
                context_id=context_id,
                parent=parent,
                layer=layer,
            )
        return self.contexts[context_id]

    async def record(self, context_id: ContextId) -> ContextRecord:
        return await (await self.context(context_id)).read(context_record)

    async def close(self) -> None:
        for context in self.contexts.values():
            await context.close()
        await self.hub.aclose()

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        async with self.coordinator.hold():
            self.events.append("hold")
            yield
        self.events.append("hold-exit")

    async def lineage_for_held(self, state: ContextNow) -> ContextLineage:
        nodes = [state.record]
        current = state.record.parent_context_id
        while current is not None:
            if current == PERSONAL:
                nodes.insert(0, _personal())
                break
            parent = await self.record(current)
            nodes.insert(0, parent)
            current = parent.parent_context_id
        return ContextLineage(nodes=tuple(nodes))

    async def now(
        self, call_context: BoundaryCallContext, context_id: ContextId
    ) -> ContextNow:
        self.planes.append(call_context.source_plane)
        LocalOperatorContextReads.authorize_operator_call(call_context)
        return await (await self.context(context_id)).read(context_now)

    async def snapshot_directory(
        self, call_context: BoundaryCallContext
    ) -> ContextDirectory:
        await self.now(call_context, OWNER)
        personal = _personal()
        entries = [
            ContextDirectoryEntry(
                intent=ContextProvisioningIntent(
                    context_id=PERSONAL,
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    operation_id=OperationId("personal-provision"),
                    title=personal.title,
                    instructions=personal.instructions,
                    initial_declarations=personal.declarations,
                    initial_responsible=responsible_descriptor(PERSONAL),
                    parent_endpoint=None,
                ),
                provisioning_message_id=MessageId("personal-provisioned"),
                phase=ContextProvisioningPhase.READY,
                opened_message_id=MessageId("personal-opened"),
            )
        ]
        for context_id in self.parents:
            record = await self.record(context_id)
            parent = record.parent_context_id
            entries.append(
                ContextDirectoryEntry(
                    intent=ContextProvisioningIntent(
                        context_id=context_id,
                        parent_context_id=parent,
                        layer=record.layer,
                        operation_id=OperationId(f"unit-provision-{context_id}"),
                        title=record.title or context_id,
                        instructions=record.instructions,
                        initial_declarations=record.declarations,
                        initial_responsible=responsible_descriptor(context_id),
                        parent_endpoint=(
                            None if parent is None else responsible_descriptor(parent)
                        ),
                    ),
                    provisioning_message_id=MessageId(f"unit-provisioned-{context_id}"),
                    phase=ContextProvisioningPhase.READY,
                    opened_message_id=record.opened_message_id,
                )
            )
        return ContextDirectory(personal_context_id=PERSONAL, entries=tuple(entries))

    async def require_context_access_held(self, context_id: ContextId) -> None:
        self.coordinator.require_held()
        self.events.append("access")
        if (await self.record(OWNER)).lifecycle is not ContextLifecycle.OPEN:
            raise ContextAccessDenied("Context lineage is not open")

    async def read_command_receipt(
        self,
        call_context: BoundaryCallContext,
        context_id: ContextId,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None:
        await self.now(call_context, context_id)
        store = (await self.context(context_id)).store
        return await store.log.read_command_receipt(command_id)

    async def apply(self, command: Command) -> AppendReceipt:
        context_id = command.data.context_id
        store = (await self.context(context_id)).store
        committed = await store.run(
            dict(CONTEXT_COMMANDS),
            command.name,
            command.data,
            command_id=str(command.command_id),
        )
        if command.command_id not in self.receipts:
            self.receipts[command.command_id] = committed.receipt
            if context_id == OWNER:
                self.hub.publish(committed.receipt.last_position).unwrap()
        return committed.receipt

    async def submit(
        self, call_context: MutationCallContext, context_id: ContextId, command: Command
    ) -> AppendReceipt:
        await self.now(call_context.call, context_id)
        self.coordinator.require_held()
        return await self.apply(command)

    def subscribe(self, context_id: ContextId) -> TrackedSubscription:
        subscription = TrackedSubscription(self.hub.subscribe())
        self.subscriptions.append(subscription)
        return subscription

    def command_time(self) -> OccurredAt:
        return OccurredAt(10)

    async def request_close_reconciliation(self, context_id: ContextId) -> None:
        self.events.append("notify")
        if self.finalize_on_hint:
            command_id = derive_ingress_command_id(
                IdempotencyKey("finalize"), FINALIZE_CONTEXT_CLOSE
            )
            await self.apply(
                Command(
                    command_id=command_id,
                    name=FINALIZE_CONTEXT_CLOSE,
                    data=FinalizeContextClose(
                        context_id=context_id,
                        expected_revision=(await self.record(OWNER)).revision,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=OccurredAt(11),
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("test.close.completion"),
                        ),
                    ),
                )
            )


def _personal() -> ContextRecord:
    return ContextRecord(
        context_id=PERSONAL,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Personal",
        instructions="",
        opened_message_id=MessageId("personal-opened"),
    )


async def test_close_retry_reuses_its_receipt_and_retriggers_reconciliation(
    tmp_path: Path,
) -> None:
    runtime = Runtime(tmp_path)
    service = ContextLifecycleUseCases(runtime, wait_timeout_seconds=1)
    try:
        first = await service.request_close(call(), OWNER, 0)
        retry = await service.request_close(call(), OWNER, 0)
        assert isinstance(first, Success)
        assert isinstance(retry, Success)
        assert retry.unwrap().lifecycle is ContextLifecycle.CLOSING
        assert len(runtime.receipts) == 1
        assert (await runtime.record(OWNER)).revision == 1
        assert runtime.events.count("access") == 1
        assert runtime.events.count("notify") == 2
        assert runtime.events.index("hold-exit") < runtime.events.index("notify")
        mismatch = await service.request_close(call(), OWNER, 9)
        assert isinstance(mismatch, Failure)
    finally:
        await runtime.close()


async def test_wait_subscribes_and_checks_actual_closed_even_if_hint_arrived_before_wait(
    tmp_path: Path,
) -> None:
    runtime = Runtime(tmp_path, finalize_on_hint=True)
    try:
        result = await ContextLifecycleUseCases(
            runtime, wait_timeout_seconds=1
        ).request_close(call(), OWNER, 0, wait_for_closed=True)
        assert isinstance(result, Success)
        assert result.unwrap().lifecycle is ContextLifecycle.CLOSED
        assert len(runtime.subscriptions) == 1
        assert runtime.subscriptions[0].closed
    finally:
        await runtime.close()


async def test_wait_timeout_does_not_report_closing_as_closed_and_releases_subscription(
    tmp_path: Path,
) -> None:
    runtime = Runtime(tmp_path)
    try:
        result = await ContextLifecycleUseCases(
            runtime, wait_timeout_seconds=0.001
        ).request_close(call(), OWNER, 0, wait_for_closed=True)
        assert isinstance(result, Failure)
        assert isinstance(result.failure(), TimeoutBoundaryError)
        assert (await runtime.record(OWNER)).lifecycle is ContextLifecycle.CLOSING
        assert runtime.subscriptions[0].closed
    finally:
        await runtime.close()


@pytest.mark.parametrize(
    "plane,principal",
    (
        (BoundarySourcePlane.BRIDGE, "agent"),
        (BoundarySourcePlane.INGRESS, "provider"),
        (BoundarySourcePlane.PUBLIC, None),
    ),
)
@pytest.mark.parametrize("operation", ("close", "reopen"))
async def test_lifecycle_never_infers_operator_authority_from_an_owner(
    tmp_path: Path, plane: BoundarySourcePlane, principal: str | None, operation: str
) -> None:
    runtime = Runtime(tmp_path)
    try:
        service = ContextLifecycleUseCases(runtime, wait_timeout_seconds=1)
        methods = {
            "close": service.request_close,
            "reopen": service.reopen,
        }
        result = await methods[operation](
            call(plane=plane, principal=principal), OWNER, 0
        )
        assert isinstance(result, Failure)
        assert (await runtime.record(OWNER)).lifecycle is ContextLifecycle.OPEN
        assert runtime.receipts == {}
    finally:
        await runtime.close()


@pytest.mark.parametrize(
    "plane,prefix,router",
    (
        (BoundarySourcePlane.PUBLIC, "/api/v1", public_router),
        (BoundarySourcePlane.DASHBOARD, "/ui-api/v1", dashboard_router),
    ),
)
def test_http_lifecycle_requires_idempotency_and_keeps_native_closing_state(
    tmp_path: Path, plane, prefix, router
) -> None:
    runtime = Runtime(tmp_path)

    class Services:
        context_lifecycle = ContextLifecycleUseCases(runtime, wait_timeout_seconds=1)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.principal_id = "local:operator"
        request.state.capabilities = frozenset()
        return await call_next(request)

    with TestClient(app, headers={"X-Request-ID": "lifecycle-http"}) as client:
        missing = client.post(
            f"{prefix}/workspaces/{OWNER}:archive", json={"expected_revision": 0}
        )
        assert missing.status_code == 422
        first = client.post(
            f"{prefix}/workspaces/{OWNER}:archive",
            json={"expected_revision": 0},
            headers={"Idempotency-Key": "archive"},
        )
        assert first.status_code == 200, first.text
        result = first.json()
        assert (result["workspace_id"], result["revision"], result["lifecycle"]) == (
            OWNER,
            1,
            "closing",
        )
        replay = client.post(
            f"{prefix}/workspaces/{OWNER}:archive",
            json={"expected_revision": 0},
            headers={"Idempotency-Key": "archive"},
        )
        assert replay.json() == result
        read = client.get(f"{prefix}/workspaces/{OWNER}/lifecycle")
        assert read.status_code == 200
        assert read.json() == result
        assert len(runtime.receipts) == 1
        assert set(runtime.planes) == {plane}
        client.portal.call(runtime.close)


async def test_existing_close_can_be_waited_without_reissuing_its_mutation(
    tmp_path: Path,
) -> None:
    runtime = Runtime(tmp_path)
    try:
        service = ContextLifecycleUseCases(runtime, wait_timeout_seconds=1)
        (await service.request_close(call(), OWNER, 0)).unwrap()
        runtime.finalize_on_hint = True
        result = await service.read(call().call, OWNER, wait_for_closed=True)
        assert result.unwrap().lifecycle is ContextLifecycle.CLOSED
        assert len(runtime.receipts) == 2
        assert runtime.events.count("access") == 1
        assert runtime.subscriptions[0].closed
    finally:
        await runtime.close()


@pytest.mark.parametrize(
    "prefix,router", (("/api/v1", public_router), ("/ui-api/v1", dashboard_router))
)
@pytest.mark.parametrize("action,expected", (("restore", "open"),))
def test_closed_workspace_operator_transition_is_a_versioned_native_http_command(
    tmp_path: Path, prefix, router, action, expected
) -> None:
    runtime = Runtime(tmp_path, finalize_on_hint=True)

    class Services:
        context_lifecycle = ContextLifecycleUseCases(runtime, wait_timeout_seconds=1)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.principal_id = "local:operator"
        request.state.capabilities = frozenset()
        return await call_next(request)

    with TestClient(app, headers={"X-Request-ID": "lifecycle-transition"}) as client:
        closed = client.post(
            f"{prefix}/workspaces/{OWNER}:archive?wait_for_archived=true",
            json={"expected_revision": 0},
            headers={"Idempotency-Key": "archive"},
        )
        assert closed.status_code == 200, closed.text
        assert closed.json()["lifecycle"] == "closed"
        path = f"{prefix}/workspaces/{OWNER}:{action}"
        missing = client.post(path, json={"expected_revision": 2})
        assert missing.status_code == 422
        headers = {"Idempotency-Key": action}
        transitioned = client.post(path, json={"expected_revision": 2}, headers=headers)
        assert transitioned.status_code == 200, transitioned.text
        assert transitioned.json()["lifecycle"] == expected
        assert transitioned.json()["revision"] == 3
        replay = client.post(path, json={"expected_revision": 2}, headers=headers)
        assert replay.json() == transitioned.json()
        changed = client.post(path, json={"expected_revision": 3}, headers=headers)
        assert changed.status_code == 409
        assert len(runtime.receipts) == 3
        client.portal.call(runtime.close)


async def test_archive_refuses_a_nested_agent(tmp_path: Path) -> None:
    runtime = Runtime(tmp_path)
    child = ContextId("agent")
    runtime.add(child, AgentRole.CHILD)
    service = ContextLifecycleUseCases(runtime, wait_timeout_seconds=1)
    try:
        result = await service.archive(call(), child, 0)
        assert isinstance(result, Failure)
        assert (await runtime.record(child)).lifecycle is ContextLifecycle.OPEN
    finally:
        await runtime.close()


async def test_restore_reopens_cascade_closed_child_and_keeps_independent_close(
    tmp_path: Path,
) -> None:
    runtime = Runtime(tmp_path, finalize_on_hint=True)
    cascade_child = ContextId("cascade-agent")
    independent = ContextId("independent-agent")
    for child in (cascade_child, independent):
        runtime.add(child, AgentRole.WORKSPACE)
    service = ContextLifecycleUseCases(runtime, wait_timeout_seconds=1)
    try:
        independent_close = derive_ingress_command_id(
            IdempotencyKey("independent-close"), REQUEST_CONTEXT_CLOSE
        )
        await runtime.apply(
            Command(
                command_id=independent_close,
                name=REQUEST_CONTEXT_CLOSE,
                data=RequestContextClose(
                    context_id=independent,
                    expected_revision=0,
                    message_id=derive_message_id(independent_close, 0),
                    occurred_at=OccurredAt(10),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("context.lifecycle.operator"),
                    ),
                ),
            )
        )
        await runtime.apply(
            Command(
                command_id=derive_ingress_command_id(
                    IdempotencyKey("independent-finalize"), FINALIZE_CONTEXT_CLOSE
                ),
                name=FINALIZE_CONTEXT_CLOSE,
                data=FinalizeContextClose(
                    context_id=independent,
                    expected_revision=1,
                    message_id=MessageId("independent-closed"),
                    occurred_at=OccurredAt(11),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("test.close.completion"),
                    ),
                ),
            )
        )
        archived = await service.archive(call(), OWNER, 0, wait_for_archived=True)
        assert archived.unwrap().lifecycle is ContextLifecycle.CLOSED
        closing_revision = archived.unwrap().revision - 1
        assert closing_revision == 1
        cascade_id = cascade_close_command_id(OWNER, closing_revision, cascade_child)
        await runtime.apply(
            Command(
                command_id=cascade_id,
                name=REQUEST_CONTEXT_CLOSE,
                data=RequestContextClose(
                    context_id=cascade_child,
                    expected_revision=0,
                    message_id=derive_message_id(cascade_id, 0),
                    occurred_at=OccurredAt(12),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("context.close.cascade"),
                    ),
                ),
            )
        )
        await runtime.apply(
            Command(
                command_id=derive_ingress_command_id(
                    IdempotencyKey("cascade-finalize"), FINALIZE_CONTEXT_CLOSE
                ),
                name=FINALIZE_CONTEXT_CLOSE,
                data=FinalizeContextClose(
                    context_id=cascade_child,
                    expected_revision=1,
                    message_id=MessageId("cascade-closed"),
                    occurred_at=OccurredAt(13),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("test.close.completion"),
                    ),
                ),
            )
        )
        restored = await service.restore(
            MutationCallContext(
                call=call().call,
                idempotency_key=IdempotencyKey("restore"),
            ),
            OWNER,
            (await runtime.record(OWNER)).revision,
        )
        assert restored.unwrap().lifecycle is ContextLifecycle.OPEN
        assert (await runtime.record(cascade_child)).lifecycle is ContextLifecycle.OPEN
        assert (await runtime.record(independent)).lifecycle is ContextLifecycle.CLOSED
    finally:
        await runtime.close()
