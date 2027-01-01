"""Inbound discovery never substitutes for an explicitly selected IM activation.

Ingress records the real discovered peer. A new Agent call binds that exact peer;
only an actually owned activation Handle can be cancelled.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from helpers.instance_rows import instance_rows
from helpers.native_im_run import NativeCallPorts, NativeIMRuntime, native_im_run
from helpers.prepared_communication import prepared_provider_call
from perdura.abi.context import ContextRevision
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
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
)
from perdura.abi.tool.handle_ready import (
    HandleOperationSubmission,
    IMActivationIdentity,
)
from perdura.app.gateway_ingress_use_cases import CommunicationIngressService
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    RuntimeGatewaySessionProjection,
)
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID, InstanceRows
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.plugins.builtin.im.execution_provider import IMExecutionProvider
from perdura.primitive.identities import ContextId, OperationId, RunId


@dataclass
class _CodeSessions(RuntimeGatewaySessionProjection):
    context_id: ContextId = field(default_factory=lambda: ContextId(""))
    run_id: RunId | None = None


class _NoGreeting:
    async def greet_setup_person(
        self, *, platform: str, name: str, person: str, text: str
    ) -> IMDirectConversation | None:
        del platform, name, person, text
        return None


class _IMContext(NativeCallPorts):
    def __init__(self, executor, sessions) -> None:
        super().__init__(executor)
        self.gateway_sessions = sessions
        self.im_operations = _NoGreeting()

    async def resolve_runtime_config(self, plugin_name):
        if plugin_name != "telegram":
            raise LookupError("This activation fixture admitted only telegram")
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


class _ContextOnly:
    """Ingress over one real Context beside an Instance that holds nothing."""

    def __init__(self, runtime: NativeIMRuntime) -> None:
        self._runtime = runtime

    @property
    def state(self) -> InstanceRows:
        return instance_rows(settings=InstanceSettingsState())

    def __getattr__(self, member: str) -> object:
        return getattr(self._runtime, member)

    async def read_instance_command_receipt(self, command_id):
        return None

    def context_ids(self) -> tuple[ContextId, ...]:
        return (self._runtime.context_id,)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        raise AssertionError(f"ingress committed an Instance command {command.name}")


_ARGUMENTS = {
    "platform": "telegram",
    "name": "main",
    "chat_id": "chat-1",
    "greeting": "The connection is ready.",
}


@asynccontextmanager
async def _pending_activation(tmp_path: Path) -> AsyncIterator[tuple]:
    async with native_im_run(tmp_path) as runtime:
        owner = IMProfileOwner.context(runtime.context_id)
        profile = GatewayProfile(
            profile_id=gateway_profile_id(owner, "telegram", "main"),
            owner=owner,
            platform="telegram",
            connection_name="main",
        )
        account = MessagingAccountPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            owner=owner,
            platform="telegram",
            profile_name="main",
            account_identity="synthetic-bot",
            service_identity="https://telegram.example.test",
        )
        await runtime.permit(
            account,
            MessagingCounterpartPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                account=account,
                counterpart_kind=MessagingCounterpartKind.CHAT,
                counterpart_id="chat-1",
            ),
        )
        runtime.sessions = _CodeSessions(
            profiles_by_id={profile.profile_id: profile},
            context_id=runtime.context_id,
        )
        yield runtime, runtime.sessions, profile


def _ingress(runtime, sessions) -> CommunicationIngressService:
    return CommunicationIngressService(
        _ContextOnly(runtime),
        sessions=sessions,
        owner_context_id=runtime.context_id,
        approval_grants=HostApprovalGrants(),
        always_allow=None,
    )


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


async def _activation(runtime, address: dict[str, object]):
    return (await runtime.view()).operation(OperationId(str(address["operation_id"])))


async def _activations(runtime):
    return tuple(
        record
        for record in (await runtime.view()).operations
        if record.request.name == "im.activation"
    )


@pytest.mark.anyio
async def test_first_discovery_requires_a_new_explicit_activation_call(
    tmp_path: Path,
) -> None:
    async with _pending_activation(tmp_path) as (runtime, sessions, profile):
        provider = IMExecutionProvider(_NoGatewaySpecs())
        executor = await runtime.executor(
            "im.activate_for_context", dict(_ARGUMENTS), "activate"
        )
        with pytest.raises(ValueError):
            await prepared_provider_call(
                provider, _ARGUMENTS, _IMContext(executor, sessions)
            )
        assert not await _activations(runtime)
        ingress = _ingress(runtime, sessions)
        # This Context-only composition cannot preserve input in the Instance owner.
        with pytest.raises(InboundEventRefused):
            await ingress.ingest_provider_event(profile, _first_message())
        assert sessions.sessions(platform="telegram", connection_name="main")
        assert not await _activations(runtime)

        executor = await runtime.executor(
            "im.activate_for_context", dict(_ARGUMENTS), "explicit-after-discovery"
        )
        address = await prepared_provider_call(
            provider, _ARGUMENTS, _IMContext(executor, sessions)
        )
        activation = await _activation(runtime, address)
        assert activation.outcome is None
        assert activation.result is None
        identity = IMActivationIdentity.model_validate(
            activation.request.arguments["identity"]
        )
        assert identity.delivery is not None
        assert identity.delivery.session_id == "chat-1"
        [delivery] = [
            send
            for send in (await runtime.view()).open_sends
            if send.message_id == identity.delivery.message_id
        ]
        assert delivery.operation.phase is OperationPhase.REQUEST_COMMITTED
        assert delivery.delivery.attempts == 0
        routed = await ingress.ingest_provider_event(
            profile,
            _first_message().model_copy(update={"message_id": "provider-message-2"}),
        )
        assert routed is not None and routed.route_count == 1
        landed = [
            message
            for message in (await runtime.view()).messages
            if isinstance(message.content, TextMessageContent)
            and message.content.text == "hello"
        ]
        assert len(landed) == 1
        assert landed[0].channel_id == identity.delivery.channel_id
        assert (await _activation(runtime, address)).outcome is None


@pytest.mark.anyio
async def test_cancelling_an_owned_handle_does_not_attach_a_later_discovery(
    tmp_path: Path,
) -> None:
    async with _pending_activation(tmp_path) as (runtime, sessions, profile):
        executor = await runtime.executor(
            "im.activate_for_context", dict(_ARGUMENTS), "activate"
        )
        identity = IMActivationIdentity(
            activation_id="owned-activation", platform="telegram", name="main"
        )
        operation_id = OperationId(
            f"handle:im-activation:{runtime.context_id}:owned-activation"
        )
        await executor.submit_handle_operation(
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
        canceller = await runtime.executor(
            "im.activation.cancel", cancel_arguments, "cancel"
        )
        await prepared_provider_call(
            IMExecutionProvider(_NoGatewaySpecs()),
            cancel_arguments,
            _IMContext(canceller, sessions),
        )
        cancelled = await _activation(runtime, address)
        assert cancelled.outcome is OperationOutcome.CANCELLED
        channels_before = (await runtime.view()).channels
        with pytest.raises(InboundEventRefused):
            await _ingress(runtime, sessions).ingest_provider_event(
                profile, _first_message()
            )
        cancelled = await _activation(runtime, address)
        assert cancelled.outcome is OperationOutcome.CANCELLED
        assert (await runtime.view()).channels == channels_before
