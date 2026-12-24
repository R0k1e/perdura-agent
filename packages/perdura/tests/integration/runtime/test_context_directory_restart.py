"""Instance Context intents and acknowledgements survive canonical recovery."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from helpers.context_definitions import fixture_delivery_policy, no_effective_skills
from helpers.context_execution import responsible_descriptor
from helpers.host_environment import TEST_HOST_DEFAULTS
from helpers.instance_cache import plugin_package_root_store_for_tests
from helpers.instance_state import build_empty_instance_state
from helpers.native_external_runs import native_external_runs
from helpers.workspace_folders import workspace_folder_policy
from httpx import ASGITransport, AsyncClient
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.api.http.dashboard.context_files import router as dashboard_files_router
from perdura.api.http.deps import get_application_services
from perdura.api.http.public.context_files import router as public_files_router
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_command_admission import ContextCommandAdmission
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.app.context_provisioning import ContextProvisioningService
from perdura.app.context_result_queries import ContextResultQueries
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.context_transport_preparation import ContextTransportPreparation
from perdura.app.context_use_cases import ContextUseCases
from perdura.app.file_use_cases import FileUseCases
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.contracts.public.filesystem.commands import FileUploadRequest
from perdura.contracts.public.filesystem.root import FilesystemRoot
from perdura.infra.persistence.context.layout import (
    context_resources_root,
    context_store_path,
)
from perdura.infra.persistence.fs.backend_files import LocalBackendFileAccess
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.plugin.context_package_materialization import ContextPluginRuntime
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.actor_state_recovery import recover_instance_state
from perdura.infra.runtime.context_delivery_targets import ContextDeliveryTargets
from perdura.infra.runtime.context_files import LocalContextFileRuntime
from perdura.infra.runtime.context_provisioning import LocalContextProvisioning
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.infra.runtime.context_resources import ContextResourceServices
from perdura.infra.runtime.context_supervisor import (
    ContextActorArtifacts,
    ContextSupervisor,
)
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.actor.domain_command import ObserverPublishFailure
from perdura.kernel.actor.instance import InstanceActor
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.definitions import (
    OPEN_CONTEXT,
    context_command_definitions,
    context_message_definitions,
    select_context_resources,
)
from perdura.kernel.context.messages import CONTEXT_OPENED
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import (
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.context_provisioning_definitions import (
    ACKNOWLEDGE_CONTEXT,
    PROVISION_CONTEXT,
    AcknowledgeContext,
    ContextReadyAcknowledged,
    ProvisionContext,
)
from perdura.kernel.instance.definitions import (
    build_instance_command_definitions,
    build_instance_message_definitions,
)
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    ValidatedMessageDefinitionPublication,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_publication import (
    CurrentMessageDefinitionArtifacts,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.resource.definitions import (
    ResourceCommandDependencies,
    resource_command_definitions,
)
from perdura.kernel.resource.models import ResourceRecord, ResourceScope
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PrincipalId,
    RequestId,
)
from pydantic import BaseModel
from returns.result import Failure, Result, Success
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

pytestmark = pytest.mark.contract_family("runtime.context")


class NoPublications:
    async def load(
        self, message: Message, state: BaseModel
    ) -> ValidatedMessageDefinitionPublication:
        raise ValueError(f"Unexpected publication {message.meta.id}")


class Observer:
    def publish(
        self, through_position: LogPosition
    ) -> Result[None, ObserverPublishFailure]:
        return Success(None)


def resource_invalid(record: ResourceRecord, state: BaseModel) -> bool:
    return False


@pytest.mark.anyio
async def test_context_directory_intent_and_ack_recover_without_reprovision(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    definitions, installer = compose_effective_message_definition_registry(
        build_instance_message_definitions()
    )
    log = await SQLiteMessageLog.open(
        path,
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    intent = ProvisionContext(
        intent=ContextProvisioningIntent(
            initial_responsible=responsible_descriptor(ContextId("personal")),
            initial_declarations=ContextDeclarations(),
            parent_endpoint=None,
            context_id=ContextId("personal"),
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            operation_id=OperationId("create-personal"),
            title="Personal",
            instructions="Coordinate",
        ),
        message_id=MessageId("provisioning"),
        occurred_at=OccurredAt(1),
    )
    command = Command(
        command_id=CommandId("create-personal"), name=PROVISION_CONTEXT, data=intent
    )
    async with InstanceActor.running(
        message_log=log,
        commands=build_instance_command_definitions(
            message_definitions=definitions,
            resource_integrity_validator=resource_invalid,
        ),
        message_definitions=definitions,
        publication_loader=NoPublications(),
        publication_installer=installer,
        initial_state=build_empty_instance_state(),
        observer=Observer(),
        mailbox_capacity=4,
    ) as actor:
        receipt = await actor.ref.ask(command, deadline=create_local_deadline(5))
        retried = await actor.ref.ask(command, deadline=create_local_deadline(5))
        assert receipt == retried
        assert actor.state.contexts.entries[0].phase is ContextProvisioningPhase.INTENT
        await actor.ref.ask(
            Command(
                command_id=CommandId("ack-personal"),
                name=ACKNOWLEDGE_CONTEXT,
                data=AcknowledgeContext(
                    context_id=ContextId("personal"),
                    provisioning_message_id=intent.message_id,
                    opened_message_id=MessageId("actual-opened"),
                    message_id=MessageId("acknowledged"),
                    occurred_at=OccurredAt(2),
                ),
            ),
            deadline=create_local_deadline(5),
        )
        committed = actor.state
    reopened = await SQLiteMessageLog.open(
        path,
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    try:
        recovered = (
            await recover_instance_state(reopened, host_defaults=TEST_HOST_DEFAULTS)
        ).state
        assert recovered == committed
        assert recovered.log_position == LogPosition(2)
        assert recovered.contexts.personal_context_id == ContextId("personal")
        assert recovered.contexts.entries[0].phase is ContextProvisioningPhase.READY
        assert recovered.contexts.entries[0].opened_message_id == MessageId(
            "actual-opened"
        )
    finally:
        await reopened.close()


@pytest.mark.anyio
@pytest.mark.parametrize("crash_gap", ("intent-only", "opened-unacked"))
async def test_source_retry_recovers_provisioning_crash_gaps_without_duplicate_facts(
    tmp_path: Path, crash_gap: str
) -> None:
    owner = ContextId("child-with-interrupted-provisioning")
    opened_before_restart: MessageId | None = None
    async with native_external_runs(tmp_path) as first:
        parent = first.instance.state.contexts.personal_context_id
        if parent is None:
            raise ValueError("Actual Instance must have its personal Context")

        async def authorize(parent_id: ContextId | None) -> None:
            if parent_id is not None:
                await first.configurations.require_context_access_held(parent_id)

        port = LocalContextProvisioning(
            instance=first.instance,
            contexts=first.contexts,
            authorize=authorize,
            clock=first.instance.command_time,
        )
        intent = ContextProvisioningIntent(
            context_id=owner,
            parent_context_id=parent,
            layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
            source_context_id=parent,
            operation_id=OperationId("interrupted-source-operation"),
            title="Interrupted child",
            instructions="Resume the same provisioning operation",
            initial_responsible=responsible_descriptor(owner),
            initial_declarations=ContextDeclarations(),
            parent_endpoint=responsible_descriptor(parent),
        )
        async with first.coordinator.hold():
            await port.authorize_provision(parent)
            pending = await port.commit_intent(intent)
            if crash_gap == "opened-unacked":
                opened_before_restart = await port.ensure_context(pending)
        assert pending.phase is ContextProvisioningPhase.INTENT
        interrupted_instance = first.instance.state
        assert context_store_path(tmp_path, owner).is_file() == (
            crash_gap == "opened-unacked"
        )

    async with native_external_runs(tmp_path, recover=True) as restarted:
        assert restarted.instance.state == interrupted_instance
        ready = await restarted.provisioning.create(intent)
        assert ready.intent == pending.intent
        assert (
            ready.intent.source_operation_identity == intent.source_operation_identity
        )
        assert ready.provisioning_message_id == pending.provisioning_message_id
        assert ready.phase is ContextProvisioningPhase.READY
        assert ready.opened_message_id is not None
        if opened_before_restart is not None:
            assert ready.opened_message_id == opened_before_restart
        state = await restarted.contexts.snapshot(owner)
        assert state.record.context_id == owner
        assert state.record.parent_context_id == parent
        assert state.record.provisioning_message_id == pending.provisioning_message_id
        assert state.record.opened_message_id == ready.opened_message_id
        assert state.runs == ()
        opening_command_id = derive_downstream_command_id(
            pending.provisioning_message_id, OPEN_CONTEXT
        )
        opening = await restarted.contexts.read_command_receipt(
            owner, opening_command_id
        )
        assert opening is not None
        facts = await restarted.contexts.read_after(owner, LogPosition(0), limit=100)
        assert tuple(message.meta.id for _, _, message in facts) == (
            opening.receipt.message_ids
        )
        assert tuple(
            message.meta.id
            for _, _, message in facts
            if message.meta.name == CONTEXT_OPENED
        ) == (ready.opened_message_id,)
        assert state.log_position == opening.receipt.last_position
        committed_instance = restarted.instance.state
        assert tuple(
            entry
            for entry in committed_instance.contexts.entries
            if entry.intent.source_operation_identity
            == intent.source_operation_identity
        ) == (ready,)
        assert await restarted.provisioning.create(intent) == ready
        assert restarted.instance.state == committed_instance
        assert await restarted.contexts.snapshot(owner) == state

    async with native_external_runs(tmp_path, recover=True) as again:
        assert again.instance.state == committed_instance
        assert await again.provisioning.create(intent) == ready
        assert again.instance.state == committed_instance
        assert await again.contexts.snapshot(owner) == state
        assert (
            await again.contexts.read_command_receipt(owner, opening_command_id)
            == opening
        )
        assert (
            await again.contexts.read_after(owner, LogPosition(0), limit=100) == facts
        )

    definitions, _installer = compose_effective_message_definition_registry(
        build_instance_message_definitions()
    )
    log = await SQLiteMessageLog.open(
        tmp_path / "instance.db",
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    try:
        ack_command_id = derive_downstream_command_id(
            pending.provisioning_message_id, ACKNOWLEDGE_CONTEXT
        )
        acknowledgement = await log.read_command_receipt(ack_command_id)
        assert acknowledgement is not None
        assert acknowledgement.receipt.message_ids == (
            derive_message_id(ack_command_id, 0),
        )
        assert acknowledgement.receipt.first_position == (
            interrupted_instance.log_position + 1
        )
        assert acknowledgement.receipt.last_position == committed_instance.log_position
        acknowledged = await log.get(acknowledgement.receipt.message_ids[0])
        assert acknowledged is not None
        assert acknowledged[2].data == ContextReadyAcknowledged(
            context_id=owner,
            provisioning_message_id=pending.provisioning_message_id,
            opened_message_id=ready.opened_message_id,
        )
        assert await log.high_water() == committed_instance.log_position
    finally:
        await log.close()


class ActorControl:
    def __init__(self, actor: InstanceActor) -> None:
        self.actor = actor

    @property
    def state(self):
        return self.actor.state

    @property
    def control_plane_fault(self):
        return self.actor.fault_cause

    async def submit_instance(self, command: Command):
        return await self.actor.ref.ask(command, deadline=create_local_deadline(5))


@dataclass(frozen=True)
class FileServices:
    files: FileUseCases


class AuthenticatedOperator(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        request.state.principal_id = "operator"
        return await call_next(request)


class FileActorControl(ActorControl):
    @property
    def state(self) -> InstanceState:
        return self.actor.state

    def command_time(self) -> OccurredAt:
        return OccurredAt(3)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        return await super().submit_instance(command)

    def instance_resource_service(self) -> ResourceApplicationService:
        raise AssertionError("Context upload must use the Context Resource owner")


@pytest.mark.anyio
async def test_provisioning_service_crosses_both_actual_owners_and_retries(
    tmp_path: Path,
):
    definitions, installer = compose_effective_message_definition_registry(
        build_instance_message_definitions()
    )
    log = await SQLiteMessageLog.open(
        tmp_path / "instance.db",
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    async with InstanceActor.running(
        message_log=log,
        commands=build_instance_command_definitions(
            message_definitions=definitions,
            resource_integrity_validator=resource_invalid,
        ),
        message_definitions=definitions,
        publication_loader=NoPublications(),
        publication_installer=installer,
        initial_state=build_empty_instance_state(),
        observer=Observer(),
        mailbox_capacity=4,
    ) as actor:
        async with ContextSupervisor(
            diagnostics=BindableRuntimeDiagnosticSink(),
            activity=LogAdvanceHub(location="Context integration activity"),
            instance_root=tmp_path,
            directory=lambda: actor.state.contexts,
            artifacts=NativeArtifacts(tmp_path),
            clock=lambda: OccurredAt(2),
            mailbox_capacity=4,
            command_timeout_seconds=5,
            shutdown_timeout_seconds=5,
        ).running() as supervisor:

            async def authorize(parent: ContextId | None):
                if parent is not None:
                    raise PermissionError("Only initial root in this traversal")

            coordinator = ContextAdmissionCoordinator()
            service = ContextProvisioningService(
                LocalContextProvisioning(
                    instance=ActorControl(actor),
                    contexts=supervisor,
                    authorize=authorize,
                    clock=lambda: OccurredAt(1),
                ),
                coordinator=coordinator,
            )
            intent = ContextProvisioningIntent(
                initial_responsible=responsible_descriptor(ContextId("ordinary-root")),
                initial_declarations=ContextDeclarations(),
                parent_endpoint=None,
                context_id=ContextId("ordinary-root"),
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                operation_id=OperationId("source-operation"),
                title="Personal",
                instructions="Work",
            )
            ready = await service.create(intent)
            before_retry = await supervisor.snapshot(intent.context_id)
            instance_before_retry = actor.state
            assert await service.create(intent) == ready
            native = await supervisor.snapshot(intent.context_id)
            assert native == before_retry
            assert actor.state == instance_before_retry
            assert (
                native.record.provisioning_message_id == ready.provisioning_message_id
            )
            assert native.record.opened_message_id == ready.opened_message_id
            opening = await supervisor.read_command_receipt(
                intent.context_id,
                derive_downstream_command_id(
                    ready.provisioning_message_id, OPEN_CONTEXT
                ),
            )
            assert opening is not None
            facts = await supervisor.read_after(
                intent.context_id, LogPosition(0), limit=100
            )
            assert (
                tuple(message.meta.id for _, _, message in facts)
                == opening.receipt.message_ids
            )
            assert tuple(
                message.meta.id
                for _, _, message in facts
                if message.meta.name == CONTEXT_OPENED
            ) == (ready.opened_message_id,)
            assert native.log_position == opening.receipt.last_position
            assert native.communication.is_member(
                operator_channel_id(intent.context_id),
                context_endpoint_id(intent.context_id),
            )
            assert native.communication.is_member(
                operator_channel_id(intent.context_id),
                dashboard_endpoint_id(intent.context_id),
            )
            instance_facts = await log.read_after(LogPosition(0), limit=100)
            assert instance_facts[0][2].meta.id == ready.provisioning_message_id
            assert instance_facts[-1][0] == actor.state.log_position
            registry = PluginRegistry(withdrawn_tool_modules=frozenset())

            def unexpected_plugin(key):
                raise AssertionError(f"No Plugin was bound: {key}")

            async with ContextPluginRuntime(
                package_roots=plugin_package_root_store_for_tests(),
                dispatcher_factory=VFSDispatcher,
                cleanup_timeout_seconds=5,
                resolve_package=unexpected_plugin,
                secret_resolvers=unexpected_plugin,
                registry=registry,
                context_factory=unexpected_plugin,
            ) as packages:
                configurations = ContextRuntimeQueries(
                    supervisor,
                    coordinator=coordinator,
                    defaults=ExecutionSettings(),
                    materializer=packages,
                )
                reads = LocalOperatorContextReads(
                    instance=ActorControl(actor),
                    contexts=supervisor,
                    configurations=configurations,
                    bindings=registry,
                )
                operator_runtime = LocalContextFileRuntime(
                    instance=FileActorControl(actor),
                    contexts=supervisor,
                    reads=reads,
                    configurations=configurations,
                    coordinator=coordinator,
                    commands=ContextCommandAdmission(
                        actors=supervisor,
                        coordinator=coordinator,
                        transports=ContextTransportPreparation(
                            instance_state=lambda: actor.state,
                            instance_policies=registry.resolve_delivery_policy,
                            targets=ContextDeliveryTargets(supervisor),
                            configurations=configurations,
                            coordinator=coordinator,
                        ),
                    ),
                    resources=ContextResourceServices(
                        tmp_path, supervisor, lambda: create_local_deadline(5)
                    ),
                    deadline=lambda: create_local_deadline(5),
                )
                queries = ContextUseCases(
                    ContextDashboardQueries(
                        reads,
                        clock=lambda: OccurredAt(3),
                        result_queries=ContextResultQueries(
                            reads, clock=lambda: OccurredAt(3)
                        ),
                    ),
                    runtime=operator_runtime,
                    provisioning=service,
                    folders=workspace_folder_policy(
                        Path("/nonexistent-perdura-instance")
                    ),
                )
                call = BoundaryCallContext(
                    request_id=RequestId("navigation"),
                    principal_id=PrincipalId("operator"),
                    capabilities=frozenset(),
                    source_plane=BoundarySourcePlane.DASHBOARD,
                    trace_context=BoundaryTraceContext(),
                )
                detail = (
                    await queries.read(call, queries.queries.detail, intent.context_id)
                ).unwrap()
                assert detail.context_id == intent.context_id
                assert detail.title == "Perdura"
                assert detail.application_count == 0
                personal = (await queries.read(call, queries.queries.personal)).unwrap()
                assert personal.context_id == intent.context_id
                attention = (
                    await queries.read(call, queries.queries.attention)
                ).unwrap()
                assert attention.sources[0].context_id == intent.context_id
                assert attention.sources[0].title == "Perdura"
                progress = (
                    await queries.read(
                        call, queries.queries.progress, intent.context_id
                    )
                ).unwrap()
                assert progress.context_id == intent.context_id
                assert progress.cursor == attention.sources[0].cursor
                assert progress.plan_counts is None
                denied = await queries.read(
                    call.model_copy(
                        update={"source_plane": BoundarySourcePlane.BRIDGE}
                    ),
                    queries.queries.detail,
                    intent.context_id,
                )
                assert denied.failure().kind.value == "forbidden"

                files = FileUseCases(
                    runtime=operator_runtime,
                    clock=lambda: OccurredAt(4),
                    backend_files=LocalBackendFileAccess(instance_dir=tmp_path),
                )
                source = operator_runtime.filesystem_roots(intent.context_id).workspace
                source.mkdir(parents=True, exist_ok=True)
                (source / "report.txt").write_text("recorded work")
                tree = (
                    await files.list_files(
                        intent.context_id,
                        FilesystemRoot.WORKSPACE,
                        "",
                        call_context=call,
                    )
                ).unwrap()
                assert [node.name for node in tree.nodes] == ["report.txt"]
                content = (
                    await files.read_file(
                        intent.context_id,
                        FilesystemRoot.WORKSPACE,
                        "report.txt",
                        call_context=call,
                    )
                ).unwrap()
                assert content.content == b"recorded work"
                escaped = await files.read_file(
                    intent.context_id,
                    FilesystemRoot.WORKSPACE,
                    "../instance.db",
                    call_context=call,
                )
                assert isinstance(escaped, Failure)
                uploaded = (
                    await files.upload_context(
                        intent.context_id,
                        FileUploadRequest(
                            filename="report.txt",
                            content=b"immutable report",
                            media_type="text/plain",
                        ),
                        call_context=MutationCallContext(
                            call=call, idempotency_key=IdempotencyKey("resource")
                        ),
                    )
                ).unwrap()
                assert (
                    await files.read_resource(
                        intent.context_id, uploaded.resource_id, call_context=call
                    )
                ).unwrap().content == b"immutable report"
                denied_files = await files.roots(
                    intent.context_id,
                    call_context=call.model_copy(
                        update={"source_plane": BoundarySourcePlane.BRIDGE}
                    ),
                )
                assert denied_files.failure().kind.value == "forbidden"

                http = FastAPI()
                http.include_router(public_files_router)
                http.include_router(dashboard_files_router)
                http.add_middleware(AuthenticatedOperator)
                services = FileServices(files=files)
                http.dependency_overrides[get_application_services] = lambda: services
                async with AsyncClient(
                    transport=ASGITransport(app=http),
                    base_url="http://backend",
                    headers={"X-Request-ID": "native-file-http"},
                ) as client:
                    endpoint = f"/api/v1/contexts/{intent.context_id}"
                    tree_response = await client.get(
                        f"{endpoint}/files/tree", params={"root": "workspace"}
                    )
                    assert tree_response.status_code == 200, tree_response.text
                    assert tree_response.json()["nodes"][0]["name"] == "report.txt"
                    dashboard = await client.get(
                        f"/ui-api/v1/contexts/{intent.context_id}/files/tree",
                        params={"root": "workspace"},
                    )
                    assert dashboard.status_code == 200, dashboard.text
                    assert dashboard.json()["context_id"] == str(intent.context_id)
                    missing = await client.get(
                        f"{endpoint}/files/tree",
                        params={
                            "root": "workspace",
                            "path": "missing",
                        },
                    )
                    assert missing.status_code == 404
                    resource_response = await client.post(
                        f"{endpoint}/upload",
                        headers={"Idempotency-Key": "http-upload"},
                        files={"file": ("sent.txt", b"sent over HTTP", "text/plain")},
                    )
                    assert resource_response.status_code == 200, resource_response.text
                    resource = resource_response.json()["resource_id"]
                    fetched = await client.get(f"{endpoint}/resources/{resource}")
                    assert fetched.content == b"sent over HTTP"
                    assert fetched.headers["content-type"].startswith("text/plain")


class NativePublications(NoPublications):
    async def load_current(self, state: BaseModel):
        return CurrentMessageDefinitionArtifacts(definitions=(), presentations=())


@dataclass(frozen=True)
class NativeArtifacts:
    instance_root: Path

    def _verify(self, record: ResourceRecord, state: BaseModel) -> bool:
        if not isinstance(state, ContextState):
            raise ValueError("Context resource integrity requires Context state")
        return ContentAddressedResourceStore(
            context_resources_root(self.instance_root, state.record.context_id)
        ).verify(record)

    async def build(self):
        registry = MessageDefinitionRegistry()
        for definition in context_message_definitions():
            registry.register(definition)
        registry.close()
        definitions, installer = compose_effective_message_definition_registry(registry)
        commands = CommandDefinitionRegistry()
        for definition in context_command_definitions(
            ExecutionConfig(runtime_operation_timeout_seconds=5),
            message_definitions=definitions,
            skill_is_effective=no_effective_skills,
            delivery_policies=fixture_delivery_policy,
        ):
            commands.register(definition)
        for definition in resource_command_definitions(
            ResourceScope.CONTEXT,
            ResourceCommandDependencies(
                state_selector=select_context_resources,
                integrity_validator=self._verify,
            ),
        ):
            commands.register(definition)
        commands.close()
        return ContextActorArtifacts(
            commands=commands,
            message_definitions=definitions,
            publication_loader=NativePublications(),
            publication_installer=installer,
        )
