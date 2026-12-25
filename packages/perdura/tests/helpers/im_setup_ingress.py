"""A setup person's incoming message retains the actual transport authority."""

from dataclasses import dataclass
from pathlib import Path

from perdura.abi.context import ContextRevision
from perdura.abi.execution.deadline import LocalDeadline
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
    PermissionLevel,
    PermissionRequirement,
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
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID, InstanceRows
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import ContextId, OccurredAt, OperationId

from helpers.actor_deadline import actor_test_deadline
from helpers.instance_rows import instance_rows
from helpers.native_run_operation_boundary import (
    NativeProviderContext,
    NativeRunOperationBoundary,
)
from helpers.plugin_acquisition_context import CurrentLineage

SETUP_PERSON = "setup-person"
SETUP_PRINCIPAL = "admitted-bot"
SETUP_SERVICE = "https://messaging.example.test"


@dataclass
class SetupContext(NativeProviderContext):
    account: MessagingAccountPermissionObject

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


@dataclass
class SetupIngressRuntime:
    boundary: NativeRunOperationBoundary

    @property
    def state(self) -> InstanceRows:
        return instance_rows(settings=InstanceSettingsState())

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
        return await self.boundary.family.submit(command)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        raise AssertionError("The supplied session projection owns discovery")


async def waiting_setup(tmp_path: Path):
    boundary = NativeRunOperationBoundary(tmp_path)
    arguments = {
        "platform": "telegram",
        "name": "main",
        "chat_id": None,
        "greeting": "Connection ready.",
    }
    executor = boundary.executor(
        "im.activate_for_context",
        arguments,
        operation_id=OperationId("setup-activation"),
    )
    account = MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.context(executor.context_id),
        platform="telegram",
        profile_name="main",
        account_identity=SETUP_PRINCIPAL,
        service_identity=SETUP_SERVICE,
    )
    context = SetupContext(executor, account)
    lineage = CurrentLineage(boundary.state.record)
    requirements = (
        PermissionRequirement(object=account, level=PermissionLevel.READ_WRITE),
        PermissionRequirement(
            object=MessagingCounterpartPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                account=account,
                counterpart_kind=MessagingCounterpartKind.CHAT,
                counterpart_id=SETUP_PERSON,
            ),
            level=PermissionLevel.READ_WRITE,
        ),
    )
    lineage.grant(*requirements)
    boundary.state = boundary.state.model_copy(update={"record": lineage.record})
    await context.require_permissions(requirements)
    correlation = await executor.post_setup_person_greeting(
        arguments, person=SETUP_PERSON, account=account, ctx=context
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
        SetupIngressRuntime(boundary),
        approval_grants=HostApprovalGrants(),
        always_allow=None,
        sessions=sessions,
        owner_context_id=executor.context_id,
    )
    return boundary, ingress, profile
