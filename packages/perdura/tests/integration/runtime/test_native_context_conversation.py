"""Native conversations traverse HTTP, ContextActor, SQLite and canonical cursors."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Never
from urllib.parse import urlencode

import anyio
import httpx
import pytest
from fastapi import FastAPI, Request
from helpers.context_definitions import fixture_delivery_policy, no_effective_skills
from helpers.context_execution import responsible_descriptor
from helpers.historical_step_commands import (
    START_RUN,
    START_STEP,
    RunOpeningFacts,
    StartRun,
    StartStep,
    historical_context_command_definitions,
    opening_brief_message_ids,
)
from helpers.instance_state import build_empty_instance_state
from helpers.long_context_reads import call_context
from helpers.plugin_message_package import stored_message_declarations
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.endpoint import EndpointKind, context_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    CollectSecretRequest,
    InteractionIntent,
    SecretField,
)
from perdura.abi.plugin.resource import MediaType
from perdura.abi.tool.availability import AgentRole
from perdura.api.http.deps import get_application_services
from perdura.api.http.public.context_channels import router
from perdura.api.http.streaming import LiveStreamLifetime
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.channel_use_cases import ChannelUseCases, reader_endpoints
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_close_completion import ContextCloseCompletion
from perdura.app.context_lifecycle_use_cases import ContextLifecycleUseCases
from perdura.app.context_run_closing import ContextRunClosing
from perdura.app.interaction_use_cases import SecretInteractionUseCases
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.contracts.dashboard.projection import DashboardProjectionEventKind
from perdura.contracts.messaging.cursor import (
    MessageLogCursor,
    encode_message_log_cursor,
)
from perdura.contracts.public.interaction.responses import SecretInteractionReply
from perdura.infra.persistence.context.layout import context_resources_root
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.context_artifacts import build_context_message_artifacts
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.infra.runtime.context_resources import ContextResourceServices
from perdura.infra.runtime.context_supervisor import (
    ContextActorArtifacts,
    ContextSupervisor,
)
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.communication.attention_queries import pending_requests_for_reader
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    InteractionRequestContent,
    MessageAddressing,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.commands import (
    AdmitConversationRun,
    AdmitRun,
    ContextCommandRefused,
)
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.definitions import (
    ADMIT_CONVERSATION_RUN,
    ADMIT_RUN,
    context_command_definitions,
    select_context_resources,
)
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningIntent,
    acknowledge_context_ready,
    admit_context_intent,
)
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.resource.definitions import (
    ResourceCommandDependencies,
    resource_command_definitions,
)
from perdura.kernel.resource.models import ResourceRecord, ResourceScope
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunInvocation
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PrincipalId,
    RequestId,
    ResourceId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from pydantic import BaseModel
from starlette.types import Message as ASGIMessage

pytestmark = pytest.mark.contract_family("runtime.context")


class _UnusedSettingsConfig:
    @property
    def storage(self) -> Never:
        raise AssertionError("No Instance configuration is read by secret rejection")

    def provider_options_catalog(self) -> Never:
        raise AssertionError("No provider catalog is read by secret rejection")


class _NoPackageResources:
    def read_verified(self, resource_id: ResourceId, state: BaseModel) -> Never:
        raise ValueError("This traversal has no pinned package resource")


class _Artifacts:
    def __init__(self, instance_root: Path, *, historical: bool = False):
        self.instance_root = instance_root
        self.historical = historical

    def verify_resource(self, record: ResourceRecord, state: BaseModel) -> bool:
        if not isinstance(state, ContextState):
            raise TypeError("Expected actual Context state")
        return ContentAddressedResourceStore(
            context_resources_root(self.instance_root, state.record.context_id)
        ).verify(record)

    async def build(self) -> ContextActorArtifacts:
        messages = build_context_message_artifacts(
            message_declarations=stored_message_declarations,
            instance_state=build_empty_instance_state,
            instance_package_reader=_NoPackageResources(),
            builtin_package_identities=frozenset(),
            builtin_definitions=(),
            builtin_presentations=(),
        )
        definitions = messages.message_definitions
        commands = CommandDefinitionRegistry()
        command_definitions = (
            historical_context_command_definitions
            if self.historical
            else context_command_definitions
        )
        for definition in (
            *command_definitions(
                ExecutionConfig(runtime_operation_timeout_seconds=5),
                message_definitions=definitions,
                skill_is_effective=no_effective_skills,
                delivery_policies=fixture_delivery_policy,
            ),
            *resource_command_definitions(
                ResourceScope.CONTEXT,
                ResourceCommandDependencies(
                    state_selector=select_context_resources,
                    integrity_validator=self.verify_resource,
                ),
            ),
        ):
            commands.register(definition)
        commands.close()
        return ContextActorArtifacts(
            commands=commands,
            message_definitions=definitions,
            publication_loader=messages.publication_loader,
            publication_installer=messages.publication_installer,
        )


class _ConversationRuntime:
    """Test composition delegates every history and mutation to actual native owners."""

    def __init__(
        self,
        supervisor: ContextSupervisor,
        root: Path,
        activity: LogAdvanceHub,
        directory: Callable[[], ContextDirectory],
    ):
        self.contexts = supervisor
        self.activity = activity
        self.directory = directory
        self.coordinator = ContextAdmissionCoordinator()
        self.resources = ContextResourceServices(
            root, supervisor, partial(create_local_deadline, 5)
        )

    def hold(self):
        return self.coordinator.hold()

    async def snapshot(self, call_context: BoundaryCallContext, context_id: ContextId):
        LocalOperatorContextReads.authorize_operator_call(call_context)
        return await self.contexts.snapshot(context_id)

    async def current(self, call_context: BoundaryCallContext, context_id: ContextId):
        LocalOperatorContextReads.authorize_operator_call(call_context)
        return await self.contexts.current(context_id)

    async def require_context_access_held(self, context_id: ContextId):
        state = await self.contexts.snapshot(context_id)
        if state.record.opened_message_id is None:
            raise ContextAccessDenied("Context is not open")

    async def submit(
        self, call_context: MutationCallContext, context_id: ContextId, command
    ):
        await self.snapshot(call_context.call, context_id)
        await self.require_context_access_held(context_id)
        return await self.contexts.submit(
            context_id, command, deadline=create_local_deadline(5)
        )

    def command_time(self):
        return OccurredAt(10)

    def subscribe(self, context_id):
        return self.contexts.subscribe(context_id)

    async def read_after(self, context_id, position, *, limit):
        return await self.contexts.read_after(context_id, position, limit=limit)

    async def get_message(self, context_id, message_id):
        return await self.contexts.get_message(context_id, message_id)

    async def pending_requests(self, call_context, state):
        LocalOperatorContextReads.authorize_operator_call(call_context)
        return pending_requests_for_reader(
            state.communication, reader_endpoints(state), unanswerable_runs=frozenset()
        )

    def subscribe_activity(self):
        return self.activity.subscribe()

    def subscribe_changes(self):
        return self.activity.subscribe_changes()

    async def snapshot_directory(self, call_context):
        LocalOperatorContextReads.authorize_operator_call(call_context)
        return self.directory()

    def context_resource_service(self, context_id):
        return self.resources(context_id)


@dataclass
class _Services:
    channels: ChannelUseCases


def _app(channels: ChannelUseCases) -> FastAPI:
    app = FastAPI()
    app.state.live_stream_lifetime = LiveStreamLifetime()
    app.include_router(router)
    app.dependency_overrides[get_application_services] = lambda: _Services(channels)

    @app.middleware("http")
    async def authenticated_operator(request: Request, call_next):
        request.state.request_id = "conversation-test"
        request.state.principal_id = "local:operator"
        request.state.capabilities = frozenset()
        return await call_next(request)

    return app


async def _first_http_sse(app: FastAPI, path: str, cursor: str) -> bytes:
    disconnected = anyio.Event()
    request_sent = False
    chunks: list[bytes] = []

    async def receive() -> ASGIMessage:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message: ASGIMessage) -> None:
        if message["type"] == "http.response.start":
            assert message["status"] == 200
        if message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))
            if b"data:" in b"".join(chunks):
                disconnected.set()

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await app(
            {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": path,
                "raw_path": path.encode(),
                "query_string": urlencode({"after_cursor": cursor}).encode(),
                "headers": [],
                "client": ("127.0.0.1", 1),
                "server": ("test", 80),
                "root_path": "",
            },
            receive,
            send,
        )
    return b"".join(chunks)


@pytest.mark.anyio
async def test_native_http_send_reply_seen_rename_resume_and_restart(tmp_path: Path):
    context_id = ContextId("opaque-context")
    intent = ContextProvisioningIntent(
        context_id=context_id,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        operation_id=OperationId("create-context"),
        title="Research",
        instructions="Investigate",
        initial_responsible=ContextEndpointDescriptor(
            kind=EndpointKind.CONTEXT,
            context_id=context_id,
            display_name="Researcher",
            role="Research",
            driver=LlmDriverSpec(description="Research"),
        ),
        initial_declarations=ContextDeclarations(),
        parent_endpoint=None,
    )
    directory = admit_context_intent(
        ContextDirectory(), intent, MessageId("provisioned")
    )

    activity = LogAdvanceHub(location="conversation-test")

    def supervisor(*, historical: bool = False):
        return ContextSupervisor(
            diagnostics=BindableRuntimeDiagnosticSink(),
            instance_root=tmp_path,
            directory=lambda: directory,
            artifacts=_Artifacts(tmp_path, historical=historical),
            activity=activity,
            clock=lambda: OccurredAt(1),
            mailbox_capacity=8,
            command_timeout_seconds=5,
            shutdown_timeout_seconds=5,
        )

    async with supervisor(historical=True).running() as contexts:
        opened = await contexts.ensure_context(directory.entries[0])
        directory = acknowledge_context_ready(
            directory, context_id, MessageId("provisioned"), opened
        )
        state = await contexts.snapshot(context_id)
        assert state.record.responsible_endpoint_id == context_endpoint_id(context_id)
        runtime = _ConversationRuntime(contexts, tmp_path, activity, lambda: directory)
        resource_id = await runtime.resources(context_id).register(
            idempotency_key=IdempotencyKey("attachment"),
            data=b"source evidence",
            media_type=MediaType("text/plain"),
            occurred_at=OccurredAt(2),
        )
        channels = ChannelUseCases(runtime)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app(channels)), base_url="http://test"
        ) as client:
            path = f"/api/v1/contexts/{context_id}/channels/{operator_channel_id(context_id)}"
            initial = await client.get(path + "/messages")
            assert initial.status_code == 200, initial.text
            empty = initial.json()
            assert empty["messages"] == []
            first = await client.post(
                path + "/messages",
                json={
                    "message": "Question",
                    "attachments": [
                        {"resource_id": resource_id, "name": "evidence.txt"}
                    ],
                },
                headers={"Idempotency-Key": "one"},
            )
            assert first.status_code == 200, first.text
            message_id = first.json()["message_id"]
            replay = await client.post(
                path + "/messages",
                json={
                    "message": "Question",
                    "attachments": [
                        {"resource_id": resource_id, "name": "evidence.txt"}
                    ],
                },
                headers={"Idempotency-Key": "one"},
            )
            assert replay.json() == first.json()
            pending = await contexts.snapshot(context_id)
            assert len(pending.conversation_inputs) == 1
            assert pending.conversation_inputs[0].message_id == message_id
            assert pending.conversation_inputs[0].assigned_run_id is None
            assert len(pending.inbox.frames) == 1
            assert pending.inbox.deliveries == ()
            before_reply = (await client.get(path + "/messages")).json()["messages"][0]
            assert before_reply["message_id"] == message_id
            assert before_reply["meta"]["reply_summary"] is None
            reply = await client.post(
                path + "/messages",
                json={"message": "Answer", "reply_to_message_id": message_id},
                headers={"Idempotency-Key": "two"},
            )
            assert reply.status_code == 200, reply.text
            thread = await client.get(
                path + "/reply-thread", params={"anchor": reply.json()["message_id"]}
            )
            assert thread.status_code == 200, thread.text
            assert thread.json()["root"]["message_id"] == message_id
            assert len(thread.json()["replies"]) == 1
            seen = await client.post(
                path + "/seen",
                json={"through_message_id": reply.json()["message_id"]},
                headers={"Idempotency-Key": "seen"},
            )
            assert seen.status_code == 200, seen.text
            rename = await client.post(
                path + "/rename",
                json={"name": "Research notes"},
                headers={"Idempotency-Key": "rename"},
            )
            assert rename.status_code == 200, rename.text
            assert rename.json()["name"] == "Research notes"
            page = await client.get(path + "/messages")
            assert len(page.json()["messages"]) == 2
            observed_root = next(
                message
                for message in page.json()["messages"]
                if message["message_id"] == message_id
            )
            assert observed_root["meta"]["reply_summary"]["reply_count"] == 1
            assert (
                thread.json()["replies"][0]["message_id"] == reply.json()["message_id"]
            )
            assert (
                thread.json()["replies"][0]["meta"]["reply_parent"]["message_id"]
                == message_id
            )
            call = BoundaryCallContext(
                request_id=RequestId("stream"),
                principal_id=PrincipalId("local:operator"),
                capabilities=frozenset(),
                source_plane=BoundarySourcePlane.PUBLIC,
                trace_context=BoundaryTraceContext(),
            )
            result = await channels.open_stream(
                context_id,
                operator_channel_id(context_id),
                after_cursor=MessageLogCursor(empty["stream_cursor"]),
                call_context=call,
            )
            stream = result.unwrap()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                event = await anext(stream)
            assert event.data.message_id == message_id
            assert event.data.meta.reply_summary is not None
            assert (
                event.data.meta.reply_summary.reply_count
                == observed_root["meta"]["reply_summary"]["reply_count"]
            )
            await stream.aclose()
            wire = await _first_http_sse(
                _app(channels), path + "/events", empty["stream_cursor"]
            )
            assert b"event:" in wire
            assert str(message_id).encode() in wire
            wrong_scope = await channels.open_stream(
                ContextId("other"),
                operator_channel_id(context_id),
                after_cursor=MessageLogCursor(empty["stream_cursor"]),
                call_context=call,
            )
            assert wrong_scope.failure().kind.value == "not_found"
    async with supervisor().running() as recovered:
        recovered_state = await recovered.snapshot(context_id)
        assert len(recovered_state.conversation_inputs) == 2
        assert len(recovered_state.inbox.frames) == 2
        assert (
            ContextResourceServices(
                tmp_path, recovered, partial(create_local_deadline, 5)
            )(context_id).read(resource_id)
            == b"source evidence"
        )
        assert (
            recovered_state.communication.all_messages()[0].attachments[0].resource_id
            == resource_id
        )
        assert all(
            item.assigned_run_id is None for item in recovered_state.conversation_inputs
        )
        history = recovered_state.communication
        assert tuple(message.content.text for message in history.all_messages()) == (
            "Question",
            "Answer",
        )
        assert history.channels[0].definition.name == "Research notes"

        source_input = recovered_state.conversation_inputs[0]
        command = Command(
            command_id=CommandId("admit-conversation"),
            name=ADMIT_CONVERSATION_RUN,
            data=AdmitConversationRun(
                invocation=RunInvocation(
                    context_id=context_id,
                    run_id=RunId("conversation-run"),
                    operation_id=OperationId("conversation-operation"),
                    communication_origin=RunCommunicationOrigin(
                        channel_id=source_input.channel_id,
                        source_context_id=source_input.source_context_id,
                        message_id=source_input.source_message_id,
                    ),
                ),
                configuration=resolve_context(
                    ContextLineage(nodes=(recovered_state.record,))
                ),
                responsible=intent.initial_responsible,
                message_id=MessageId("conversation-admitted"),
                occurred_at=OccurredAt(20),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("conversation-test"),
                ),
                system_recovery_ceiling=3,
            ),
        )
        receipt = await recovered.submit(
            context_id, command, deadline=create_local_deadline(5)
        )
        assert (
            await recovered.submit(
                context_id, command, deadline=create_local_deadline(5)
            )
            == receipt
        )
        assigned = await recovered.snapshot(context_id)
        assert all(
            item.assigned_run_id == RunId("conversation-run")
            for item in assigned.conversation_inputs
        )
        assert len(assigned.runs) == 1
        assert [delivery.message_id for delivery in assigned.inbox.deliveries] == [
            item.message_id for item in assigned.conversation_inputs
        ]
        channels = ChannelUseCases(
            _ConversationRuntime(recovered, tmp_path, activity, lambda: directory)
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app(channels)), base_url="http://test"
        ) as client:
            response = await client.post(
                path + "/messages",
                json={"message": "Follow up"},
                headers={"Idempotency-Key": "follow-up"},
            )
            assert response.status_code == 200, response.text
            assigned = await recovered.snapshot(context_id)
            assert assigned.conversation_inputs[-1].assigned_run_id == RunId(
                "conversation-run"
            )
            assert len(assigned.runs) == 1
            assert len(assigned.inbox.deliveries) == 3
            pending = assigned.conversation_inputs[1]
            conflicting = Command(
                command_id=CommandId("second-conversation"),
                name=ADMIT_CONVERSATION_RUN,
                data=AdmitConversationRun(
                    invocation=RunInvocation(
                        context_id=context_id,
                        run_id=RunId("second-run"),
                        operation_id=OperationId("second-operation"),
                        communication_origin=RunCommunicationOrigin(
                            channel_id=pending.channel_id,
                            source_context_id=pending.source_context_id,
                            message_id=pending.source_message_id,
                        ),
                    ),
                    configuration=resolve_context(
                        ContextLineage(nodes=(assigned.record,))
                    ),
                    responsible=intent.initial_responsible,
                    message_id=MessageId("second-admitted"),
                    occurred_at=OccurredAt(21),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("conversation-test"),
                    ),
                    system_recovery_ceiling=3,
                ),
            )
            with pytest.raises(ContextCommandRefused, match="already assigned"):
                await recovered.submit(
                    context_id, conflicting, deadline=create_local_deadline(5)
                )
            assert await recovered.snapshot(context_id) == assigned
            assert all(
                item.assigned_run_id == RunId("conversation-run")
                for item in assigned.conversation_inputs
            )
    # Only a seed Host knows the retired Run and Step start writers; the
    # native lifetimes before and after it never register them.
    async with supervisor(historical=True).running() as recovered:
        source = RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("conversation-test"),
        )
        start_id = CommandId("start-conversation")
        await recovered.submit(
            context_id,
            Command(
                command_id=start_id,
                name=START_RUN,
                data=StartRun(
                    context_id=context_id,
                    run_id=RunId("conversation-run"),
                    message_id=MessageId("conversation-started"),
                    occurred_at=OccurredAt(22),
                    source=source,
                    opening_facts=RunOpeningFacts(),
                    opening_brief_message_ids=opening_brief_message_ids(start_id),
                ),
            ),
            deadline=create_local_deadline(5),
        )
        executing = await recovered.snapshot(context_id)
        executing_run = run_by_id(executing, RunId("conversation-run"))
        definitions = (await _Artifacts(tmp_path).build()).message_definitions
        lane = pending_lane_from(definitions)
        await recovered.submit(
            context_id,
            Command(
                command_id=CommandId("start-conversation-step"),
                name=START_STEP,
                data=StartStep(
                    context_id=context_id,
                    run_id=RunId("conversation-run"),
                    step_id=StepId("conversation-step"),
                    seq=StepSeq(0),
                    attempt=1,
                    inbox_message_ids=pending_inbox_ids_for_mode(
                        executing, executing_run, StepMode.NORMAL, lane
                    ),
                    wake_message_ids=next_step_wake_message_ids(
                        executing, executing_run, lane, definitions
                    ),
                    message_id=MessageId("conversation-step-started"),
                    occurred_at=OccurredAt(23),
                    source=source,
                ),
            ),
            deadline=create_local_deadline(5),
        )
        await recovered.submit(
            context_id,
            Command(
                command_id=CommandId("secret-request"),
                name=POST_MESSAGE,
                data=PostCommunicationMessage(
                    channel_id=operator_channel_id(context_id),
                    sender_endpoint_id=context_endpoint_id(context_id),
                    content=InteractionRequestContent(
                        kind=MessageContentKind.INTERACTION_REQUEST,
                        context_id=context_id,
                        run_id=RunId("conversation-run"),
                        request=CollectSecretRequest(
                            intent=InteractionIntent.COLLECT_SECRET,
                            title="Optional credential",
                            body="Provide or reject",
                            fields=(SecretField(key="token", label="Token"),),
                        ),
                    ),
                    attachments=(),
                    message_id=MessageId("secret-request-message"),
                    occurred_at=OccurredAt(24),
                    reply_to=None,
                    origin=CommunicationOrigin(
                        context_id=context_id,
                        run_id=RunId("conversation-run"),
                        step_id=StepId("conversation-step"),
                    ),
                ),
            ),
            deadline=create_local_deadline(5),
        )
        secrets = SecretInteractionUseCases(
            _ConversationRuntime(recovered, tmp_path, activity, lambda: directory),
            SettingsUseCases(
                SecretOperationBackend(
                    tmp_path / "secret-operations.json",
                    LocalSecretBackend(tmp_path / "secrets.json"),
                ),
                _UnusedSettingsConfig(),
            ),
        )
        reply = SecretInteractionReply(
            channel_id=operator_channel_id(context_id),
            reply_to_message_id=MessageId("secret-request-message"),
            rejected=True,
        )
        secret_call = MutationCallContext(
            call=call, idempotency_key=IdempotencyKey("reject-secret")
        )
        rejected = (
            await secrets.respond(context_id, reply, call_context=secret_call)
        ).unwrap()
        assert (
            await secrets.respond(context_id, reply, call_context=secret_call)
        ).unwrap() == rejected
    async with supervisor().running() as restored_assignment:
        assigned = await restored_assignment.snapshot(context_id)
        assert assigned.conversation_inputs[0].assigned_run_id == RunId(
            "conversation-run"
        )
        assert (
            sum(
                delivery.message_id == source_input.message_id
                for delivery in assigned.inbox.deliveries
            )
            == 1
        )
        assert all(
            item.assigned_run_id == RunId("conversation-run")
            for item in assigned.conversation_inputs
        )


@pytest.mark.anyio
@pytest.mark.parametrize("arrives_after", (False, True))
async def test_actual_context_actors_share_global_hints_but_keep_source_cursors(
    tmp_path: Path,
    arrives_after: bool,
) -> None:
    root = ContextId("projection-root")
    child = ContextId("projection-child")
    directory = ContextDirectory()
    intents: list[ContextProvisioningIntent] = []
    for owner, parent in ((root, None), (child, root)):
        intent = ContextProvisioningIntent(
            context_id=owner,
            parent_context_id=parent,
            layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
            operation_id=OperationId(f"open-{owner}"),
            title=str(owner),
            instructions="Observe actual sources",
            initial_responsible=responsible_descriptor(owner),
            initial_declarations=ContextDeclarations(),
            parent_endpoint=None if parent is None else responsible_descriptor(parent),
        )
        intents.append(intent)
    activity = LogAdvanceHub(location="test.native.projection.sources")
    supervisor = ContextSupervisor(
        diagnostics=BindableRuntimeDiagnosticSink(),
        instance_root=tmp_path,
        directory=lambda: directory,
        artifacts=_Artifacts(tmp_path),
        activity=activity,
        clock=lambda: OccurredAt(1),
        mailbox_capacity=8,
        command_timeout_seconds=5,
        shutdown_timeout_seconds=5,
    )
    try:
        async with supervisor.running() as contexts:
            for intent in intents[:1] if arrives_after else intents:
                directory = admit_context_intent(
                    directory, intent, MessageId(f"provision-{intent.context_id}")
                )
                entry = directory.entries[-1]
                opened = await contexts.ensure_context(entry)
                directory = acknowledge_context_ready(
                    directory,
                    entry.intent.context_id,
                    entry.provisioning_message_id,
                    opened,
                )
            runtime = _ConversationRuntime(
                contexts, tmp_path, activity, lambda: directory
            )
            channels = ChannelUseCases(runtime)
            call = call_context()
            root_state = await contexts.snapshot(root)
            root_cursor = encode_message_log_cursor(
                root_state.log_position, context_id=root
            )
            global_stream = (
                await channels.open_projection_stream(
                    context_id=None, after_cursor=None, call_context=call
                )
            ).unwrap()
            root_stream = (
                await channels.open_projection_stream(
                    context_id=root, after_cursor=root_cursor, call_context=call
                )
            ).unwrap()
            try:
                assert (
                    await anext(global_stream)
                ).kind is DashboardProjectionEventKind.FULL_REFRESH
                if arrives_after:
                    child_intent = intents[1]
                    directory = admit_context_intent(
                        directory, child_intent, MessageId(f"provision-{child}")
                    )
                    child_entry = directory.entries[-1]
                    opened = await contexts.ensure_context(child_entry)
                    directory = acknowledge_context_ready(
                        directory, child, child_entry.provisioning_message_id, opened
                    )
                mutation = MutationCallContext(
                    call=call, idempotency_key=IdempotencyKey("child-rename")
                )
                (
                    await channels.rename_channel(
                        child,
                        operator_channel_id(child),
                        "Child channel",
                        call_context=mutation,
                    )
                ).unwrap()
                global_event = await anext(global_stream)
                assert global_event.kind is DashboardProjectionEventKind.CHANGED
                assert (global_event.context_id, global_event.cursor) == (child, None)
                # product-budget: an absence window; a slower machine can only make the stream look quieter
                with anyio.move_on_after(0.01) as timeout:
                    await anext(root_stream)
                    raise AssertionError(
                        "Another Context cannot advance this source stream"
                    )
                assert timeout.cancel_called
            finally:
                await root_stream.aclose()
                await global_stream.aclose()
            resumed = (
                await channels.open_projection_stream(
                    context_id=root, after_cursor=root_cursor, call_context=call
                )
            ).unwrap()
            try:
                mutation = MutationCallContext(
                    call=call, idempotency_key=IdempotencyKey("root-rename")
                )
                (
                    await channels.rename_channel(
                        root,
                        operator_channel_id(root),
                        "Root channel",
                        call_context=mutation,
                    )
                ).unwrap()
                event = await anext(resumed)
                state = await contexts.snapshot(root)
                assert event.kind is DashboardProjectionEventKind.CHANGED
                assert event.context_id == root
                assert event.cursor == encode_message_log_cursor(
                    state.log_position, context_id=root
                )
            finally:
                await resumed.aclose()
    finally:
        await activity.aclose()


class _LifecycleRuntime(_ConversationRuntime):
    async def read_command_receipt(self, call_context, context_id, command_id):
        await self.snapshot(call_context, context_id)
        return await self.contexts.read_command_receipt(context_id, command_id)

    async def request_close_reconciliation(self, context_id):
        await self.contexts.request_close_reconciliation(context_id)

    async def submit(self, call_context, context_id, command):
        await self.snapshot(call_context.call, context_id)
        return await self.contexts.submit(
            context_id, command, deadline=create_local_deadline(5)
        )

    async def submit_held(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ):
        self.coordinator.require_held()
        return await self.contexts.submit(context_id, command, deadline=deadline)

    async def start(self, context_id: ContextId) -> None:
        state = await self.contexts.snapshot(context_id)
        if any(run.phase not in SETTLED_RUN_PHASES for run in state.runs):
            raise ValueError("This traversal does not supply an active sandbox loop")


@pytest.mark.anyio
@pytest.mark.parametrize("queued_run", (False, True))
async def test_context_close_is_durable_and_original_receipt_replays(
    tmp_path: Path, queued_run: bool
):
    context_id = ContextId("close-owner")
    intent = ContextProvisioningIntent(
        context_id=context_id,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        operation_id=OperationId("close-provision"),
        title="Close target",
        instructions="Retain recorded history",
        initial_responsible=responsible_descriptor(context_id),
        initial_declarations=ContextDeclarations(),
        parent_endpoint=None,
    )
    directory = admit_context_intent(
        ContextDirectory(), intent, MessageId("close-intent")
    )
    activity = LogAdvanceHub(location="actual-close-test")

    def supervisor():
        return ContextSupervisor(
            diagnostics=BindableRuntimeDiagnosticSink(),
            instance_root=tmp_path,
            directory=lambda: directory,
            artifacts=_Artifacts(tmp_path),
            activity=activity,
            clock=lambda: OccurredAt(1),
            mailbox_capacity=8,
            command_timeout_seconds=5,
            shutdown_timeout_seconds=5,
        )

    async with supervisor().running() as contexts:
        opened = await contexts.ensure_context(directory.entries[0])
        directory = acknowledge_context_ready(
            directory, context_id, MessageId("close-intent"), opened
        )
        runtime = _LifecycleRuntime(contexts, tmp_path, activity, lambda: directory)
        service = ContextLifecycleUseCases(runtime, wait_timeout_seconds=1)
        initial = await contexts.snapshot(context_id)
        if queued_run:
            lineage = ContextLineage(nodes=(initial.record,))
            await contexts.submit(
                context_id,
                Command(
                    command_id=CommandId("close-admit"),
                    name=ADMIT_RUN,
                    data=AdmitRun(
                        invocation=RunInvocation(
                            context_id=context_id,
                            run_id=RunId("queued-owned-run"),
                            operation_id=OperationId("queued-admission"),
                        ),
                        lineage=lineage,
                        configuration=resolve_context(lineage),
                        responsible=responsible_descriptor(context_id),
                        message_id=MessageId("queued-admitted"),
                        occurred_at=OccurredAt(2),
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("test.external.admission"),
                        ),
                        system_recovery_ceiling=3,
                    ),
                ),
                deadline=create_local_deadline(5),
            )
            initial = await contexts.snapshot(context_id)
        mutation = MutationCallContext(
            call=call_context(), idempotency_key=IdempotencyKey("close-exact-request")
        )
        closing = (
            await service.request_close(mutation, context_id, initial.record.revision)
        ).unwrap()
        assert closing.lifecycle is ContextLifecycle.CLOSING
        closing_state = await contexts.snapshot(context_id)
        assert closing_state.record.lifecycle is closing.lifecycle
        assert closing_state.communication == initial.communication

        async def read_no_close(_context_id: ContextId) -> None:
            return None

        completion = ContextCloseCompletion(
            closed=read_no_close,
            contexts=contexts,
            directory=lambda: directory,
            commands=runtime,
            coordinator=runtime.coordinator,
            deadline=partial(create_local_deadline, 5),
            clock=lambda: OccurredAt(12),
            begin_settlement=ContextRunClosing(
                contexts=contexts,
                directory=lambda: directory,
                commands=runtime,
                coordinator=runtime.coordinator,
                execution=runtime,
                deadline=partial(create_local_deadline, 5),
                clock=lambda: OccurredAt(11),
            ),
        )
        await completion.begin_settlement(context_id)
        await completion.finalize(context_id, closing.revision)
        closed = (
            await service.request_close(
                mutation, context_id, initial.record.revision, wait_for_closed=True
            )
        ).unwrap()
        assert closed.lifecycle is ContextLifecycle.CLOSED
        assert closed.revision == initial.record.revision + 2
        closed_state = await contexts.snapshot(context_id)
        assert closed_state.record.lifecycle is closed.lifecycle
        assert closed_state.record.revision == closed.revision
        assert closed_state.communication == initial.communication
        assert all(run.phase in SETTLED_RUN_PHASES for run in closed_state.runs)
        closed_position = closed_state.log_position
        assert closed.cursor == encode_message_log_cursor(
            closed_position, context_id=context_id
        )

    async with supervisor().running() as recovered:
        state = await recovered.snapshot(context_id)
        assert state.record.lifecycle is ContextLifecycle.CLOSED
        assert state.log_position == closed_position
        assert state.communication == initial.communication


@pytest.mark.anyio
async def test_parent_channel_multiple_candidates_leave_input_unassigned_after_restart(
    tmp_path: Path,
):
    parent, child = ContextId("parent"), ContextId("child")
    directory = ContextDirectory()
    activity = LogAdvanceHub(location="parent-conversation-test")

    def supervisor(*, historical: bool = False):
        return ContextSupervisor(
            diagnostics=BindableRuntimeDiagnosticSink(),
            instance_root=tmp_path,
            directory=lambda: directory,
            artifacts=_Artifacts(tmp_path, historical=historical),
            activity=activity,
            clock=lambda: OccurredAt(1),
            mailbox_capacity=8,
            command_timeout_seconds=5,
            shutdown_timeout_seconds=5,
        )

    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("parent-conversation-test"),
    )
    async with supervisor(historical=True).running() as contexts:
        for owner, ancestor in ((parent, None), (child, parent)):
            intent = ContextProvisioningIntent(
                context_id=owner,
                parent_context_id=ancestor,
                layer=AgentRole.PERSONAL if ancestor is None else AgentRole.WORKSPACE,
                operation_id=OperationId(f"provision-{owner}"),
                title=str(owner),
                instructions="Test actual parent channel routing",
                initial_responsible=responsible_descriptor(owner),
                initial_declarations=ContextDeclarations(),
                parent_endpoint=None
                if ancestor is None
                else responsible_descriptor(ancestor),
            )
            directory = admit_context_intent(
                directory, intent, MessageId(f"intent-{owner}")
            )
            entry = directory.entries[-1]
            opened = await contexts.ensure_context(entry)
            directory = acknowledge_context_ready(
                directory, owner, entry.provisioning_message_id, opened
            )

        async def admit(owner: ContextId, run_id: RunId, *, from_parent: bool):
            state = await contexts.snapshot(owner)
            root = await contexts.snapshot(parent)
            lineage = ContextLineage(
                nodes=(root.record, state.record) if from_parent else (state.record,)
            )
            command = Command(
                command_id=CommandId(f"admit-{run_id}"),
                name=ADMIT_RUN,
                data=AdmitRun(
                    invocation=RunInvocation(
                        context_id=owner,
                        run_id=run_id,
                        operation_id=OperationId(f"invoke-{run_id}"),
                    ),
                    lineage=lineage,
                    configuration=resolve_context(lineage),
                    responsible=responsible_descriptor(owner),
                    message_id=MessageId(f"admitted-{run_id}"),
                    occurred_at=OccurredAt(2),
                    source=source,
                    system_recovery_ceiling=3,
                ),
            )
            receipt = await contexts.submit(
                owner, command, deadline=create_local_deadline(5)
            )
            assert (
                await contexts.submit(owner, command, deadline=create_local_deadline(5))
                == receipt
            )

        await admit(parent, RunId("parent-run"), from_parent=False)
        start_id = CommandId("start-parent-run")
        await contexts.submit(
            parent,
            Command(
                command_id=start_id,
                name=START_RUN,
                data=StartRun(
                    context_id=parent,
                    run_id=RunId("parent-run"),
                    message_id=MessageId("parent-run-started"),
                    occurred_at=OccurredAt(2),
                    source=source,
                    opening_facts=RunOpeningFacts(),
                    opening_brief_message_ids=opening_brief_message_ids(start_id),
                ),
            ),
            deadline=create_local_deadline(5),
        )
        parent_state = await contexts.snapshot(parent)
        parent_run = run_by_id(parent_state, RunId("parent-run"))
        lane = pending_lane_from(contexts.artifacts_for(parent).message_definitions)
        await contexts.submit(
            parent,
            Command(
                command_id=CommandId("start-parent-step"),
                name=START_STEP,
                data=StartStep(
                    context_id=parent,
                    run_id=RunId("parent-run"),
                    step_id=StepId("parent-step"),
                    seq=StepSeq(0),
                    attempt=parent_run.attempt,
                    inbox_message_ids=pending_inbox_ids_for_mode(
                        parent_state, parent_run, StepMode.NORMAL, lane
                    ),
                    wake_message_ids=next_step_wake_message_ids(
                        parent_state,
                        parent_run,
                        lane,
                        contexts.artifacts_for(parent).message_definitions,
                    ),
                    message_id=MessageId("parent-step-started"),
                    occurred_at=OccurredAt(2),
                    source=source,
                ),
            ),
            deadline=create_local_deadline(5),
        )
        await admit(child, RunId("child-one"), from_parent=True)
        await admit(child, RunId("child-two"), from_parent=True)
        before = await contexts.snapshot(child)
        channel_id = parent_context_channel_id(child, parent)
        assert before.communication.is_member(channel_id, context_endpoint_id(parent))
        assert before.communication.is_member(channel_id, context_endpoint_id(child))
        posted = Command(
            command_id=CommandId("ambiguous-parent-message"),
            name=POST_MESSAGE,
            data=PostCommunicationMessage(
                channel_id=channel_id,
                sender_endpoint_id=context_endpoint_id(parent),
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text="Which invocation should answer?"
                ),
                addressing=MessageAddressing.DIRECTED,
                attachments=(),
                message_id=MessageId("ambiguous-parent-input"),
                occurred_at=OccurredAt(3),
                reply_to=None,
                origin=CommunicationOrigin(
                    context_id=parent,
                    run_id=RunId("parent-run"),
                    step_id=StepId("parent-step"),
                ),
            ),
        )
        receipt = await contexts.submit(
            child, posted, deadline=create_local_deadline(5)
        )
        committed = await contexts.snapshot(child)
        assert len(committed.runs) == 2
        assert len(committed.conversation_inputs) == 1
        assert committed.conversation_inputs[0].assigned_run_id is None
        assert committed.inbox.deliveries == before.inbox.deliveries
        assert len(committed.inbox.frames) == 1
        assert committed.log_position == receipt.last_position
        assert (
            await contexts.submit(child, posted, deadline=create_local_deadline(5))
            == receipt
        )
        assert await contexts.snapshot(child) == committed
    async with supervisor().running() as recovered:
        assert await recovered.snapshot(child) == committed
        parent_state = await recovered.snapshot(parent)
        assert (
            run_by_id(parent_state, RunId("parent-run")).invocation.context_id == parent
        )
    await activity.aclose()
