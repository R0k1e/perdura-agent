"""Inbound discovery never substitutes for an explicitly selected IM activation.

Ingress records the real discovered peer. A new Agent call binds that exact peer;
only an actually owned activation Handle can be cancelled.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.native_run_operation_boundary import (
    NativeProviderContext,
    NativeRunOperationBoundary,
)
from helpers.plugin_acquisition_context import CurrentLineage
from helpers.prepared_communication import prepared_provider_call
from perdura.abi.context import ContextRevision
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    IMAccountPermissionIdentity,
    IMChatType,
    IMDirectConversation,
    IMEvent,
    InboundEventRefused,
    gateway_profile_id,
)
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.tool.handle_ready import (
    HandleOperationSubmission,
    IMActivationIdentity,
)
from perdura.app.gateway_ingress_use_cases import CommunicationIngressService
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.infra.runtime.execution.run_gateway_session_admission import (
    RunGatewaySessionAdmission,
)
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    RuntimeGatewaySessionProjection,
)
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.models import DeliveryPhase
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.plugins.builtin.im.execution_provider import IMExecutionProvider
from perdura.primitive.identities import ContextId, OccurredAt, OperationId, RunId


@dataclass
class _RunSessions(RuntimeGatewaySessionProjection):
    context_id: ContextId = field(default_factory=lambda: ContextId("long-context"))
    run_id: RunId = field(default_factory=lambda: RunId("run-0"))


class _NoGreeting:
    async def greet_setup_person(
        self, *, platform: str, name: str, person: str, text: str
    ) -> IMDirectConversation | None:
        del platform, name, person, text
        return None


@dataclass
class _IMContext(NativeProviderContext):
    gateway_sessions: _RunSessions
    im_operations: _NoGreeting = field(default_factory=_NoGreeting)

    def __post_init__(self):
        boundary = self.run_owned_operations.contexts
        account = MessagingAccountPermissionObject(
            instance_id=self.instance_id,
            owner=IMProfileOwner.context(self.context_id),
            platform="telegram",
            profile_name="main",
            account_identity="synthetic-bot",
            service_identity="https://telegram.example.test",
        )
        peer = MessagingCounterpartPermissionObject(
            instance_id=self.instance_id,
            account=account,
            counterpart_kind=MessagingCounterpartKind.CHAT,
            counterpart_id="chat-1",
        )
        source = CurrentLineage(boundary.state.record)
        source.grant(
            *(
                PermissionRequirement(object=target, level=PermissionLevel.READ_WRITE)
                for target in (account, peer)
            )
        )
        boundary.state = boundary.state.model_copy(update={"record": source.record})

    async def resolve_runtime_config(self, plugin_name):
        if plugin_name != "telegram":
            return await super().resolve_runtime_config(plugin_name)
        return ProjectedRuntimeConfigService(
            payload={
                "profiles": [
                    {
                        "name": "main",
                        "enabled": True,
                        "account_identity": {
                            "principal": "synthetic-bot",
                            "service": "https://telegram.example.test",
                        },
                    }
                ]
            },
            secret_value_reader=lambda: {},
            value_sources=(
                PluginConfigValueSource(
                    field_name="profiles",
                    entry_key="main",
                    owner_kind=OwnerScopeKind.CONTEXT,
                    context_origin=ContextRevision(
                        context_id=self.context_id, revision=0
                    ),
                ),
            ),
        )


class _NoGatewaySpecs:
    def require_gateway_spec(self, platform):
        raise AssertionError("Activation must use its admitted profile")

    def list_gateway_specs(self):
        return ()


@dataclass
class _IngressRuntime:
    """Ingress over the boundary's one real Context reducer."""

    boundary: NativeRunOperationBoundary

    @property
    def state(self) -> InstanceState:
        return InstanceState(settings=InstanceSettingsState())

    async def read_instance_command_receipt(self, command_id):
        return None

    def context_ids(self) -> tuple[ContextId, ...]:
        return (self.boundary.state.record.context_id,)

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return self.boundary.resident_state(context_id)

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    def command_time(self) -> OccurredAt:
        return OccurredAt(30.0)

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        del context_id, deadline
        return await self.boundary.family.submit(command)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        raise AssertionError(f"ingress committed an Instance command {command.name}")


_ARGUMENTS = {
    "platform": "telegram",
    "name": "main",
    "chat_id": "chat-1",
    "greeting": "The connection is ready.",
}


def _pending_activation(
    tmp_path: Path,
) -> tuple[NativeRunOperationBoundary, _RunSessions, GatewayProfile, _IMContext]:
    boundary = NativeRunOperationBoundary(tmp_path)
    executor = boundary.executor(
        "im.activate_for_context", _ARGUMENTS, operation_id=OperationId("activate")
    )
    owner = IMProfileOwner.context(executor.context_id)
    profile = GatewayProfile(
        profile_id=gateway_profile_id(owner, "telegram", "main"),
        owner=owner,
        platform="telegram",
        connection_name="main",
    )
    sessions = _RunSessions(profiles_by_id={profile.profile_id: profile})
    run = boundary.state.run(executor.run_id)
    executor = replace(
        executor,
        services=replace(
            executor.services,
            im_admission=RunGatewaySessionAdmission(
                RunActivation(
                    file_policy=CurrentFilePolicy(
                        instance_id=boundary.family.instance_id,
                        context_id=boundary.state.record.context_id,
                        goal_epoch=boundary.state.record.permission_goal_epoch,
                        lineage=ContextLineage(nodes=(boundary.state.record,)),
                    ),
                    goal_signature=boundary.state.record.goal_signature,
                    run=run,
                    attempt=run.attempt,
                    settings=run.configuration.settings,
                ),
                sessions,
            ),
        ),
    )
    boundary.template = replace(boundary.template, services=executor.services)
    return boundary, sessions, profile, _IMContext(executor, sessions)


def _first_message() -> IMEvent:
    return IMEvent(
        chat_id="chat-1",
        sender_id="user-1",
        sender_name="Alice",
        display_name="Alice",
        text="hello",
        message_id="provider-message-1",
        chat_type=IMChatType.DIRECT,
        source_account_identity=IMAccountPermissionIdentity(
            principal="synthetic-bot", service="https://telegram.example.test"
        ),
        raw={},
    )


def _activation(boundary: NativeRunOperationBoundary, address: dict[str, object]):
    return boundary.state.operations.require(OperationId(str(address["operation_id"])))


@pytest.mark.anyio
async def test_first_discovery_requires_a_new_explicit_activation_call(
    tmp_path: Path,
) -> None:
    boundary, sessions, profile, context = _pending_activation(tmp_path)
    provider = IMExecutionProvider(_NoGatewaySpecs())
    with pytest.raises(ValueError):
        await prepared_provider_call(provider, _ARGUMENTS, context)
    assert not any(
        record.request.name == "im.activation"
        for record in boundary.state.operations.operations
    )
    ingress = CommunicationIngressService(
        _IngressRuntime(boundary),
        sessions=sessions,
        owner_context_id=boundary.state.record.context_id,
        approval_grants=HostApprovalGrants(),
    )
    # This Context-only composition cannot preserve input in the Instance owner.
    with pytest.raises(InboundEventRefused):
        await ingress.ingest_provider_event(profile, _first_message())
    assert sessions.sessions(platform="telegram", connection_name="main")
    assert not any(
        record.request.name == "im.activation"
        for record in boundary.state.operations.operations
    )

    executor = boundary.executor(
        "im.activate_for_context",
        _ARGUMENTS,
        operation_id=OperationId("explicit-after-discovery"),
    )
    address = await prepared_provider_call(
        provider, _ARGUMENTS, _IMContext(executor, sessions)
    )
    activation = _activation(boundary, address)
    assert activation.outcome is None
    assert activation.result is None
    identity = IMActivationIdentity.model_validate(
        activation.request.arguments["identity"]
    )
    assert identity.delivery is not None
    assert identity.delivery.session_id == "chat-1"
    [delivery] = [
        record
        for record in boundary.state.delivery.deliveries
        if record.message_id == identity.delivery.message_id
    ]
    assert delivery.phase is DeliveryPhase.PENDING
    assert delivery.completed_attempts == 0
    routed = await ingress.ingest_provider_event(
        profile,
        _first_message().model_copy(update={"message_id": "provider-message-2"}),
    )
    assert routed is not None and routed.route_count == 1
    landed = [
        message
        for message in boundary.state.communication.messages
        if isinstance(message.content, TextMessageContent)
        and message.content.text == "hello"
    ]
    assert len(landed) == 1
    assert landed[0].channel_id == identity.delivery.channel_id
    assert _activation(boundary, address).outcome is None


@pytest.mark.anyio
async def test_cancelling_an_owned_handle_does_not_attach_a_later_discovery(
    tmp_path: Path,
) -> None:
    boundary, sessions, profile, context = _pending_activation(tmp_path)
    identity = IMActivationIdentity(
        activation_id="owned-activation", platform="telegram", name="main"
    )
    operation_id = OperationId(
        f"handle:im-activation:{context.context_id}:owned-activation"
    )
    await context.run_owned_operations.submit_handle_operation(
        HandleOperationSubmission(
            operation_id=operation_id,
            identity=identity,
            operation="im.activation",
            timeout_seconds=None,
        )
    )
    address = {
        "operation_id": str(operation_id),
        "activation_id": identity.activation_id,
    }
    cancel_arguments = {**address, "platform": "telegram", "name": "main"}
    canceller = boundary.executor(
        "im.activation.cancel", cancel_arguments, operation_id=OperationId("cancel")
    )
    await prepared_provider_call(
        IMExecutionProvider(_NoGatewaySpecs()),
        cancel_arguments,
        _IMContext(canceller, sessions),
    )
    assert _activation(boundary, address).outcome is OperationOutcome.CANCELLED
    channels_before = boundary.state.communication.channels
    ingress = CommunicationIngressService(
        _IngressRuntime(boundary),
        sessions=sessions,
        owner_context_id=boundary.state.record.context_id,
        approval_grants=HostApprovalGrants(),
    )
    with pytest.raises(InboundEventRefused):
        await ingress.ingest_provider_event(profile, _first_message())
    assert _activation(boundary, address).outcome is OperationOutcome.CANCELLED
    assert boundary.state.communication.channels == channels_before
