"""IM activation traverses its recorded native operation and canonical Channel family."""

from pathlib import Path

import pytest
from helpers.native_im_run import (
    NativeCallPorts,
    NativeIMRuntime,
    native_im_run,
)
from helpers.prepared_communication import prepared_provider_call
from perdura.abi.context import ContextRevision
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    IMDiscoveredSession,
    gateway_profile_id,
)
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
)
from perdura.abi.tool.handle_ready import IMActivationIdentity
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.plugins.builtin.im.execution_provider import (
    IMExecutionProvider,
)
from perdura.primitive.identities import (
    ContextId,
    OperationId,
)


class _IMContext(NativeCallPorts):
    def __init__(self, executor, sessions) -> None:
        super().__init__(executor)
        self.gateway_sessions = sessions
        self.im_operations = None

    def account(self, profile):
        return _account(self.gateway_sessions, profile)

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


def _account(sessions, profile):
    del sessions
    return MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=profile.owner,
        platform=profile.platform,
        profile_name=profile.connection_name,
        account_identity="synthetic-sdk-sender",
        service_identity="https://synthetic-im.example.test",
    )


async def _discovered(runtime: NativeIMRuntime, connection: str) -> GatewayProfile:
    """A profile of this Context with one chat, which the Context may write to."""

    owner = IMProfileOwner.context(runtime.context_id)
    profile = GatewayProfile(
        profile_id=gateway_profile_id(owner, "telegram", connection),
        owner=owner,
        platform="telegram",
        connection_name=connection,
    )
    await runtime.configure(profile, chat_id="chat-1")
    account = _account(runtime.sessions, profile)
    peer = MessagingCounterpartPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        account=account,
        counterpart_kind=MessagingCounterpartKind.CHAT,
        counterpart_id="chat-1",
    )
    await runtime.permit(account, peer)
    return profile


class _NoGatewaySpecs:
    def require_gateway_spec(self, platform):
        raise AssertionError("Activation must use its admitted profile")

    def list_gateway_specs(self):
        return ()


_ARGUMENTS = {
    "platform": "telegram",
    "name": "main",
    "chat_id": "chat-1",
    "greeting": "Ready to chat.",
}


@pytest.mark.anyio
async def test_activation_uses_recorded_external_operation_before_internal_attach(
    tmp_path: Path,
):
    async with native_im_run(tmp_path) as runtime:
        await _discovered(runtime, "main")
        opened_channels = len((await runtime.view()).channels)
        executor = await runtime.executor(
            "im.activate_for_context", dict(_ARGUMENTS), "activate"
        )

        address = await prepared_provider_call(
            IMExecutionProvider(_NoGatewaySpecs()),
            _ARGUMENTS,
            _IMContext(executor, runtime.sessions),
        )

        view = await runtime.view()
        activation = view.operation(OperationId(str(address["operation_id"])))
        assert activation.outcome is None
        assert activation.result is None
        identity = IMActivationIdentity.model_validate(
            activation.request.arguments["identity"]
        )
        assert identity.delivery is not None
        assert identity.delivery.channel_id
        assert identity.delivery.session_id == "chat-1"
        assert any(
            send.message_id == identity.delivery.message_id for send in view.sends
        )
        assert len(view.channels) == opened_channels + 1

        retried = await prepared_provider_call(
            IMExecutionProvider(_NoGatewaySpecs()),
            _ARGUMENTS,
            _IMContext(executor, runtime.sessions),
        )

        assert retried["operation_id"] != address["operation_id"]
        after = await runtime.view()
        assert (after.channels, after.messages) == (view.channels, view.messages)


@pytest.mark.anyio
@pytest.mark.parametrize("platform,name", [("feishu", "main"), ("telegram", "other")])
async def test_activation_rejects_session_from_another_recorded_profile(
    tmp_path: Path, platform: str, name: str
):
    async with native_im_run(tmp_path) as runtime:
        executor = await runtime.executor(
            "im.activate_for_context", dict(_ARGUMENTS), "activate"
        )
        before = await runtime.view()

        with pytest.raises(ContextAccessDenied):
            await executor.messaging.attach_im_session_for_activation(
                _ARGUMENTS,
                session=IMDiscoveredSession(
                    platform=platform,
                    name=name,
                    session_id="chat-1",
                    title="",
                    display_name="",
                ),
                account=MessagingAccountPermissionObject(
                    instance_id=LOCAL_INSTANCE_ID,
                    owner=IMProfileOwner.context(executor.call.context_id),
                    platform="telegram",
                    profile_name="main",
                    account_identity="synthetic-sdk-sender",
                    service_identity="https://synthetic-im.example.test",
                ),
                ctx=NativeCallPorts(executor),
            )

        assert (await runtime.view()).position == before.position
        assert runtime.context_commands == []


@pytest.mark.anyio
async def test_activation_rejects_changed_arguments_through_actual_provider(
    tmp_path: Path,
):
    async with native_im_run(tmp_path) as runtime:
        await _discovered(runtime, "changed")
        executor = await runtime.executor(
            "im.activate_for_context",
            {**_ARGUMENTS, "name": "original"},
            "activate",
        )
        before = await runtime.view()

        with pytest.raises(ContextAccessDenied):
            await prepared_provider_call(
                IMExecutionProvider(_NoGatewaySpecs()),
                {**_ARGUMENTS, "name": "changed"},
                _IMContext(executor, runtime.sessions),
            )

        after = await runtime.view()
        assert (after.channels, after.messages) == (before.channels, before.messages)
        assert not any(
            record.request.name == "im.activation" for record in after.operations
        )
