"""Immutable v0.1.4 plugin compatibility fixture — NEVER modify after v0.1.4 verification.

Exercises public v0.1.4 ABI surfaces not covered by the shipped example plugins:
event sources and actions, IMSetupContract with every field, ports (including
run_id), tool result definitions/presentations/guides, and permissions.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
)
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_transform import MessagePresentationRegistration
from perdura.abi.plugin.capability import (
    REQUESTABLE_ALTERNATIVES_KEY,
    REQUESTABLE_PERMISSIONS_KEY,
    published_requestable_alternatives,
    published_requestable_permissions,
)
from perdura.abi.plugin.context import PluginContext, PluginRuntimeContext
from perdura.abi.plugin.declaration_document import (
    PluginPortProviderDocument,
    PluginPortSurfaceDocument,
)
from perdura.abi.plugin.declarations import (
    PluginToolSurfaceDeclaration,
    kernel_registrar_document,
)
from perdura.abi.plugin.endpoint import dashboard_endpoint_id, is_dashboard_endpoint_id
from perdura.abi.plugin.events import (
    CodeActionSpec,
    EventActionKind,
    EventActionSpec,
    FireOrdinal,
    MsgActionSpec,
    SpawnActionSpec,
    SpawnHoldReason,
    TimerAtSource,
    TimerEventValue,
    TimerEverySource,
    event_firing_facts,
)
from perdura.abi.plugin.gateway import (
    IMCapability,
    IMCredentialSource,
    IMIngressMechanism,
    IMMediaKind,
    IMPostConnectStep,
    IMQRFlow,
    IMRuntimeCheck,
    IMSetupContract,
    IMSetupField,
    IMSetupMode,
    IMSetupSessionState,
    IMSetupStep,
)
from perdura.abi.plugin.gateway_setup_calls import (
    GatewaySetupMember,
    gateway_setup_platform,
    gateway_setup_tool,
)
from perdura.abi.plugin.host_ports import (
    FrozenExecutionRegistrarSource,
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.im_setup_session import (
    IM_SETUP_SESSION_SETTLED,
    IMSetupSessionSettled,
)
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.ownership import OwnerScopeKind, PluginInstanceKey
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionCancelledError,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    PermissionWaitDeferredError,
)
from perdura.abi.plugin.port import (
    PluginPort,
    PluginPortAuth,
    PluginPortBinding,
    PluginPortContext,
    PluginPortHandler,
)
from perdura.abi.plugin.shell_runtime import StepShellLaunchOwner
from perdura.abi.plugin.show_guide import truncated_show_guide
from perdura.abi.plugin.tool_result import (
    ESCALATION_CONTRACT,
    PERMISSION_DENIAL_CONTRIBUTOR_ID,
    PLUGIN_TOOL_RESULT_VISIBILITY,
    TOOL_RESULT_ADMIT,
    PluginToolResultPayload,
    PluginToolResultPermissionDenialGuide,
    build_plugin_tool_result_definition,
    build_plugin_tool_result_permission_denial_guide_contribution,
    build_plugin_tool_result_presentation,
    build_plugin_tool_result_presentation_registration,
    plugin_tool_result_permission_denial_guides,
    repeats_what_the_code_holds,
    request_approval_call,
)
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.shell_arguments import ShellSpawnArguments
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
)
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    PluginVersion,
    RunId,
    ScheduleId,
    TaskId,
)
from pydantic import BaseModel, ConfigDict, TypeAdapter

if TYPE_CHECKING:
    from perdura.abi.execution.context import StepKernelCtx

PLUGIN_NAME = PluginName("v014-extended-abi")


class _ProbeInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def exercise_v014_abi_contracts(context_run_id: RunId | None = None) -> JsonObject:
    """Exercise all v0.1.4 ABI surfaces covered by this fixture."""
    # 1. Event sources and actions
    at_source = TimerAtSource(fire_at=1700000005.0)
    every_source = TimerEverySource(seconds=30.0, max_fires=2)
    msg_action: EventActionSpec = MsgActionSpec(text="ping")
    spawn_action: EventActionSpec = SpawnActionSpec(
        call=ShellSpawnArguments(command=("echo", "ok"))
    )
    code_action: EventActionSpec = CodeActionSpec(
        name="on_fire",
        program="async def on_fire(event): return event",
        arguments_ref=PythonValueRef(python_value_id=PythonValueId("a" * 64)),
    )
    firing = TimerEventValue(
        schedule_id=ScheduleId("sched-1"),
        fired_at=OccurredAt(1700000001.0),
        fire_ordinal=FireOrdinal(1),
    )
    facts = event_firing_facts(firing)

    # 2. IMSetupContract with every field + gateway_setup_platform
    setup_contract = IMSetupContract(
        platform="v014_im",
        display_name="V014 IM",
        setup_mode=IMSetupMode.QR,
        startup_supported=True,
        fields=(
            IMSetupField(
                key="token",
                label="Token",
                required=True,
                secret=True,
            ),
        ),
        instructions=("Scan the QR code.",),
        agent_guidance=("Wait for ready state.",),
        setup_steps=(
            IMSetupStep(
                title="Scan",
                detail="Open mobile app and scan.",
            ),
        ),
        credential_sources=(
            IMCredentialSource(
                field="token",
                source="Console",
                secret=True,
                required=True,
            ),
        ),
        runtime_checks=(
            IMRuntimeCheck(
                name="QR session",
                command="check qr",
                expected="ready",
                required=True,
            ),
        ),
        capabilities=(IMCapability.INBOUND_EVENTS, IMCapability.OUTBOUND_SEND),
        supported_media=(IMMediaKind.IMAGE, IMMediaKind.FILE),
        ingress_mechanisms=(IMIngressMechanism.POLLING,),
        known_limitations=("Fixture only.",),
        qr_flow=IMQRFlow(
            start_endpoint="/ui-api/v1/plugins/v014-extended-abi/im/sessions",
            status_endpoint="/ui-api/v1/plugins/v014-extended-abi/im/sessions/{session_id}",
            qr_content_field="qr_content",
            ready_state="ready",
        ),
        post_connect=(
            IMPostConnectStep(
                title="Hello",
                action="Send hello",
                expected_result="Session appears",
            ),
        ),
        inbound_supported=True,
        outbound_supported=True,
        attachment_supported=True,
        reply_addressable=True,
    )
    setup_tool = gateway_setup_tool("v014_im", GatewaySetupMember.BEGIN)
    parsed_platform = gateway_setup_platform(setup_tool)

    # 3. Permissions & requestable refusal readers
    deferred_is_cancelled = issubclass(
        PermissionWaitDeferredError, PermissionCancelledError
    )
    perm_req = PermissionRequest(
        requirements=(
            PermissionRequirement(
                object=ContextPermissionObject(
                    instance_id=InstanceId("inst-1"),
                    context_id=ContextId("ctx-1"),
                ),
                level=PermissionLevel.READ,
            ),
        ),
        reason="Read context",
    )
    refusal_err = SyscallError(
        category=SyscallErrorCategory.POLICY,
        code=SyscallErrorCode("permission_denied"),
        developer=DeveloperDiagnostic(summary="refused"),
        agent_sentence="Refused.",
        details={
            REQUESTABLE_PERMISSIONS_KEY: [perm_req.model_dump(mode="json")],
            REQUESTABLE_ALTERNATIVES_KEY: [perm_req.model_dump(mode="json")],
        },
    )
    req_perms = published_requestable_permissions(error=refusal_err)
    req_alts = published_requestable_alternatives(error=refusal_err)
    approval_call = request_approval_call(req_perms)

    # 4. Tool result presentation, visibility, and denial guide
    tr_payload = PluginToolResultPayload(
        operation_id=OperationId("op-1"),
        tool_name="v014_extended_probe",
        result=SyscallResult(value={"ok": True}),
    )
    repeats = repeats_what_the_code_holds(tr_payload)
    tr_presentation = build_plugin_tool_result_presentation(PLUGIN_NAME)
    tr_guide = PluginToolResultPermissionDenialGuide(PLUGIN_NAME)
    tr_guide_contrib = build_plugin_tool_result_permission_denial_guide_contribution(
        PLUGIN_NAME
    )
    denial_guides = plugin_tool_result_permission_denial_guides(
        PluginToolResultPayload(
            operation_id=OperationId("op-2"),
            tool_name="v014_extended_probe",
            error=SyscallError(
                category=SyscallErrorCategory.POLICY,
                code=SyscallErrorCode("object_permission_denied"),
                developer=DeveloperDiagnostic(summary="denied"),
                agent_sentence="Denied.",
                details={},
            ),
        ),
        # Context without snapshot still handles object_permission_denied
        type("_MinimalViewCtx", (), {"tool_docs_snapshot": None})(),  # type: ignore[arg-type]
    )

    # 5. Endpoints, shell launch owner, show guide, IMSetupSessionSettled, FrozenExecutionRegistrarSource
    dash_ep = dashboard_endpoint_id(ContextId("ctx-1"))
    dash_ok = is_dashboard_endpoint_id(dash_ep)
    shell_owner = StepShellLaunchOwner(run_id=RunId("run-1"))
    guide_lines = truncated_show_guide(truncated=True, file=True)
    settled_msg = IMSetupSessionSettled(
        owner_task_id=TaskId("task-1"),
        session_id="sess-1",
        platform="v014_im",
        name="main",
        status=IMSetupSessionState.READY,
    )
    binding = PluginPortBinding.create(
        instance_key=PluginInstanceKey(
            owner_kind=OwnerScopeKind.INSTANCE,
            owner_id="instance",
            name=PLUGIN_NAME,
            plugin_version=PluginVersion("0.1.0"),
        ),
        activation_message_id=MessageId("msg-1"),
        context_id=None,
        run_id=None,
    )
    registrar_proto_ok = isinstance(object(), FrozenExecutionRegistrarSource)

    return {
        "events": {
            "at_fire_at": at_source.fire_at,
            "every_max_fires": every_source.max_fires,
            "action_kinds": [
                msg_action.kind.value,
                spawn_action.kind.value,
                code_action.kind.value,
                EventActionKind.MSG.value,
            ],
            "hold_reason": SpawnHoldReason.CONSECUTIVE_FAILURES.value,
            "firing_ordinal": facts["fire_ordinal"],
        },
        "setup_contract": {
            "platform": setup_contract.platform,
            "parsed_platform": parsed_platform,
            "capabilities": [c.value for c in setup_contract.capabilities],
            "supported_media": [m.value for m in setup_contract.supported_media],
            "instructions": list(setup_contract.instructions),
            "agent_guidance": list(setup_contract.agent_guidance),
            "credential_sources": len(setup_contract.credential_sources),
            "runtime_checks": len(setup_contract.runtime_checks),
            "qr_ready_state": (
                setup_contract.qr_flow.ready_state if setup_contract.qr_flow else None
            ),
            "post_connect": len(setup_contract.post_connect),
        },
        "permissions": {
            "deferred_is_cancelled": deferred_is_cancelled,
            "requestable_count": len(req_perms),
            "alternatives_count": len(req_alts),
            "approval_call_prefix": approval_call.startswith(ESCALATION_CONTRACT),
        },
        "tool_result": {
            "repeats_plain_value": repeats,
            "has_presentation": tr_presentation.projector is not None,
            "has_visibility": PLUGIN_TOOL_RESULT_VISIBILITY.admit is TOOL_RESULT_ADMIT,
            "guide_contributor_id": tr_guide_contrib.contributor_id,
            "guide_name": str(tr_guide.name),
            "permission_denial_id": PERMISSION_DENIAL_CONTRIBUTOR_ID,
            "denial_guides_count": len(denial_guides),
        },
        "misc": {
            "is_dashboard_endpoint": dash_ok,
            "shell_owner_run_id": str(shell_owner.run_id),
            "truncated_guide_count": len(guide_lines),
            "settled_message_name": str(IM_SETUP_SESSION_SETTLED),
            "settled_status": settled_msg.status.value,
            "binding_run_id": binding.run_id,
            "context_run_id": context_run_id,
            "registrar_proto_checked": not registrar_proto_ok,
        },
    }


class V014ExtendedInspectResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: str
    port_run_id: str | None
    received: dict[str, object]
    summary: dict[str, object]


class V014ExtendedPortProvider:
    async def invoke(self, context: PluginPortContext) -> BaseModel:
        run_id = context.run_id
        summary = exercise_v014_abi_contracts(context_run_id=run_id)
        return V014ExtendedInspectResult(
            status="ok",
            port_run_id=None if run_id is None else str(run_id),
            received=dict(context.request),
            summary=summary,
        )


def build_port(ctx: PluginRuntimeContext) -> PluginPortHandler:
    del ctx
    return V014ExtendedPortProvider()


class V014ExtendedProbeTool(Tool):
    contract = tool_contract(
        name="v014_extended_probe",
        description="Exercise v0.1.4 ABI contracts from an installed plugin tool.",
        signature="await v014_extended_probe() -> dict[str, object]",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"v014_extended_abi.probe"}),
        ),
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        tier=ToolTier.SIGNED,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> JsonObject:
        return TypeAdapter(JsonObject).validate_python(
            await get_sandbox_ctx().sys_call("v014_extended_abi.probe", {})
        )


class V014ExtendedDriver:
    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return (
            kernel_op(
                "v014_extended_abi.probe",
                cls._probe,
                prepare=KernelPreparationBinding(cls._prepare, cls),
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(op.bind_to(self) for op in self.operation_declarations())

    async def shutdown(self) -> None:
        return None

    async def _prepare(
        self, arguments: JsonObject, context: StepKernelCtx
    ) -> PreparedEffectPort:
        del arguments, context
        return PreparedEffect(
            provider_input=_ProbeInput(),
            _execute=self._execute,
            requirements=(),
        )

    async def _execute(
        self, prepared: _ProbeInput, context: StepKernelCtx
    ) -> JsonObject:
        del prepared, context
        return exercise_v014_abi_contracts()

    async def _probe(self, arguments: JsonObject, context: object) -> JsonObject:
        del arguments, context
        return exercise_v014_abi_contracts()


def build_driver(ctx: PluginRuntimeContext) -> V014ExtendedDriver:
    del ctx
    return V014ExtendedDriver()


_MESSAGE_DEFINITION_0 = build_plugin_tool_result_definition(
    PLUGIN_NAME, scope=MessageScope.CONTEXT
)
_MESSAGE_PRESENTATION_0 = build_plugin_tool_result_presentation_registration(PLUGIN_NAME)


def message_definitions(*, scope: MessageScope) -> tuple[MessageDefinition, ...]:
    return (_MESSAGE_DEFINITION_0.model_copy(update={"scope": scope}),)


def message_presentations() -> tuple[MessagePresentationRegistration, ...]:
    return (_MESSAGE_PRESENTATION_0,)


def register(ctx: PluginContext) -> None:
    ctx.declare_tool_surface(
        PluginToolSurfaceDeclaration(
            tools=(V014ExtendedProbeTool,),
            kernel_op_registrars=(
                kernel_registrar_document(
                    PluginCallableReference(
                        module="dev.perdura/plugin.py", attribute="build_driver"
                    ),
                    V014ExtendedDriver.operation_declarations(),
                ),
            ),
        )
    )
    ctx.declare_port_surface(
        PluginPortSurfaceDocument(
            ports=(
                PluginPort(
                    name="v014_extended.inspect",
                    input_schema_ref="v014.schemas.InspectInput",
                    output_schema_ref="v014.schemas.InspectResult",
                    auth_mode=PluginPortAuth.HOST_BRIDGE_TOKEN,
                    description="Inspect v0.1.4 ABI compatibility.",
                ),
            ),
            providers=(
                PluginPortProviderDocument(
                    port_name="v014_extended.inspect",
                    factory=PluginCallableReference(
                        module="dev.perdura/plugin.py", attribute="build_port"
                    ),
                    timeout_ms=1_000,
                ),
            ),
        )
    )
