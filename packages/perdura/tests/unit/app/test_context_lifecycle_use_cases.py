"""Operator closure preserves authorization, receipt identity and real completion."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from helpers.context_execution import (
    bind_responsible,
    read_responsible,
    responsible_descriptor,
)
from helpers.context_stream_reads import TrackedSubscription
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
    lifecycle_command_definitions,
    lifecycle_message_definitions,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    CommandIdReuseDetected,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RequestId,
    RuntimeComponentId,
)
from returns.result import Failure, Success

PERSONAL = ContextId("personal")
OWNER = ContextId("research")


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
    def __init__(self, *, finalize_on_hint: bool = False):
        self.state: ContextState = bind_responsible(
            ContextState(
                record=ContextRecord(
                    context_id=OWNER,
                    parent_context_id=PERSONAL,
                    layer=AgentRole.WORKSPACE,
                    title="Research",
                    instructions="",
                    opened_message_id=MessageId("opened"),
                ),
            )
        )
        self.registry = CommandDefinitionRegistry()
        for definition in lifecycle_command_definitions():
            self.registry.register(definition)
        self.registry.close()
        self.receipts: dict[CommandId, CommandCommitReceipt] = {}
        self.coordinator = ContextAdmissionCoordinator()
        self.hub = LogAdvanceHub(location="test.context.close")
        self.subscriptions: list[TrackedSubscription] = []
        self.events: list[str] = []
        self.planes: list[BoundarySourcePlane] = []
        self.finalize_on_hint = finalize_on_hint
        self.states: dict[ContextId, ContextState] = {OWNER: self.state}

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        async with self.coordinator.hold():
            self.events.append("hold")
            yield
        self.events.append("hold-exit")

    async def lineage_for_held(self, state: ContextNow) -> ContextLineage:
        personal = ContextRecord(
            context_id=PERSONAL,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Personal",
            instructions="",
            opened_message_id=MessageId("personal-opened"),
        )
        nodes = [state.record]
        current = state.record.parent_context_id
        while current is not None:
            if current == PERSONAL:
                nodes.insert(0, personal)
                break
            parent = self.states[current]
            nodes.insert(0, parent.record)
            current = parent.record.parent_context_id
        return ContextLineage(nodes=tuple(nodes))

    async def snapshot(
        self, call_context: BoundaryCallContext, context_id: ContextId
    ) -> ContextNow:
        self.planes.append(call_context.source_plane)
        LocalOperatorContextReads.authorize_operator_call(call_context)
        state = self.states.get(context_id)
        if state is None:
            raise LookupError("Unknown Context")
        return ContextNow(position=state.log_position, record=state.record)

    async def snapshot_directory(
        self, call_context: BoundaryCallContext
    ) -> ContextDirectory:
        await self.snapshot(call_context, OWNER)
        personal = ContextRecord(
            context_id=PERSONAL,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Personal",
            instructions="",
            opened_message_id=MessageId("personal-opened"),
        )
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
        for context_id, state in self.states.items():
            parent = state.record.parent_context_id
            entries.append(
                ContextDirectoryEntry(
                    intent=ContextProvisioningIntent(
                        context_id=context_id,
                        parent_context_id=parent,
                        layer=state.record.layer,
                        operation_id=OperationId(f"unit-provision-{context_id}"),
                        title=state.record.title,
                        instructions=state.record.instructions,
                        initial_declarations=state.record.declarations,
                        initial_responsible=read_responsible(state),
                        parent_endpoint=(
                            None if parent is None else responsible_descriptor(parent)
                        ),
                    ),
                    provisioning_message_id=MessageId(f"unit-provisioned-{context_id}"),
                    phase=ContextProvisioningPhase.READY,
                    opened_message_id=state.record.opened_message_id,
                )
            )
        return ContextDirectory(personal_context_id=PERSONAL, entries=tuple(entries))

    async def require_context_access_held(self, context_id: ContextId) -> None:
        self.coordinator.require_held()
        self.events.append("access")
        if self.state.record.lifecycle is not ContextLifecycle.OPEN:
            raise ContextAccessDenied("Context lineage is not open")

    async def read_command_receipt(
        self,
        call_context: BoundaryCallContext,
        context_id: ContextId,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None:
        await self.snapshot(call_context, context_id)
        return self.receipts.get(command_id)

    def apply(self, command: Command) -> AppendReceipt:
        fingerprint = self.registry.fingerprint(command)
        stored = self.receipts.get(command.command_id)
        if stored is not None:
            if fingerprint != stored.command_fingerprint:
                raise CommandIdReuseDetected(
                    command_id=command.command_id,
                    command_name=command.name,
                    stored_fingerprint=stored.command_fingerprint,
                    requested_fingerprint=fingerprint,
                )
            return stored.receipt
        owner = command.data.context_id
        current = self.states[owner]
        facts = self.registry.decide(command, current)
        for fact in facts:
            definition = next(
                item
                for item in lifecycle_message_definitions()
                if item.name == fact.meta.name
            )
            updated = definition.reducer(current, fact)
            if not isinstance(updated, ContextState):
                raise TypeError("Context lifecycle changed its owner type")
            current = updated
        first = LogPosition(current.log_position + 1)
        last = LogPosition(first + len(facts) - 1)
        current = current.model_copy(update={"log_position": last})
        self.states[owner] = current
        if owner == OWNER:
            self.state = current
        receipt = AppendReceipt(
            first_position=first,
            last_position=last,
            message_ids=tuple(fact.meta.id for fact in facts),
        )
        self.receipts[command.command_id] = CommandCommitReceipt(
            command_fingerprint=fingerprint, receipt=receipt
        )
        self.hub.publish(last).unwrap()
        return receipt

    async def submit(
        self, call_context: MutationCallContext, context_id: ContextId, command: Command
    ) -> AppendReceipt:
        await self.snapshot(call_context.call, context_id)
        self.coordinator.require_held()
        return self.apply(command)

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
            self.apply(
                Command(
                    command_id=command_id,
                    name=FINALIZE_CONTEXT_CLOSE,
                    data=FinalizeContextClose(
                        context_id=context_id,
                        expected_revision=self.state.record.revision,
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


async def test_close_retry_reuses_its_receipt_and_retriggers_reconciliation() -> None:
    runtime = Runtime()
    service = ContextLifecycleUseCases(runtime, wait_timeout_seconds=1)
    try:
        first = await service.request_close(call(), OWNER, 0)
        retry = await service.request_close(call(), OWNER, 0)
        assert isinstance(first, Success)
        assert isinstance(retry, Success)
        assert retry.unwrap().lifecycle is ContextLifecycle.CLOSING
        assert len(runtime.receipts) == 1
        assert runtime.state.record.revision == 1
        assert runtime.events.count("access") == 1
        assert runtime.events.count("notify") == 2
        assert runtime.events.index("hold-exit") < runtime.events.index("notify")
        mismatch = await service.request_close(call(), OWNER, 9)
        assert isinstance(mismatch, Failure)
    finally:
        await runtime.hub.aclose()


async def test_wait_subscribes_and_checks_actual_closed_even_if_hint_arrived_before_wait() -> (
    None
):
    runtime = Runtime(finalize_on_hint=True)
    try:
        result = await ContextLifecycleUseCases(
            runtime, wait_timeout_seconds=1
        ).request_close(call(), OWNER, 0, wait_for_closed=True)
        assert isinstance(result, Success)
        assert result.unwrap().lifecycle is ContextLifecycle.CLOSED
        assert len(runtime.subscriptions) == 1
        assert runtime.subscriptions[0].closed
    finally:
        await runtime.hub.aclose()


async def test_wait_timeout_does_not_report_closing_as_closed_and_releases_subscription() -> (
    None
):
    runtime = Runtime()
    try:
        result = await ContextLifecycleUseCases(
            runtime, wait_timeout_seconds=0.001
        ).request_close(call(), OWNER, 0, wait_for_closed=True)
        assert isinstance(result, Failure)
        assert isinstance(result.failure(), TimeoutBoundaryError)
        assert runtime.state.record.lifecycle is ContextLifecycle.CLOSING
        assert runtime.subscriptions[0].closed
    finally:
        await runtime.hub.aclose()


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
    plane: BoundarySourcePlane, principal: str | None, operation: str
) -> None:
    runtime = Runtime()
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
        assert runtime.state.record.lifecycle is ContextLifecycle.OPEN
        assert runtime.receipts == {}
    finally:
        await runtime.hub.aclose()


@pytest.mark.parametrize(
    "plane,prefix,router",
    (
        (BoundarySourcePlane.PUBLIC, "/api/v1", public_router),
        (BoundarySourcePlane.DASHBOARD, "/ui-api/v1", dashboard_router),
    ),
)
def test_http_lifecycle_requires_idempotency_and_keeps_native_closing_state(
    plane, prefix, router
) -> None:
    runtime = Runtime()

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


async def test_existing_close_can_be_waited_without_reissuing_its_mutation() -> None:
    runtime = Runtime()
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
        await runtime.hub.aclose()


@pytest.mark.parametrize(
    "prefix,router", (("/api/v1", public_router), ("/ui-api/v1", dashboard_router))
)
@pytest.mark.parametrize("action,expected", (("restore", "open"),))
def test_closed_workspace_operator_transition_is_a_versioned_native_http_command(
    prefix, router, action, expected
) -> None:
    runtime = Runtime(finalize_on_hint=True)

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


async def test_archive_refuses_a_nested_agent() -> None:
    runtime = Runtime()
    child = ContextId("agent")
    runtime.states[child] = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=child,
                parent_context_id=OWNER,
                layer=AgentRole.CHILD,
                title="Agent",
                instructions="",
                opened_message_id=MessageId("child-opened"),
            ),
        )
    )
    service = ContextLifecycleUseCases(runtime, wait_timeout_seconds=1)
    try:
        result = await service.archive(call(), child, 0)
        assert isinstance(result, Failure)
        assert runtime.states[child].record.lifecycle is ContextLifecycle.OPEN
    finally:
        await runtime.hub.aclose()


async def test_restore_reopens_cascade_closed_child_and_keeps_independent_close() -> (
    None
):
    runtime = Runtime(finalize_on_hint=True)
    cascade_child = ContextId("cascade-agent")
    independent = ContextId("independent-agent")
    for child, title in ((cascade_child, "Cascade"), (independent, "Independent")):
        runtime.states[child] = bind_responsible(
            ContextState(
                record=ContextRecord(
                    context_id=child,
                    parent_context_id=OWNER,
                    layer=AgentRole.WORKSPACE,
                    title=title,
                    instructions="",
                    opened_message_id=MessageId(f"{child}-opened"),
                ),
            )
        )
    service = ContextLifecycleUseCases(runtime, wait_timeout_seconds=1)
    try:
        independent_close = derive_ingress_command_id(
            IdempotencyKey("independent-close"), REQUEST_CONTEXT_CLOSE
        )
        runtime.apply(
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
        runtime.apply(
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
        runtime.apply(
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
        runtime.apply(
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
            runtime.states[OWNER].record.revision,
        )
        assert restored.unwrap().lifecycle is ContextLifecycle.OPEN
        assert runtime.states[cascade_child].record.lifecycle is ContextLifecycle.OPEN
        assert runtime.states[independent].record.lifecycle is ContextLifecycle.CLOSED
    finally:
        await runtime.hub.aclose()
