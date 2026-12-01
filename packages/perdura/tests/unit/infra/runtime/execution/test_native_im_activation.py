"""IM activation traverses its recorded native operation and canonical Channel family."""

from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
from helpers.native_run_operation_boundary import (
    NativeProviderContext,
    NativeRunOperationBoundary,
)
from helpers.plugin_acquisition_context import CurrentLineage
from helpers.prepared_communication import prepared_provider_call
from perdura.abi.context import ContextRevision
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.endpoint import im_session_endpoint_id, parse_endpoint_id
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewaySession,
    GatewaySessionId,
    IMDiscoveredSession,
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
from perdura.abi.tool.handle_ready import IMActivationIdentity
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.infra.runtime.execution.run_gateway_session_admission import (
    RunGatewaySessionAdmission,
)
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    RuntimeGatewaySessionProjection,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.execution.directives import RunActivation
from perdura.plugins.builtin.im.execution_provider import (
    IMExecutionProvider,
)
from perdura.primitive.identities import ContextId, OperationId, RunId


@dataclass
class _RunSessions(RuntimeGatewaySessionProjection):
    context_id: ContextId = field(default_factory=lambda: ContextId("long-context"))
    run_id: RunId = field(default_factory=lambda: RunId("run-0"))


@dataclass
class _IMContext(NativeProviderContext):
    gateway_sessions: _RunSessions
    im_operations: object = None

    def account(self, profile):
        return MessagingAccountPermissionObject(
            instance_id=self.instance_id,
            owner=profile.owner,
            platform=profile.platform,
            profile_name=profile.connection_name,
            account_identity="synthetic-sdk-sender",
            service_identity="https://synthetic-im.example.test",
        )

    def __post_init__(self):
        boundary = self.run_owned_operations.contexts
        source = CurrentLineage(boundary.state.record)
        source.grant(
            *(
                PermissionRequirement(
                    object=self.account(profile), level=PermissionLevel.READ_WRITE
                )
                for profile in self.gateway_sessions.profiles()
            )
        )
        source.grant(
            *(
                PermissionRequirement(
                    object=MessagingCounterpartPermissionObject(
                        instance_id=self.instance_id,
                        account=self.account(profile),
                        counterpart_kind=MessagingCounterpartKind.CHAT,
                        counterpart_id=_session_id(session),
                    ),
                    level=PermissionLevel.READ_WRITE,
                )
                for profile in self.gateway_sessions.profiles()
                for session in self.gateway_sessions.sessions(
                    platform=profile.platform, connection_name=profile.connection_name
                )
            )
        )
        boundary.state = boundary.state.model_copy(update={"record": source.record})

    async def resolve_runtime_config(self, plugin_name):
        profiles = tuple(
            profile
            for profile in self.gateway_sessions.profiles()
            if profile.platform == plugin_name
        )
        return ProjectedRuntimeConfigService(
            payload={
                "profiles": [
                    {
                        "name": profile.connection_name,
                        "enabled": True,
                        "account_identity": {
                            "principal": self.account(profile).account_identity,
                            "service": self.account(profile).service_identity,
                        },
                    }
                    for profile in profiles
                ]
            },
            secret_value_reader=lambda: {},
            value_sources=tuple(
                PluginConfigValueSource(
                    field_name="profiles",
                    entry_key=profile.connection_name,
                    owner_kind=profile.owner.scope,
                    context_origin=ContextRevision(
                        context_id=ContextId(profile.owner.owner_id), revision=0
                    )
                    if profile.owner.scope is OwnerScopeKind.CONTEXT
                    else None,
                )
                for profile in profiles
            ),
        )


class _NoGatewaySpecs:
    def require_gateway_spec(self, platform):
        raise AssertionError("Activation must use its admitted profile")

    def list_gateway_specs(self):
        return ()


@pytest.mark.anyio
async def test_activation_uses_recorded_external_operation_before_internal_attach(
    tmp_path: Path,
):
    boundary = NativeRunOperationBoundary(tmp_path)
    arguments = {
        "platform": "telegram",
        "name": "main",
        "chat_id": "chat-1",
        "greeting": "Ready to chat.",
    }
    executor = boundary.executor(
        "im.activate_for_context", arguments, operation_id=OperationId("activate")
    )
    owner = IMProfileOwner.context(executor.context_id)
    profile = GatewayProfile(
        profile_id=gateway_profile_id(owner, "telegram", "main"),
        owner=owner,
        platform="telegram",
        connection_name="main",
    )
    session = GatewaySession(
        session_id=GatewaySessionId(
            str(im_session_endpoint_id("telegram", "main", "chat-1"))
        ),
        profile_id=profile.profile_id,
        platform="telegram",
        connection_name="main",
    )
    sessions = _RunSessions(
        profiles_by_id={profile.profile_id: profile},
        sessions_by_id={session.session_id: session},
    )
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

    address = await prepared_provider_call(
        IMExecutionProvider(_NoGatewaySpecs()),
        arguments,
        _IMContext(executor, sessions),
    )

    activation = boundary.state.operations.require(
        OperationId(str(address["operation_id"]))
    )
    assert activation.outcome is None
    assert activation.result is None
    identity = IMActivationIdentity.model_validate(
        activation.request.arguments["identity"]
    )
    assert identity.delivery is not None
    assert identity.delivery.channel_id
    assert identity.delivery.session_id == "chat-1"
    assert any(
        record.message_id == identity.delivery.message_id
        for record in boundary.state.delivery.deliveries
    )
    assert len(boundary.state.communication.channels) == 2

    communication = boundary.state.communication
    retried = await prepared_provider_call(
        IMExecutionProvider(_NoGatewaySpecs()),
        arguments,
        _IMContext(executor, sessions),
    )

    assert retried["operation_id"] != address["operation_id"]
    assert boundary.state.communication == communication


@pytest.mark.anyio
@pytest.mark.parametrize("platform,name", [("feishu", "main"), ("telegram", "other")])
async def test_activation_rejects_session_from_another_recorded_profile(
    tmp_path: Path, platform: str, name: str
):
    boundary = NativeRunOperationBoundary(tmp_path)
    arguments = {
        "platform": "telegram",
        "name": "main",
        "chat_id": "chat-1",
        "greeting": "Ready to chat.",
    }
    executor = boundary.executor(
        "im.activate_for_context", arguments, operation_id=OperationId("activate")
    )
    before = boundary.state

    with pytest.raises(ContextAccessDenied):
        await executor.attach_im_session_for_activation(
            arguments,
            session=IMDiscoveredSession(
                platform=platform,
                name=name,
                session_id="chat-1",
                title="",
                display_name="",
            ),
            account=MessagingAccountPermissionObject(
                instance_id=boundary.family.instance_id,
                owner=IMProfileOwner.context(executor.context_id),
                platform="telegram",
                profile_name="main",
                account_identity="synthetic-sdk-sender",
                service_identity="https://synthetic-im.example.test",
            ),
            ctx=NativeProviderContext(executor),
        )

    assert boundary.state == before
    assert boundary.commands == []


@pytest.mark.anyio
async def test_activation_rejects_changed_arguments_through_actual_provider(
    tmp_path: Path,
):
    boundary = NativeRunOperationBoundary(tmp_path)
    executor = boundary.executor(
        "im.activate_for_context",
        {
            "platform": "telegram",
            "name": "original",
            "chat_id": "chat-1",
            "greeting": "Ready to chat.",
        },
        operation_id=OperationId("activate"),
    )
    profile = GatewayProfile(
        profile_id=gateway_profile_id(
            IMProfileOwner.context(executor.context_id), "telegram", "changed"
        ),
        owner=IMProfileOwner.context(executor.context_id),
        platform="telegram",
        connection_name="changed",
    )
    session = GatewaySession(
        session_id=GatewaySessionId(
            str(im_session_endpoint_id("telegram", "changed", "chat-1"))
        ),
        profile_id=profile.profile_id,
        platform="telegram",
        connection_name="changed",
    )
    sessions = _RunSessions(
        profiles_by_id={profile.profile_id: profile},
        sessions_by_id={session.session_id: session},
    )
    before = boundary.state.communication

    with pytest.raises(ContextAccessDenied):
        await prepared_provider_call(
            IMExecutionProvider(_NoGatewaySpecs()),
            {
                "platform": "telegram",
                "name": "changed",
                "chat_id": "chat-1",
                "greeting": "Ready to chat.",
            },
            _IMContext(executor, sessions),
        )

    assert boundary.state.communication == before
    assert not any(
        record.request.name == "im.activation"
        for record in boundary.state.operations.operations
    )


def _session_id(session: GatewaySession) -> str:
    endpoint = parse_endpoint_id(str(session.session_id))
    assert endpoint is not None and endpoint.session
    return endpoint.session
