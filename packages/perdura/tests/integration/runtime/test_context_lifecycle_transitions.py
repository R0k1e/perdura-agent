"""Versioned lifecycle ingress retains exact Actor history and ancestor authority."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import anyio
import pytest
from fastapi import APIRouter, FastAPI, Request
from helpers.config_service import build_test_config_service
from helpers.context_execution import responsible_descriptor, stored_responsible
from helpers.context_view import view_context
from helpers.dashboard_queries import dashboard_queries
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.workspace_folders import workspace_folder_policy
from httpx import ASGITransport, AsyncClient
from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.resource import MediaType
from perdura.abi.tool.availability import AgentRole
from perdura.api.http.dashboard.context_lifecycle import router as dashboard_router
from perdura.api.http.dashboard.context_plugins import router as plugins_router
from perdura.api.http.dashboard.context_settings import router as settings_router
from perdura.api.http.dashboard.workspace_lifecycle import (
    router as dashboard_workspace_router,
)
from perdura.api.http.deps import get_application_services
from perdura.api.http.public.context_lifecycle import router as public_router
from perdura.api.http.public.workspace_lifecycle import (
    router as public_workspace_router,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.context_lifecycle_use_cases import ContextLifecycleUseCases
from perdura.app.context_plugin_use_cases import ContextPluginUseCases
from perdura.app.context_result_queries import ContextResultQueries
from perdura.app.context_settings_use_cases import ContextSettingsUseCases
from perdura.app.context_use_cases import ContextUseCases
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.context_files import LocalContextFileRuntime
from perdura.kernel.context.lifecycle_commands import (
    FINALIZE_CONTEXT_CLOSE,
    FinalizeContextClose,
)
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_message_id,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    OperationId,
    PrincipalId,
    RequestId,
    RuntimeComponentId,
)
from perdura.sdk import (
    Client,
    ContextMetadataPatchRequest,
    PublicWorkspaceArchiveRequest,
    PublicWorkspaceRestoreRequest,
    RemoteProblemKind,
)
from perdura.sdk import (
    ContextId as SdkContextId,
)
from perdura.sdk import (
    ContextLifecycle as SdkContextLifecycle,
)
from perdura.sdk import (
    IdempotencyKey as SdkIdempotencyKey,
)
from perdura.sdk.errors import RemoteProblem
from returns.result import Failure, Success

pytestmark = [
    pytest.mark.contract_family("runtime.context"),
    # This composition exercises the actual API and Actors without a Host or Step.
    pytest.mark.no_dashboard_release_input,
]


@dataclass(frozen=True)
class LifecycleServices:
    context_lifecycle: ContextLifecycleUseCases


@dataclass(frozen=True)
class DeclarationServices(LifecycleServices):
    context_settings: ContextSettingsUseCases
    context_plugins: ContextPluginUseCases


@dataclass(frozen=True)
class SdkLifecycleServices(LifecycleServices):
    contexts: ContextUseCases


async def finalize_empty_owner(
    opened: NativeExternalRuns, context_id: ContextId
) -> None:
    state = await view_context(opened.contexts, context_id)
    command_id = CommandId(f"finalize:{context_id}:{state.record.revision}")
    await opened.commands.submit(
        context_id,
        Command(
            command_id=command_id,
            name=FINALIZE_CONTEXT_CLOSE,
            data=FinalizeContextClose(
                context_id=context_id,
                expected_revision=state.record.revision,
                message_id=derive_message_id(command_id, 0),
                occurred_at=opened.instance.command_time(),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("test.empty-owner.lifecycle"),
                ),
            ),
        ),
        deadline=create_local_deadline(5),
    )


def _mutation(key: str) -> MutationCallContext:
    return MutationCallContext(
        call=BoundaryCallContext(
            request_id=RequestId(key),
            principal_id=PrincipalId("local:operator"),
            capabilities=frozenset(),
            source_plane=BoundarySourcePlane.PUBLIC,
            trace_context=BoundaryTraceContext(),
        ),
        idempotency_key=IdempotencyKey(key),
    )


async def kernel_close(
    opened: NativeExternalRuns, context_id: ContextId, revision: int, key: str
) -> None:
    runtime = opened.bootstrap.runtime
    if not isinstance(runtime, LocalContextFileRuntime):
        raise TypeError("Kernel close requires the actual operator runtime")
    closed = await ContextLifecycleUseCases(
        runtime, wait_timeout_seconds=1
    ).request_close(_mutation(key), context_id, revision)
    assert isinstance(closed, Success), closed


async def kernel_reopen(
    opened: NativeExternalRuns, context_id: ContextId, revision: int, key: str
) -> None:
    runtime = opened.bootstrap.runtime
    if not isinstance(runtime, LocalContextFileRuntime):
        raise TypeError("Kernel reopen requires the actual operator runtime")
    reopened = await ContextLifecycleUseCases(runtime, wait_timeout_seconds=1).reopen(
        _mutation(key), context_id, revision
    )
    assert isinstance(reopened, Success), reopened


def lifecycle_app(
    opened: NativeExternalRuns,
    router: APIRouter,
    *,
    services: LifecycleServices | None = None,
) -> FastAPI:
    runtime = opened.bootstrap.runtime
    if not isinstance(runtime, LocalContextFileRuntime):
        raise TypeError(
            "Lifecycle traversal requires the actual operator runtime adapter"
        )
    service = ContextLifecycleUseCases(runtime, wait_timeout_seconds=1)
    selected_services = services or LifecycleServices(service)
    app = FastAPI()
    app.include_router(router)
    app.include_router(public_workspace_router)
    app.include_router(dashboard_workspace_router)
    if isinstance(selected_services, DeclarationServices):
        app.include_router(settings_router)
        app.include_router(plugins_router)
    app.dependency_overrides[get_application_services] = lambda: selected_services

    @app.middleware("http")
    async def operator(request: Request, call_next):
        request.state.principal_id = "local:operator"
        request.state.capabilities = frozenset()
        return await call_next(request)

    return app


@asynccontextmanager
async def lifecycle_client(
    opened: NativeExternalRuns,
    router: APIRouter,
    *,
    services: LifecycleServices | None = None,
) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=lifecycle_app(opened, router, services=services)),
        base_url="http://backend",
        headers={"X-Request-ID": "lifecycle-owner"},
    ) as client:
        yield client


@pytest.mark.anyio
async def test_sdk_context_capability_traverses_actual_http_actors_and_sqlite(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        personal = ContextId("personal")
        owner = ContextId("sdk-owner")
        await opened.provisioning.create(
            ContextProvisioningIntent(
                context_id=owner,
                parent_context_id=personal,
                layer=AgentRole.PERSONAL if personal is None else AgentRole.WORKSPACE,
                operation_id=OperationId("sdk-owner"),
                title="SDK owner",
                instructions="Keep the instructions",
                initial_declarations=ContextDeclarations(),
                initial_responsible=responsible_descriptor(owner),
                parent_endpoint=await stored_responsible(opened.contexts, personal),
            )
        )
        sdk_owner = SdkContextId(owner)
        runtime = opened.bootstrap.runtime
        if not isinstance(runtime, LocalContextFileRuntime):
            raise TypeError("SDK lifecycle requires the actual operator runtime")
        clock = opened.instance.command_time
        services = SdkLifecycleServices(
            ContextLifecycleUseCases(runtime, wait_timeout_seconds=0.1),
            ContextUseCases(
                dashboard_queries(
                    opened.reads,
                    clock=clock,
                    result_queries=ContextResultQueries(opened.reads, clock=clock),
                ),
                runtime=runtime,
                provisioning=opened.provisioning,
                folders=workspace_folder_policy(Path("/nonexistent-perdura-instance")),
            ),
        )
        app = lifecycle_app(opened, public_router, services=services)
        async with Client.connect(
            "http://backend", transport=ASGITransport(app=app)
        ) as client:
            initial = await view_context(opened.contexts, owner)
            reading = (await client.workspaces.lifecycle(sdk_owner)).unwrap()
            assert reading.workspace_id == owner
            assert reading.revision == initial.record.revision
            assert reading.lifecycle is SdkContextLifecycle.OPEN
            assert reading.cursor == encode_message_log_cursor(
                initial.position, context_id=owner
            )
            metadata_request = ContextMetadataPatchRequest(
                expected_revision=reading.revision, title="SDK title"
            )
            first = (
                await client.contexts.patch_metadata(
                    sdk_owner,
                    metadata_request,
                    idempotency_key=SdkIdempotencyKey("sdk-title"),
                )
            ).unwrap()
            changed = await view_context(opened.contexts, owner)
            assert first.context_id == owner
            assert first.title == changed.record.title == "SDK title"
            assert (
                first.instructions
                == changed.record.instructions
                == initial.record.instructions
            )
            assert first.revision == changed.record.revision == reading.revision + 1
            async with AsyncClient(
                base_url="http://backend", transport=ASGITransport(app=app)
            ) as raw:
                replacement = await raw.patch(
                    f"/api/v1/contexts/{owner}",
                    headers={
                        "X-Request-ID": "replace-instructions",
                        "Idempotency-Key": "replace-instructions",
                    },
                    json={
                        "expected_revision": first.revision,
                        "instructions": "SDK instructions",
                    },
                )
            assert replacement.status_code == 200, replacement.text
            assert replacement.json()["instructions"] == "SDK instructions"
            revised = await view_context(opened.contexts, owner)
            assert revised.record.instructions == "SDK instructions"
            assert revised.record.title == changed.record.title
            assert revised.record.revision == changed.record.revision + 1
            assert (
                await client.contexts.patch_metadata(
                    sdk_owner,
                    metadata_request,
                    idempotency_key=SdkIdempotencyKey("sdk-title"),
                )
            ).unwrap() == first
            stable = await view_context(opened.contexts, owner)
            stale = await client.contexts.patch_metadata(
                sdk_owner,
                metadata_request,
                idempotency_key=SdkIdempotencyKey("sdk-stale"),
            )
            assert isinstance(stale, Failure)
            assert isinstance(stale.failure(), RemoteProblem)
            assert stale.failure().code is RemoteProblemKind.CONFLICT
            conflict = await client.contexts.patch_metadata(
                sdk_owner,
                ContextMetadataPatchRequest(
                    expected_revision=metadata_request.expected_revision,
                    title="Conflicting title",
                ),
                idempotency_key=SdkIdempotencyKey("sdk-title"),
            )
            assert isinstance(conflict, Failure)
            assert isinstance(conflict.failure(), RemoteProblem)
            assert conflict.failure().code is RemoteProblemKind.IDEMPOTENCY_CONFLICT
            assert await view_context(opened.contexts, owner) == stable
            close_request = PublicWorkspaceArchiveRequest(
                expected_revision=revised.record.revision
            )
            closing = (
                await client.workspaces.archive(
                    sdk_owner,
                    close_request,
                    idempotency_key=SdkIdempotencyKey("sdk-close"),
                )
            ).unwrap()
            assert closing.lifecycle is SdkContextLifecycle.CLOSING
            closing_state = await view_context(opened.contexts, owner)
            assert closing.cursor == encode_message_log_cursor(
                closing_state.position, context_id=owner
            )
            assert (
                await client.workspaces.archive(
                    sdk_owner,
                    close_request,
                    idempotency_key=SdkIdempotencyKey("sdk-close"),
                )
            ).unwrap() == closing
            waiting = await client.workspaces.lifecycle(
                sdk_owner, wait_for_archived=True
            )
            assert isinstance(waiting, Failure)
            assert isinstance(waiting.failure(), RemoteProblem)
            assert waiting.failure().code is RemoteProblemKind.TIMEOUT
            assert await view_context(opened.contexts, owner) == closing_state
            # This fixture finalizes through an explicit canonical command; it has no Host loop.
            await finalize_empty_owner(opened, owner)
            closed = (
                await client.workspaces.lifecycle(sdk_owner, wait_for_archived=True)
            ).unwrap()
            closed_state = await view_context(opened.contexts, owner)
            assert closed.lifecycle is SdkContextLifecycle.CLOSED
            assert closed.workspace_id == owner
            assert closed.revision == closed_state.record.revision
            assert closed.cursor == encode_message_log_cursor(
                closed_state.position, context_id=owner
            )
            reopened = (
                await client.workspaces.restore(
                    sdk_owner,
                    PublicWorkspaceRestoreRequest(expected_revision=closed.revision),
                    idempotency_key=SdkIdempotencyKey("sdk-reopen"),
                )
            ).unwrap()
            assert reopened.lifecycle is SdkContextLifecycle.OPEN
            subscription = runtime.subscribe(owner)

            async def finalize_on_close() -> None:
                try:
                    await subscription.receive()
                    assert (
                        await view_context(opened.contexts, owner)
                    ).record.lifecycle is ContextLifecycle.CLOSING
                    await finalize_empty_owner(opened, owner)
                finally:
                    await subscription.aclose()

            async with anyio.create_task_group() as tasks:
                tasks.start_soon(finalize_on_close)
                waited_close = (
                    await client.workspaces.archive(
                        sdk_owner,
                        PublicWorkspaceArchiveRequest(
                            expected_revision=reopened.revision
                        ),
                        wait_for_archived=True,
                        idempotency_key=SdkIdempotencyKey("sdk-close-wait"),
                    )
                ).unwrap()
            assert waited_close.lifecycle is SdkContextLifecycle.CLOSED
            assert waited_close.lifecycle is SdkContextLifecycle.CLOSED


@pytest.mark.anyio
async def test_operator_resource_grant_patch_commits_to_its_source_context(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        context_id = opened.instance.state.contexts.personal_context_id
        if context_id is None:
            raise ValueError("Actual fixture did not provision its personal Context")
        runtime = opened.bootstrap.runtime
        if not isinstance(runtime, LocalContextFileRuntime):
            raise TypeError("Resource grant ingress requires the operator runtime")
        state = await view_context(opened.contexts, context_id)
        configuration = await opened.configurations.configuration_for(
            await opened.contexts.now(context_id)
        )
        secret_backend = SecretOperationBackend(
            LocalSecretBackend(tmp_path / "secrets.json"),
        )
        config = build_test_config_service(
            tmp_path,
            instance_dir=tmp_path,
            secret_backend=secret_backend,
            instance_state=lambda: opened.instance.state,
            plugin_registry=opened.configurations.runtime_for(configuration).registry,
        )
        services = DeclarationServices(
            ContextLifecycleUseCases(runtime, wait_timeout_seconds=1),
            ContextSettingsUseCases(
                runtime,
                config,
                settings=SettingsUseCases(secret_backend, config),
                approval_grants=HostApprovalGrants(),
            ),
            opened.bootstrap.context_plugins,
        )
        grant = {
            "resource": "export",
            "audience": "context",
            "grantee_context_id": "research",
            "export_id": "report",
            "access": "read_only",
            "extent": "node",
        }
        async with lifecycle_client(opened, public_router, services=services) as client:
            patched = await client.patch(
                f"/ui-api/v1/contexts/{context_id}/resource-grants",
                headers={"Idempotency-Key": "share-report-export"},
                json={
                    "expected_revision": state.record.revision,
                    "resource_grants": [grant],
                },
            )
            assert patched.status_code == 200, patched.text
            assert patched.json()["read_only"] is False
            assert patched.json()["resource_grants"] == [grant]

            read_back = await client.get(
                f"/ui-api/v1/contexts/{context_id}/resource-grants"
            )
            assert read_back.status_code == 200, read_back.text
            assert read_back.json()["resource_grants"] == [grant]

        committed = await view_context(opened.contexts, context_id)
        assert (
            committed.record.declarations.resource_grants[0].model_dump(mode="json")
            == grant
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "prefix,router", (("/api/v1", public_router), ("/ui-api/v1", dashboard_router))
)
async def test_close_and_reopen_preserve_context_resources_and_history(
    tmp_path: Path, prefix, router
) -> None:
    child = ContextId("lifecycle-child")
    opened: NativeExternalRuns
    async with native_external_runs(tmp_path) as opened:
        parent = opened.instance.state.contexts.personal_context_id
        if parent is None:
            raise ValueError("Actual fixture did not provision its personal Context")
        await opened.provisioning.create(
            ContextProvisioningIntent(
                context_id=child,
                parent_context_id=parent,
                layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
                operation_id=OperationId("lifecycle-child-provision"),
                title="Retained child",
                instructions="Keep history",
                initial_declarations=ContextDeclarations(),
                initial_responsible=responsible_descriptor(child),
                parent_endpoint=responsible_descriptor(parent),
            )
        )
        actual_runtime = opened.bootstrap.runtime
        if not isinstance(actual_runtime, LocalContextFileRuntime):
            raise TypeError(
                "Resource preservation requires the actual operator adapter"
            )
        async with actual_runtime.hold():
            await actual_runtime.require_context_access_held(child)
            retained_resource = await actual_runtime.context_resource_service(
                child
            ).register(
                idempotency_key=IdempotencyKey("retained-artifact"),
                data=b"retained Context evidence",
                media_type=MediaType("text/plain"),
                occurred_at=opened.instance.command_time(),
            )
        async with lifecycle_client(opened, router) as client:
            initial = await view_context(opened.contexts, child)

            async def transition(
                owner: ContextId, action: str, revision: int, key: str
            ):
                return await client.post(
                    f"{prefix}/workspaces/{owner}:{action}",
                    json={"expected_revision": revision},
                    headers={"Idempotency-Key": key},
                )

            first = await transition(
                child, "archive", initial.record.revision, "child-close"
            )
            assert first.status_code == 200, first.text
            await finalize_empty_owner(opened, child)
            closed = await view_context(opened.contexts, child)
            assert closed.record.lifecycle is ContextLifecycle.CLOSED
            assert closed.conversation == initial.conversation
            parent_state = await view_context(opened.contexts, parent)
            await kernel_close(
                opened, parent, parent_state.record.revision, "parent-close"
            )
            denied = await transition(
                child, "restore", closed.record.revision, "child-reopen"
            )
            assert denied.status_code == 409, denied.text
            assert denied.json()["detail"]["detail"] == {
                "reason": "ancestor_not_open",
                "context_id": parent,
                "lifecycle": "closing",
            }
            assert (await view_context(opened.contexts, child)).record == closed.record
            await finalize_empty_owner(opened, parent)
            parent_closed = await view_context(opened.contexts, parent)
            await kernel_reopen(
                opened, parent, parent_closed.record.revision, "parent-reopen"
            )
            reopened = await transition(
                child, "restore", closed.record.revision, "child-reopen"
            )
            assert reopened.status_code == 200, reopened.text
            assert reopened.json()["lifecycle"] == "open"
            replay = await transition(
                child, "restore", closed.record.revision, "child-reopen"
            )
            assert replay.json() == reopened.json()
            current = await view_context(opened.contexts, child)
            assert current.conversation == initial.conversation
            assert (
                current.record.responsible_endpoint_id
                == initial.record.responsible_endpoint_id
            )
            assert current.record.lifecycle is ContextLifecycle.OPEN
            assert current.resources == initial.resources
            assert (
                await actual_runtime.context_resource_service(child).read(
                    retained_resource
                )
                == b"retained Context evidence"
            )
            history = await opened.contexts.read_history(
                child, after=LogPosition(0), limit=100
            )
            assert history.records
    recovered: NativeExternalRuns
    async with native_external_runs(tmp_path, recover=True) as recovered:
        restored = await view_context(recovered.contexts, child)
        assert restored == current
        recovered_runtime = recovered.bootstrap.runtime
        if not isinstance(recovered_runtime, LocalContextFileRuntime):
            raise TypeError("Resource recovery requires the actual operator adapter")
        assert (
            await recovered_runtime.context_resource_service(child).read(
                retained_resource
            )
            == b"retained Context evidence"
        )
        retained = await recovered.contexts.read_history(
            child, after=LogPosition(0), limit=100
        )
        assert retained == history


@pytest.mark.anyio
@pytest.mark.parametrize("owner", ("personal", "declaration-child"))
@pytest.mark.parametrize(
    "lifecycle",
    (ContextLifecycle.CLOSING, ContextLifecycle.CLOSED),
)
async def test_declaration_reads_project_actual_lineage_mutability_without_admitting_writes(
    tmp_path: Path, owner: str, lifecycle: ContextLifecycle
) -> None:
    async with native_external_runs(tmp_path) as opened:
        parent = ContextId("personal")
        child = ContextId("declaration-child")
        await opened.provisioning.create(
            ContextProvisioningIntent(
                context_id=child,
                parent_context_id=parent,
                layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
                operation_id=OperationId("declaration-child"),
                title="Declarations",
                instructions="",
                initial_declarations=ContextDeclarations(),
                initial_responsible=responsible_descriptor(child),
                parent_endpoint=await stored_responsible(opened.contexts, parent),
            )
        )
        runtime = opened.bootstrap.runtime
        configuration = await opened.configurations.configuration_for(
            await opened.contexts.now(child)
        )
        backend = SecretOperationBackend(
            LocalSecretBackend(tmp_path / "secrets.json"),
        )
        config = build_test_config_service(
            tmp_path,
            instance_dir=tmp_path,
            secret_backend=backend,
            instance_state=lambda: opened.instance.state,
            plugin_registry=opened.configurations.runtime_for(configuration).registry,
        )
        services = DeclarationServices(
            ContextLifecycleUseCases(runtime, wait_timeout_seconds=1),
            ContextSettingsUseCases(
                runtime,
                config,
                settings=SettingsUseCases(backend, config),
                approval_grants=HostApprovalGrants(),
            ),
            opened.bootstrap.context_plugins,
        )
        async with lifecycle_client(opened, public_router, services=services) as client:

            async def projections():
                documents = {}
                for section in (
                    "settings",
                    "permissions",
                    "plugins",
                    "resource-grants",
                ):
                    response = await client.get(
                        f"/ui-api/v1/contexts/{child}/{section}"
                    )
                    assert response.status_code == 200, response.text
                    documents[section] = response.json()
                return documents

            initial = await projections()
            assert all(
                not document.get("read_only", False) for document in initial.values()
            )
            closed_owner = ContextId(owner)
            state = await view_context(opened.contexts, closed_owner)
            if owner == "personal":
                await kernel_close(
                    opened,
                    closed_owner,
                    state.record.revision,
                    "close-declaration-owner",
                )
            else:
                response = await client.post(
                    f"/api/v1/workspaces/{owner}:archive",
                    headers={"Idempotency-Key": "close-declaration-owner"},
                    json={"expected_revision": state.record.revision},
                )
                assert response.status_code == 200, response.text
            if lifecycle is not ContextLifecycle.CLOSING:
                await finalize_empty_owner(opened, closed_owner)
            before = await view_context(opened.contexts, child)
            documents = await projections()
            assert {
                section: document.get("read_only")
                for section, document in documents.items()
            } == dict.fromkeys(documents, True)
            for section, payload in (
                ("permissions", {"permissions": {}}),
                ("resource-grants", {"resource_grants": []}),
            ):
                response = await client.patch(
                    f"/ui-api/v1/contexts/{child}/{section}",
                    headers={"Idempotency-Key": f"refused-{section}"},
                    json={"expected_revision": before.record.revision, **payload},
                )
                assert response.status_code == 403, response.text
            assert await view_context(opened.contexts, child) == before
            assert (
                await view_context(opened.contexts, closed_owner)
            ).record.lifecycle is lifecycle
