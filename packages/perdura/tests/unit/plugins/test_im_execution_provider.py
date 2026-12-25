from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot, builtin_registry
from helpers.direct_tool_invoker import direct_tool_invoker
from helpers.instance_rows import instance_rows
from helpers.instance_state import build_empty_instance_state
from helpers.plugin_acquisition_context import (
    CurrentLineage,
    CurrentPermissionOperations,
)
from perdura.abi.context import ContextRevision
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationRecord,
    RecordedSyscallOutcome,
    RecordedSyscallOutcomeUnknown,
    RecordedSyscallSuccess,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.channel import (
    ChannelOperation,
    IMSessionBinding,
    IMSessionBindingStatus,
    SentMessageDelivery,
    SentMessageDeliveryState,
)
from perdura.abi.plugin.configuration import PluginConfigValueSource
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMActivationNextAction,
    IMActivationPhase,
    IMActivationResult,
    IMActivationStatus,
    IMCapability,
    IMConfiguredProfileRow,
    IMDirectConversation,
    IMDiscoveredSession,
    IMMediaKind,
    IMProfileStatus,
    IMProviderSpec,
    gateway_profile_id,
)
from perdura.abi.plugin.gateway_catalog import build_setup_contract
from perdura.abi.plugin.gateway_profile_generation import (
    GatewayProfileFailureStage,
    GatewayProfileRuntimeFailure,
    RuntimeGenerationId,
)
from perdura.abi.plugin.im_activation_error import (
    im_activation_delivery_error,
    unconfirmed_greeting_action,
)
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind, PluginBinding
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.handle_ready import (
    HandleCompletion,
    HandleCompletionWithError,
    HandleOperationSubmission,
    IMActivationDelivery,
    IMActivationIdentity,
)
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.gateway_session_use_cases import GatewaySessionUseCases
from perdura.app.plugin_host.runtime_config_binding import (
    effective_context_plugin_configuration,
)
from perdura.infra.runtime.effects.driver_call import DriverCall
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextPluginConfiguration,
    ContextRecord,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.instance.gateways import (
    GatewayProfile,
    GatewaySession,
    GatewaySessionId,
    InstanceGatewayState,
)
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.plugin_configuration import (
    ValidatedPluginConfig,
    validate_plugin_config_payload,
)
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.im.execution_provider import (
    IMExecutionProvider,
)
from perdura.plugins.builtin.im.im import (
    IMConfiguredProfileHandle,
    ListConfiguredTool,
)
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
    SecretRevision,
)


@dataclass
class _Ctx:
    request: SyscallRequest
    gateway_sessions: GatewaySessionUseCases
    im_operations: _Operations
    operation_id: OperationId = field(default_factory=lambda: OperationId("op-im"))
    context_id: ContextId = field(default_factory=lambda: ContextId("context-1"))
    run_id: RunId = field(default_factory=lambda: RunId("run-1"))
    workdir: None = None
    private_root: Path = Path(".perdura")
    run_owned_operations: _RunOperations | None = None
    runtime_configs: dict[str, _RuntimeConfig] = field(default_factory=dict)

    instance_id: InstanceId = field(default_factory=lambda: InstanceId("local"))
    authorized: list[tuple] = field(default_factory=list)
    blocked: str | None = None

    def __post_init__(self):
        self.permission_source = CurrentLineage(
            ContextRecord(
                context_id=self.context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                instructions="IM provider boundary",
            )
        )
        self.permission_operations = CurrentPermissionOperations(
            ContextLivePermissions(self.context_id, self.permission_source)
        )
        self.account = MessagingAccountPermissionObject(
            instance_id=self.instance_id,
            owner=IMProfileOwner.context(self.context_id),
            platform="telegram",
            profile_name="main",
            account_identity="configured-bot",
            service_identity="https://telegram.example.test",
        )
        self.counterpart = MessagingCounterpartPermissionObject(
            instance_id=self.instance_id,
            account=self.account,
            counterpart_kind=MessagingCounterpartKind.CHAT,
            counterpart_id="chat-1",
        )
        self.permission_source.grant(
            *(
                PermissionRequirement(object=target, level=PermissionLevel.READ_WRITE)
                for target in (self.account, self.counterpart)
            )
        )

    async def require_permissions(self, requirements, *, reason="", ownership=()):
        self.authorized.append(requirements)
        if self.blocked == self.counterpart.counterpart_id:
            record = self.permission_source.record
            permissions = record.declarations.permissions.model_copy(
                update={
                    "rules": tuple(
                        rule
                        for rule in record.declarations.permissions.rules
                        if rule.object != self.counterpart
                    )
                }
            )
            self.permission_source.record = record.model_copy(
                update={
                    "declarations": record.declarations.model_copy(
                        update={"permissions": permissions}
                    )
                }
            )
        await self.permission_operations.require_permissions(
            requirements, reason=reason, ownership=ownership
        )

    async def resolve_runtime_config(self, plugin_name: str) -> _RuntimeConfig:
        return self.runtime_configs.get(plugin_name, _RuntimeConfig())


@dataclass(frozen=True)
class _RuntimeConfig:
    payload: dict[str, object] = field(default_factory=dict)
    sources: tuple[PluginConfigValueSource, ...] = ()

    def read_plugin_config_payload(self, name: str | None = None) -> dict[str, object]:
        del name
        return dict(self.payload)

    def read_secret_values(self) -> dict[str, str]:
        return {}

    def read_plugin_config_value_sources(self) -> tuple[PluginConfigValueSource, ...]:
        return self.sources


@dataclass(frozen=True)
class _GatewaySpecs:
    specs: tuple[IMProviderSpec, ...]

    def list_gateway_specs(self) -> tuple[IMProviderSpec, ...]:
        return self.specs

    def require_gateway_spec(self, platform: str) -> IMProviderSpec:
        matches = tuple(spec for spec in self.specs if spec.platform == platform)
        if len(matches) != 1:
            raise ValueError(
                "_GatewaySpecs.require_gateway_spec: expected one platform; "
                f"platform={platform!r} matches={len(matches)}"
            )
        return matches[0]


def _spec(platform: str) -> IMProviderSpec:
    return IMProviderSpec(
        platform=platform,
        connect_tool_name="connect",
        connect_description="test",
        connect_signature="test",
        delivery_policy=DeliveryPolicy(
            timeout_seconds=1.0,
            max_attempts=1,
            backoff_seconds=(),
        ),
        capabilities=frozenset(
            {IMCapability.INBOUND_EVENTS, IMCapability.OUTBOUND_SEND}
        ),
        supported_media=frozenset({IMMediaKind.IMAGE}),
    )


def _provider(*platforms: str) -> IMExecutionProvider:
    return IMExecutionProvider(
        _GatewaySpecs(tuple(_spec(platform) for platform in platforms))
    )


@dataclass
class _Runtime:
    state: InstanceRows
    submitted: list[Command] = field(default_factory=list)
    timeline: list[str] = field(default_factory=list)

    def command_time(self) -> OccurredAt:
        return OccurredAt(20.0)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.submitted.append(command)
        self.timeline.append("fact")
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=(MessageId("message-1"),),
        )


@dataclass
class _Operations:
    def account_permission_identity(self, *, platform, profile, secrets):
        return IMAccountPermissionIdentity(
            principal="configured-bot", service=f"https://{platform}.example.test"
        )

    disconnected: list[tuple[str, str]] = field(default_factory=list)
    timeline: list[str] = field(default_factory=list)
    fail_disconnect: bool = False
    # The conversation the bot opens by greeting the setup person, if any,
    # and the greetings it was asked to send.
    greeting: IMDirectConversation | None = None
    refuse_greeting: bool = False
    greeted: list[str] = field(default_factory=list)

    async def greet_setup_person(
        self, *, platform: str, name: str, person: str, text: str
    ) -> IMDirectConversation | None:
        del platform, name, text
        self.greeted.append(person)
        if self.refuse_greeting:
            raise RuntimeError("the provider refused the greeting")
        return self.greeting

    async def disconnect(self, *, platform: str, name: str) -> dict[str, object]:
        self.disconnected.append((platform, name))
        self.timeline.append("transport")
        if self.fail_disconnect:
            raise RuntimeError("transport disconnect failed")
        return {"status": "disconnected"}


@dataclass
class _RunOperations:
    calls: list[tuple[str, dict[str, object]]] = field(default_factory=list)
    # The Messages this Task owns in the session Channel, by identity, each
    # with what its provider delivery has reached. A post starts PENDING: the
    # provider has not been asked yet. A test settles one by assigning to it.
    owned: dict[str, SentMessageDeliveryState] = field(default_factory=dict)
    fail_post: bool = False
    greeting_texts: list[str] = field(default_factory=list)
    submissions: list[HandleOperationSubmission] = field(default_factory=list)
    completions: list[HandleCompletion] = field(default_factory=list)
    # This Context's recorded Handle operations, such as earlier activations.
    records: tuple[OperationRecord, ...] = ()

    def handle_operation_records(self) -> tuple[OperationRecord, ...]:
        return self.records

    async def submit_handle_operation(
        self, submission: HandleOperationSubmission
    ) -> None:
        self.submissions.append(submission)

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        self.completions.append(completion)

    # Whether the executor finds the session bound to this Task.
    session_binding: IMSessionBinding = field(
        default_factory=lambda: IMSessionBinding(
            status=IMSessionBindingStatus.DISCOVERED
        )
    )

    def im_session_binding(
        self, *, platform: str, name: str, chat_id: str
    ) -> IMSessionBinding:
        del platform, name, chat_id
        return self.session_binding

    # The IM session each of this Task's session Channels was attached for.
    channel_sessions: dict[str, str] = field(default_factory=dict)

    def im_session_of_channel(self, channel_id: str) -> str | None:
        return self.channel_sessions.get(channel_id)

    def setup_conversations(
        self, account: MessagingAccountPermissionObject
    ) -> tuple[IMDiscoveredSession, ...]:
        del account
        return ()

    def setup_person_for_conversation(
        self, account: MessagingAccountPermissionObject, chat_id: str
    ) -> str | None:
        del account, chat_id
        return None

    def context_secret_revisions(self) -> dict[str, SecretRevision]:
        return {}

    def _delivery(self, identity: str) -> SentMessageDelivery:
        state = self.owned[identity]
        failed = state is SentMessageDeliveryState.FAILED
        return SentMessageDelivery(
            message_id=MessageId(f"message:{identity}"),
            state=state,
            error_category="provider_rejection" if failed else "",
            error_detail="provider refused the greeting" if failed else "",
        )

    def owned_message_delivery(
        self, *, channel_id: str, identity: str
    ) -> SentMessageDelivery | None:
        del channel_id
        return self._delivery(identity) if identity in self.owned else None

    async def post_owned_message(
        self, *, channel_id: str, identity: str, text: str, account, activation_id
    ) -> SentMessageDelivery:
        del channel_id
        assert activation_id is not None
        self.greeting_texts.append(text)
        if self.fail_post:
            raise RuntimeError("the greeting could not be posted")
        self.owned[identity] = SentMessageDeliveryState.PENDING
        return self._delivery(identity)

    async def attach_im_session_for_activation(
        self, arguments: JsonObject, *, session: IMDiscoveredSession, account, ctx
    ) -> object:
        assert arguments == {
            "platform": session.platform,
            "name": session.name,
            "chat_id": session.session_id,
            "greeting": arguments["greeting"],
        }
        return await self.channel(
            ChannelOperation.ATTACH_IM_SESSION.value,
            {
                "platform": session.platform,
                "name": session.name,
                "chat_id": session.session_id,
                "title": session.title,
                "display_name": session.display_name,
            },
        )

    async def channel(self, operation: str, arguments: dict[str, object]) -> object:
        self.calls.append((operation, arguments))
        if operation == ChannelOperation.ATTACH_IM_SESSION.value:
            return {
                "platform": "telegram",
                "name": "main",
                "session_id": "chat-1",
                "channel_id": "channel-1",
                "owner_context_id": "context-1",
                "status": "attached",
            }
        raise AssertionError(f"unexpected channel operation {operation!r}")


def _request(name: str) -> SyscallRequest:
    return SyscallRequest(
        name=SyscallName(name), result_authority=MessageAuthority.RUNTIME, arguments={}
    )


def test_im_provider_registration_is_derived_from_its_operation_authority() -> None:
    """The setup session lifecycle belongs to `IMSetupDriver`; what is left here
    is activation, the two listings and disconnect."""

    registered = {operation.name for operation in _provider().ops()}

    assert registered == {
        IMOperation.ACTIVATE_FOR_CONTEXT.value,
        IMOperation.LIST_CONFIGURED.value,
        IMOperation.LIST_SESSIONS.value,
        IMOperation.DISCONNECT.value,
        IMOperation.ACTIVATION_CANCEL.value,
    }
    assert registered <= {operation.value for operation in IMOperation}


def test_only_im_calls_that_reach_the_provider_keep_a_wall_clock_ceiling() -> None:
    """Activation can greet the setup person and disconnect closes the live
    connection; every other IM call reads or commits local state."""

    ceilings = {
        registration.name: registration.ceiling for registration in _provider().ops()
    }
    assert ceilings == {
        IMOperation.ACTIVATE_FOR_CONTEXT.value: SyscallCeiling.EXTERNAL,
        IMOperation.DISCONNECT.value: SyscallCeiling.EXTERNAL,
        IMOperation.LIST_CONFIGURED.value: SyscallCeiling.LOCAL,
        IMOperation.LIST_SESSIONS.value: SyscallCeiling.LOCAL,
        IMOperation.ACTIVATION_CANCEL.value: SyscallCeiling.LOCAL,
    }


def _runtime_with_session() -> _Runtime:
    session = GatewaySession(
        session_id=GatewaySessionId("im:telegram:main:chat-1"),
        profile_id=gateway_profile_id(
            IMProfileOwner.context(ContextId("context-1")), "telegram", "main"
        ),
        platform="telegram",
        connection_name="main",
        title="Room A",
        display_name="Alice Chen",
    )
    profile = GatewayProfile(
        owner=IMProfileOwner.context(ContextId("context-1")),
        profile_id=gateway_profile_id(
            IMProfileOwner.context(ContextId("context-1")), "telegram", "main"
        ),
        platform="telegram",
        connection_name="main",
    )
    return _Runtime(
        instance_rows(
            settings=build_empty_instance_state().settings,
            gateways=InstanceGatewayState(profiles=(profile,), sessions=(session,)),
        )
    )


def _admitted_main_profile() -> _RuntimeConfig:
    return _RuntimeConfig(
        payload={
            "profiles": [
                {
                    "name": "main",
                    "enabled": True,
                    "account_identity": {
                        "principal": "configured-bot",
                        "service": "https://telegram.example.test",
                    },
                }
            ]
        },
        sources=(
            PluginConfigValueSource(
                field_name="profiles",
                entry_key="main",
                owner_kind=OwnerScopeKind.CONTEXT,
                context_origin=ContextRevision(
                    context_id=ContextId("context-1"), revision=0
                ),
            ),
        ),
    )


def _context(
    request: SyscallRequest,
    runtime: _Runtime,
    operations: _Operations,
    run_operations: _RunOperations | None = None,
) -> _Ctx:
    return _Ctx(
        request,
        GatewaySessionUseCases(runtime),
        operations,
        run_owned_operations=run_operations,
        runtime_configs={"telegram": _admitted_main_profile()},
    )


@pytest.mark.anyio
@pytest.mark.parametrize("adapter_bound", [True, False])
async def test_builtin_configured_profiles_use_only_adapter_configuration(
    adapter_bound: bool,
) -> None:
    registry = builtin_registry()
    packages = builtin_plugin_package_snapshot()
    weixin = next(package for package in packages if package.manifest.name == "weixin")
    configuration = resolve_context(
        ContextLineage(
            nodes=(
                ContextRecord(
                    context_id=ContextId("context-1"),
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    title="Personal",
                    instructions="",
                    opened_message_id=MessageId("opened"),
                    declarations=ContextDeclarations(
                        plugin_bindings=tuple(
                            PluginBinding(
                                name=package.manifest.name,
                                version=package.manifest.version,
                                content_digest=package.content_digest,
                                binding_message_id=MessageId("bound"),
                            )
                            for package in packages
                            if adapter_bound or package.manifest.name != "weixin"
                        ),
                        plugin_configurations=(
                            ContextPluginConfiguration(
                                name=PluginName("weixin"),
                                config=ValidatedPluginConfig(
                                    content_digest=weixin.content_digest,
                                    values={
                                        "profiles": [
                                            {
                                                "name": "main",
                                                "enabled": True,
                                                "account_identity": {
                                                    "principal": "configured-bot",
                                                    "service": "https://telegram.example.test",
                                                },
                                            }
                                        ]
                                    },
                                ),
                                configuration_message_id=MessageId("configured"),
                            ),
                        ),
                    ),
                ),
            )
        )
    )

    class BoundContext(_Ctx):
        async def resolve_runtime_config(self, plugin_name: str) -> _RuntimeConfig:
            effective = effective_context_plugin_configuration(
                configuration,
                PluginName(plugin_name),
                inheritance_units=registry.plugin_config_inheritance_units(plugin_name),
            )
            return _RuntimeConfig(
                payload=(
                    {}
                    if effective.config is None
                    else validate_plugin_config_payload(
                        effective.config.values,
                        plugin_name=plugin_name,
                        scope="context",
                    )
                ),
                sources=tuple(
                    PluginConfigValueSource(
                        field_name=source.field_name,
                        entry_key=source.entry_key,
                        owner_kind=OwnerScopeKind.CONTEXT,
                        context_origin=source.origin,
                    )
                    for source in effective.value_sources
                ),
            )

    context = BoundContext(
        _request("im.list_configured"),
        GatewaySessionUseCases(_Runtime(build_empty_instance_state())),
        _Operations(),
    )
    provider = IMExecutionProvider(registry)
    if not adapter_bound:
        with pytest.raises(ValueError):
            await _invoke(provider, {}, context)
        return
    profiles = await _invoke(provider, {}, context)
    assert [(row["platform"], row["name"], row["scope"]) for row in profiles] == [
        ("weixin", "main", "context")
    ]


@pytest.mark.anyio
async def test_im_list_configured_projects_canonical_runtime_failure() -> None:
    profile = GatewayProfile(
        owner=IMProfileOwner.instance(),
        profile_id=gateway_profile_id(IMProfileOwner.instance(), "feishu", "default"),
        platform="feishu",
        connection_name="default",
    )
    failure = GatewayProfileRuntimeFailure(
        profile_id=profile.profile_id,
        platform=profile.platform,
        connection_name=profile.connection_name,
        generation_id=RuntimeGenerationId("generation-1"),
        stage=GatewayProfileFailureStage.CONNECT,
        error_type="ImportError",
        error_message="lark_oapi.ws.client code is unavailable",
    )
    runtime = _Runtime(
        instance_rows(
            settings=build_empty_instance_state().settings,
            gateways=InstanceGatewayState(
                profiles=(profile,),
                runtime_failures=(failure,),
            ),
        )
    )

    context = _context(_request("im.list_configured"), runtime, _Operations())
    context.runtime_configs["feishu"] = _RuntimeConfig(
        payload={
            "profiles": [
                {
                    "name": "default",
                    "enabled": True,
                    "fields": {"app_id": "app-id"},
                    "secret_refs": {
                        "app_secret": {
                            "kind": "opaque_secret_ref",
                            "name": "feishu_default_app_secret",
                        }
                    },
                }
            ]
        },
        sources=(
            PluginConfigValueSource(
                field_name="profiles",
                entry_key="default",
                owner_kind=OwnerScopeKind.INSTANCE,
            ),
        ),
    )

    result = await _invoke(_provider("feishu"), {}, context)

    assert [
        IMConfiguredProfileRow.model_validate(row).model_dump(
            include={
                "platform",
                "name",
                "scope",
                "status",
                "generation_id",
                "failure_stage",
                "last_error_type",
                "last_error",
            }
        )
        for row in result
    ] == [
        {
            "platform": "feishu",
            "name": "default",
            "scope": OwnerScopeKind.INSTANCE,
            "status": IMProfileStatus.FAILED,
            "generation_id": "generation-1",
            "failure_stage": "connect",
            "last_error_type": "ImportError",
            "last_error": "lark_oapi.ws.client code is unavailable",
        }
    ]
    assert all(row["guide"] for row in result)


@pytest.mark.anyio
async def test_im_list_configured_includes_effective_job_profile_without_runtime_row() -> (
    None
):
    runtime = _Runtime(build_empty_instance_state())
    context = _context(_request("im.list_configured"), runtime, _Operations())
    context.runtime_configs["telegram"] = _RuntimeConfig(
        payload={
            "profiles": [
                {
                    "name": "release-bot",
                    "enabled": True,
                    "fields": {"poll_timeout": "30"},
                    "secret_refs": {
                        "token": {
                            "kind": "opaque_secret_ref",
                            "name": "telegram_release_bot_token",
                        }
                    },
                }
            ]
        },
        sources=(
            PluginConfigValueSource(
                field_name="profiles",
                entry_key="release-bot",
                owner_kind=OwnerScopeKind.CONTEXT,
                context_origin=ContextRevision(
                    context_id=ContextId("context-1"), revision=0
                ),
            ),
        ),
    )

    result = await _invoke(_provider("telegram"), {}, context)

    contract = build_setup_contract(_spec("telegram"))
    assert [IMConfiguredProfileRow.model_validate(row) for row in result] == [
        IMConfiguredProfileRow(
            platform="telegram",
            name="release-bot",
            scope=OwnerScopeKind.CONTEXT,
            status=IMProfileStatus.CONFIGURED,
            generation_id="",
            failure_stage="",
            last_error_type="",
            last_error="",
            guide="",
            ingress_mechanisms=contract.ingress_mechanisms,
            inbound_supported=contract.inbound_supported,
            outbound_supported=contract.outbound_supported,
            attachment_supported=contract.attachment_supported,
            reply_addressable=contract.reply_addressable,
            requires_user_first_message=True,
        )
    ]


@pytest.mark.anyio
async def test_im_list_configured_returns_inherited_and_task_overridden_profiles() -> (
    None
):
    runtime = _Runtime(build_empty_instance_state())
    context = _context(_request("im.list_configured"), runtime, _Operations())
    context.runtime_configs["telegram"] = _RuntimeConfig(
        payload={
            "profiles": [
                {"name": "instance-bot", "enabled": True},
                {"name": "release-bot", "enabled": True},
            ]
        },
        sources=(
            PluginConfigValueSource(
                field_name="profiles",
                entry_key="instance-bot",
                owner_kind=OwnerScopeKind.INSTANCE,
            ),
            PluginConfigValueSource(
                field_name="profiles",
                entry_key="release-bot",
                owner_kind=OwnerScopeKind.CONTEXT,
                context_origin=ContextRevision(
                    context_id=ContextId("context-1"), revision=0
                ),
            ),
        ),
    )

    result = await _invoke(_provider("telegram"), {}, context)

    assert [(item["name"], item["scope"]) for item in result] == [
        ("instance-bot", "instance"),
        ("release-bot", "context"),
    ]


async def _handles_built_from(
    rows: list[dict[str, object]],
) -> list[IMConfiguredProfileHandle]:
    """Feed provider rows to the real tool across the JSON syscall boundary."""

    sandbox = MagicMock()
    sandbox.context_id = ContextId("context-1")
    sandbox.sys_call = AsyncMock(return_value=json.loads(json.dumps(rows)))
    tool = ListConfiguredTool()
    tool.setup(sandbox)
    return await tool()


@pytest.mark.anyio
async def test_the_rows_the_provider_lists_build_the_handles_the_agent_holds() -> None:
    """IM-ROW-001: the producer's own rows are what the tool parses."""

    runtime = _Runtime(build_empty_instance_state())
    context = _context(_request("im.list_configured"), runtime, _Operations())
    context.runtime_configs["telegram"] = _RuntimeConfig(
        payload={"profiles": [{"name": "release-bot", "enabled": True}]},
        sources=(
            PluginConfigValueSource(
                field_name="profiles",
                entry_key="release-bot",
                owner_kind=OwnerScopeKind.CONTEXT,
                context_origin=ContextRevision(
                    context_id=ContextId("context-1"), revision=0
                ),
            ),
        ),
    )

    rows = await _invoke(_provider("telegram"), {}, context)
    profiles = await _handles_built_from(rows)

    contract = build_setup_contract(_spec("telegram"))
    assert [
        (
            profile.platform,
            profile.name,
            profile.scope,
            profile.runtime_status,
            profile.ingress_mechanisms,
            profile.inbound_supported,
            profile.outbound_supported,
            profile.attachment_supported,
            profile.reply_addressable,
            profile.requires_user_first_message,
        )
        for profile in profiles
    ] == [
        (
            "telegram",
            "release-bot",
            "context",
            IMProfileStatus.CONFIGURED,
            tuple(item.value for item in contract.ingress_mechanisms),
            contract.inbound_supported,
            contract.outbound_supported,
            contract.attachment_supported,
            contract.reply_addressable,
            True,
        )
    ]
    assert (contract.inbound_supported, contract.reply_addressable) == (True, False)


@pytest.mark.anyio
async def test_a_listed_profile_with_a_discovered_session_needs_no_first_message() -> (
    None
):
    """IM-ROW-002: the first-message fact is the one activation reports."""

    runtime = _runtime_with_session()
    context = _context(_request("im.list_configured"), runtime, _Operations())
    context.runtime_configs["telegram"] = _admitted_main_profile()

    rows = await _invoke(_provider("telegram"), {}, context)
    profiles = await _handles_built_from(rows)

    assert [profile.requires_user_first_message for profile in profiles] == [False]


@pytest.mark.anyio
async def test_im_disconnect_removes_actor_session_after_transport() -> None:
    runtime = _runtime_with_session()
    operations = _Operations(timeline=runtime.timeline)
    provider = _provider()

    result = await _invoke(
        provider,
        {"platform": "telegram", "name": "main"},
        _context(_request("im.disconnect"), runtime, operations),
    )

    assert result == {"status": "disconnected"}
    assert len(runtime.submitted) == 1
    assert operations.disconnected == [("telegram", "main")]
    assert runtime.timeline == ["transport", "fact"]


@pytest.mark.anyio
async def test_im_disconnect_failure_does_not_remove_actor_session() -> None:
    runtime = _runtime_with_session()
    operations = _Operations(fail_disconnect=True)
    provider = _provider()

    with pytest.raises(RuntimeError, match="transport disconnect failed"):
        await _invoke(
            provider,
            {"platform": "telegram", "name": "main"},
            _context(_request("im.disconnect"), runtime, operations),
        )

    assert runtime.submitted == []


@pytest.mark.anyio
async def test_im_list_sessions_projects_provider_chat_identity() -> None:
    runtime = _runtime_with_session()
    context = _context(
        _request("im.list_sessions"), runtime, _Operations(), _RunOperations()
    )
    context.runtime_configs["telegram"] = _admitted_main_profile()
    rows = await _invoke(
        _provider(),
        {"platform": "telegram", "name": "main"},
        context,
    )

    assert rows == [
        {
            "platform": "telegram",
            "name": "main",
            "session_id": "chat-1",
            "channel_id": None,
            "owner_context_id": None,
            "status": "discovered",
            "title": "Room A",
            "display_name": "Alice Chen",
        }
    ]


@pytest.mark.anyio
async def test_the_sessions_the_provider_lists_build_the_session_handles() -> None:
    """IM-SEAM-001: the provider's session rows are what the handle reads."""

    runtime = _runtime_with_session()
    attached = IMSessionBinding(
        status=IMSessionBindingStatus.ATTACHED,
        channel_id="channel-1",
        owner_context_id="context-1",
    )
    context = _context(
        _request("im.list_sessions"),
        runtime,
        _Operations(),
        _RunOperations(session_binding=attached),
    )
    context.runtime_configs["telegram"] = _admitted_main_profile()
    rows = await _invoke(
        _provider(),
        {"platform": "telegram", "name": "main"},
        context,
    )
    sandbox = MagicMock()
    sandbox.context_id = ContextId("context-1")
    sandbox.sys_call = AsyncMock(return_value=json.loads(json.dumps(rows)))

    set_sandbox_ctx(sandbox)
    sessions = await IMConfiguredProfileHandle(
        owner_context_id=ContextId("context-1"), platform="telegram", name="main"
    ).sessions()

    assert [
        (
            (session.platform, session.name, session.session_id),
            session.title,
            session.display_name,
            session.status,
            session.channel_id,
            session.owner_context_id,
        )
        for session in sessions
    ] == [
        (
            ("telegram", "main", "chat-1"),
            "Room A",
            "Alice Chen",
            attached.status.value,
            attached.channel_id,
            attached.owner_context_id,
        )
    ]


async def _invoke(provider, arguments, context):
    registration = next(
        item for item in provider.ops() if item.name == str(context.request.name)
    )
    assert registration.prepare is not None
    prepared = await registration.prepare(arguments, context)
    await context.require_permissions(
        prepared.requirements, ownership=prepared.ownership
    )
    return await prepared.invoke(context)


async def _activate(
    run_operations: _RunOperations, *, greeting: str = "Connection ready."
) -> JsonObject:
    address = await _invoke(
        _provider(),
        {
            "platform": "telegram",
            "name": "main",
            "chat_id": "chat-1",
            "greeting": greeting,
        },
        _context(
            _request("im.activate_for_context"),
            _runtime_with_session(),
            _Operations(),
            run_operations,
        ),
    )
    assert address["operation_id"]
    return address


def _pending_delivery(run_operations: _RunOperations) -> IMActivationDelivery:
    """The durable Handle's exact send, still owned by canonical delivery."""
    submission = run_operations.submissions[-1]
    assert isinstance(submission.identity, IMActivationIdentity)
    assert submission.identity.delivery is not None
    return submission.identity.delivery


@pytest.mark.anyio
@pytest.mark.parametrize("greeting", ["Ready to chat.", "连接已完成。"])
async def test_im_activation_attaches_and_posts_one_pending_greeting(
    greeting: str,
) -> None:
    run_operations = _RunOperations()

    address = await _activate(run_operations, greeting=greeting)
    delivery = _pending_delivery(run_operations)

    assert address["operation_id"] == run_operations.submissions[-1].operation_id
    assert delivery.session_id == "chat-1"
    assert delivery.channel_id == "channel-1"
    assert run_operations.completions == []
    assert run_operations.greeting_texts == [greeting]
    assert len(run_operations.owned) == 1
    assert [operation for operation, _arguments in run_operations.calls] == [
        ChannelOperation.ATTACH_IM_SESSION.value,
    ]
    assert run_operations.calls[0][1]["title"] == "Room A"
    assert run_operations.calls[0][1]["display_name"] == "Alice Chen"


@dataclass
class _RecordedCtx(_Ctx):
    """What the dispatcher reads of the execution a recorded call runs in."""

    settings: ExecutionSettings = field(default_factory=ExecutionSettings)
    context_lineage: tuple[ContextId, ...] = (ContextId("context-1"),)
    deadline: LocalDeadline = field(
        default_factory=lambda: LocalDeadline(anyio.current_time() + 300)
    )

    async def require_permissions(
        self, requirements, *, reason="", ownership=(), **presentation
    ):
        del presentation
        await super().require_permissions(
            requirements, reason=reason, ownership=ownership
        )


@dataclass
class _SlowRunOperations(_RunOperations):
    """An IM service that answers a greeting after `seconds`, or never."""

    seconds: float = math.inf
    committed_message_ids: tuple[MessageId, ...] = ()

    async def secret_replacements(
        self, arguments: JsonObject
    ) -> tuple[tuple[str, str], ...]:
        del arguments
        return ()

    async def post_owned_message(self, **greeting) -> SentMessageDelivery:
        await anyio.sleep(self.seconds)
        return await super().post_owned_message(**greeting)


async def _activate_through_the_dispatcher(
    operations: _SlowRunOperations, settings: ExecutionSettings
) -> RecordedSyscallOutcome:
    request = _request("im.activate_for_context").model_copy(
        update={
            "arguments": {
                "platform": "telegram",
                "name": "main",
                "chat_id": "chat-1",
                "greeting": "Ready to chat.",
            }
        }
    )
    dispatcher = VFSDispatcher()
    for registration in _provider().ops():
        dispatcher.register_kernel_op(
            registration, owner=(OwnerScopeKind.CONTEXT, "context-1")
        )
    context = _RecordedCtx(
        request,
        GatewaySessionUseCases(_runtime_with_session()),
        _Operations(),
        run_owned_operations=operations,
        runtime_configs={"telegram": _admitted_main_profile()},
        settings=settings,
    )
    return await DriverCall(dispatcher, context).run(
        request, operation_id=OperationId("op-im")
    )


@pytest.mark.anyio
async def test_an_activation_waits_for_a_service_slower_than_a_second() -> None:
    operations = _SlowRunOperations(seconds=1.3)

    outcome = await _activate_through_the_dispatcher(operations, ExecutionSettings())

    assert isinstance(outcome, RecordedSyscallSuccess), outcome
    assert operations.greeting_texts == ["Ready to chat."]
    assert len(operations.submissions) == 1


@pytest.mark.anyio
async def test_an_activation_the_service_never_answers_has_an_unknown_outcome() -> None:
    """The greeting may have gone out, so the Agent reads no plain failure."""

    outcome = await _activate_through_the_dispatcher(
        _SlowRunOperations(), ExecutionSettings(operation_timeout=1.0)
    )

    assert isinstance(outcome, RecordedSyscallOutcomeUnknown), outcome
    assert "may or may not have taken effect" in outcome.error.agent_sentence


@pytest.mark.anyio
async def test_im_activation_post_failure_completes_with_its_structured_error() -> None:
    """IM-ACT-002: an attached conversation cannot make a failed send succeed."""

    run_operations = _RunOperations(fail_post=True)

    await _activate(run_operations)
    completion = run_operations.completions[-1]
    assert isinstance(completion, HandleCompletionWithError)
    assert completion.status is OperationOutcome.FAILED
    result = completion.error.details

    assert result["status"] == "attached_verification_failed"
    assert result["channel_id"] == "channel-1"
    assert result["attached_session_id"] == "chat-1"
    assert result["context_addressable"] is False
    assert result["verification_delivered"] is False
    assert result["verification_error_type"] == "RuntimeError"


@pytest.mark.parametrize(
    ("possibly_delivered", "action"),
    [
        (False, IMActivationNextAction.RETRY_VERIFICATION),
        (True, IMActivationNextAction.ASK_PERSON_TO_WRITE),
    ],
)
def test_an_unconfirmed_greeting_names_what_helps(
    possibly_delivered: bool, action: IMActivationNextAction
) -> None:
    """A greeting that may have arrived is not sent again by a new activation."""

    result = IMActivationResult(
        status=IMActivationStatus.ATTACHED_VERIFICATION_FAILED,
        platform="telegram",
        name="main",
        activation_phase=IMActivationPhase.TASK_ATTACHED,
        next_action=unconfirmed_greeting_action(possibly_delivered),
        context_addressable=False,
        attached_session_id="chat-1",
        channel_id="channel-1",
        verification_error_type="timeout",
        verification_error="the service did not answer",
        verification_possibly_delivered=possibly_delivered,
    )
    error = im_activation_delivery_error(result)

    assert error.details["next_action"] == action.value
    assert ("Ask the person to write" in error.agent_sentence) is possibly_delivered


@pytest.mark.anyio
async def test_im_reactivation_reuses_its_greeting_until_the_delivery_settles() -> None:
    run_operations = _RunOperations()

    await _activate(run_operations)
    first = _pending_delivery(run_operations)
    await _activate(run_operations)
    second = _pending_delivery(run_operations)
    assert run_operations.completions == []
    (identity,) = run_operations.owned
    run_operations.owned[identity] = SentMessageDeliveryState.DELIVERED
    await _activate(run_operations)
    third = _pending_delivery(run_operations)

    assert run_operations.completions == []
    assert first == second == third
    acknowledged = run_operations.owned_message_delivery(
        channel_id=str(third.channel_id), identity=identity
    )
    assert acknowledged is not None
    assert acknowledged.state is SentMessageDeliveryState.DELIVERED
    assert acknowledged.message_id == third.message_id
    assert len(run_operations.owned) == 1


@pytest.mark.anyio
async def test_im_reactivation_replaces_an_abandoned_greeting_once() -> None:
    """IM-ACT-005: one replacement per abandoned greeting, with its cause."""

    run_operations = _RunOperations()

    await _activate(run_operations)
    first = _pending_delivery(run_operations)
    (identity,) = run_operations.owned
    run_operations.owned[identity] = SentMessageDeliveryState.FAILED
    await _activate(run_operations)
    replacing = _pending_delivery(run_operations)
    await _activate(run_operations)
    waiting = _pending_delivery(run_operations)

    assert run_operations.completions == []
    assert replacing.message_id != first.message_id
    assert waiting.message_id == replacing.message_id
    abandoned = run_operations.owned_message_delivery(
        channel_id=str(first.channel_id), identity=identity
    )
    assert abandoned is not None
    assert abandoned.state is SentMessageDeliveryState.FAILED
    assert abandoned.error_category == "provider_rejection"
    assert len(run_operations.owned) == 2


@pytest.mark.anyio
async def test_session_metadata_requires_an_admitted_profile() -> None:
    context = _context(
        _request("im.list_sessions"),
        _runtime_with_session(),
        _Operations(),
        _RunOperations(),
    )
    context.runtime_configs.clear()
    with pytest.raises(ValueError):
        await _invoke(_provider(), {"platform": "telegram", "name": "main"}, context)


@pytest.mark.anyio
async def test_session_metadata_excludes_a_same_named_foreign_owner() -> None:
    context = _context(
        _request("im.list_sessions"),
        _runtime_with_session(),
        _Operations(),
        _RunOperations(),
    )
    context.runtime_configs["telegram"] = _RuntimeConfig(
        payload={
            "profiles": [
                {
                    "name": "main",
                    "enabled": True,
                    "account_identity": {
                        "principal": "configured-bot",
                        "service": "https://telegram.example.test",
                    },
                }
            ]
        },
        sources=(
            PluginConfigValueSource(
                field_name="profiles",
                entry_key="main",
                owner_kind=OwnerScopeKind.INSTANCE,
            ),
        ),
    )
    context.permission_source.grant(
        PermissionRequirement(
            object=context.account.model_copy(
                update={"owner": IMProfileOwner.instance()}
            ),
            level=PermissionLevel.READ,
        )
    )
    rows = await _invoke(_provider(), {"platform": "telegram", "name": "main"}, context)
    assert rows == []


@pytest.mark.anyio
async def test_activation_requires_an_explicit_discovered_destination() -> None:
    operations = _RunOperations()
    context = _context(
        _request("im.activate_for_context"),
        _runtime_with_session(),
        _Operations(),
        operations,
    )
    with pytest.raises(ValueError):
        await _invoke(_provider(), {"platform": "telegram", "name": "main"}, context)
    with pytest.raises(ValueError):
        await _invoke(
            _provider(),
            {
                "platform": "telegram",
                "name": "main",
                "chat_id": "undiscovered",
                "greeting": "Ready to chat.",
            },
            context,
        )
    assert operations.submissions == []
    assert operations.calls == []


@pytest.mark.anyio
async def test_a_missing_counterpart_prevents_activation_and_verification() -> None:
    operations = _RunOperations()
    context = _context(
        _request("im.activate_for_context"),
        _runtime_with_session(),
        _Operations(),
        operations,
    )
    context.blocked = "chat-1"
    with pytest.raises(PermissionError):
        await _invoke(
            _provider(),
            {
                "platform": "telegram",
                "name": "main",
                "chat_id": "chat-1",
                "greeting": "Ready to chat.",
            },
            context,
        )
    assert operations.submissions == []
    assert operations.calls == []
    assert operations.owned == {}


@pytest.fixture(autouse=True)
def invocation_boundary():
    set_tool_invoker(direct_tool_invoker())
    yield
    set_tool_invoker(None)
    set_sandbox_ctx(None)
