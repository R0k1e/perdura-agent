"""A setup person's incoming message retains the actual transport authority."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from perdura.abi.context import ContextRevision
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.gateway import (
    GatewayProfile,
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
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import OperationId

from helpers.native_im_run import NativeCallPorts, native_im_run

SETUP_PERSON = "setup-person"
SETUP_PRINCIPAL = "admitted-bot"
SETUP_SERVICE = "https://messaging.example.test"


class SetupContext(NativeCallPorts):
    def __init__(self, executor, account: MessagingAccountPermissionObject) -> None:
        super().__init__(executor)
        self.account = account

    async def resolve_runtime_config(self, plugin_name: str):
        return ProjectedRuntimeConfigService(
            payload={
                "profiles": [
                    {
                        "name": self.account.profile_name,
                        "enabled": True,
                        "setup_principal": SETUP_PERSON,
                        "account_identity": {
                            "principal": self.account.account_identity,
                            "service": self.account.service_identity,
                        },
                    }
                ]
            },
            secret_value_reader=lambda: {},
            value_sources=(
                PluginConfigValueSource(
                    field_name="profiles",
                    entry_key=self.account.profile_name,
                    owner_kind=OwnerScopeKind.CONTEXT,
                    context_origin=ContextRevision(
                        context_id=self.context_id, revision=0
                    ),
                ),
            ),
        )


@asynccontextmanager
async def waiting_setup(tmp_path: Path) -> AsyncIterator[tuple]:
    """A call that activates a connection and waits for its setup person."""

    arguments = {
        "platform": "telegram",
        "name": "main",
        "chat_id": None,
        "greeting": "Connection ready.",
    }
    async with native_im_run(tmp_path) as runtime:
        executor = await runtime.executor(
            "im.activate_for_context", dict(arguments), "setup-activation"
        )
        account = MessagingAccountPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            owner=IMProfileOwner.context(runtime.context_id),
            platform="telegram",
            profile_name="main",
            account_identity=SETUP_PRINCIPAL,
            service_identity=SETUP_SERVICE,
        )
        context = SetupContext(executor, account)
        await runtime.permit(
            account,
            MessagingCounterpartPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                account=account,
                counterpart_kind=MessagingCounterpartKind.CHAT,
                counterpart_id=SETUP_PERSON,
            ),
        )
        correlation = await executor.messaging.post_setup_person_greeting(
            arguments,
            person=SETUP_PERSON,
            account=account,
            ctx=context,
            activation_id=OperationId("setup-activation-handle"),
        )
        await executor.submit_handle_operation(
            HandleOperationSubmission(
                operation_id=OperationId("setup-activation-handle"),
                identity=IMActivationIdentity(
                    activation_id="setup",
                    platform="telegram",
                    name="main",
                    delivery=correlation,
                ),
                operation="im.activation",
                timeout_seconds=None,
            )
        )
        profile = GatewayProfile(
            profile_id=gateway_profile_id(
                account.owner, account.platform, account.profile_name
            ),
            owner=account.owner,
            platform=account.platform,
            connection_name=account.profile_name,
        )
        sessions = RuntimeGatewaySessionProjection(
            profiles_by_id={profile.profile_id: profile}
        )
        ingress = CommunicationIngressService(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=None,
            sessions=sessions,
            owner_context_id=runtime.context_id,
        )
        yield runtime, ingress, profile
