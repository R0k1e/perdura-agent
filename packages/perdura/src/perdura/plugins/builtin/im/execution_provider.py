"""Injectable IM syscall provider over canonical Gateway state and setup use cases."""

import secrets
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.execution.run_owned_operations import RunOwnedOperationPort
from perdura.abi.execution.syscall import (
    OperationOutcome,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.json import JsonObject, JsonValue, validate_json_object_projection
from perdura.abi.plugin.channel import (
    SentMessageDelivery,
    SentMessageDeliveryState,
)
from perdura.abi.plugin.endpoint import (
    parse_endpoint_id,
)
from perdura.abi.plugin.gateway import (
    GatewaySession,
    GatewaySessionLifecyclePort,
    GatewaySpecSource,
    IMActivationNextAction,
    IMActivationPhase,
    IMActivationResult,
    IMActivationStatus,
    IMConfiguredProfileRow,
    IMDeliveryTransport,
    IMDiscoveredSession,
    IMOperationPort,
    IMProviderSpec,
    gateway_profile_id,
    im_profile_status,
)
from perdura.abi.plugin.gateway_catalog import build_setup_contract
from perdura.abi.plugin.gateway_setup_calls import IM_MODULE_ROOT
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.im_activation_error import (
    im_activation_delivery_error,
    unconfirmed_greeting_action,
)
from perdura.abi.plugin.im_operation import IMOperation
from perdura.abi.plugin.im_profile import resolve_im_profile_owner
from perdura.abi.plugin.messaging_identity import (
    owns_setup_counterpart,
    read_im_profiles,
    resolve_im_account,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    PermissionLevel,
    PermissionRequirement,
    RuntimeResourcePermissionObject,
)
from perdura.abi.tool.control_status import ControlState, control_status
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithError,
    HandleCompletionWithResult,
    HandleOperationSubmission,
    IMActivationDelivery,
    IMActivationIdentity,
)
from perdura.plugins.builtin.im.activation_policy import im_verification_policy
from perdura.primitive.identities import ChannelId, MessageId
from pydantic import BaseModel, ConfigDict, Field

_ACTIVATION_ID_BYTES = 6


class IMProfileRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    platform: str = Field(min_length=1)
    name: str = Field(min_length=1)


class IMActivationRequest(IMProfileRequest):
    chat_id: str | None = Field(default=None, min_length=1)
    greeting: str = Field(min_length=1)


class IMCancelRequest(IMProfileRequest):
    operation_id: OperationId
    activation_id: str = Field(min_length=1)


class PreparedIMProfileRows(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    rows: tuple[IMConfiguredProfileRow, ...]


class PreparedIMSessionRows(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    account: MessagingAccountPermissionObject
    rows: tuple[IMDiscoveredSession, ...]


class PreparedIMDisconnect(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    account: MessagingAccountPermissionObject
    request: IMProfileRequest
    sessions: tuple[GatewaySession, ...]


class PreparedIMActivation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    account: MessagingAccountPermissionObject
    request: IMActivationRequest
    session: IMDiscoveredSession | None
    setup_person: str = ""
    setup_person_conversation: bool


@dataclass(frozen=True)
class IMExecutionProvider:
    """Freeze a selected IM account and conversation before transport effects."""

    gateway_specs: GatewaySpecSource

    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            kernel_op(
                operation.value,
                provider,
                prepare=KernelPreparationBinding(prepare, owner_type=cls),
                module=IM_MODULE_ROOT,
                ceiling=ceiling,
            )
            for operation, provider, prepare, ceiling in (
                (
                    IMOperation.ACTIVATE_FOR_CONTEXT,
                    cls._activate_for_context,
                    cls._prepare_activation,
                    SyscallCeiling.EXTERNAL,
                ),
                (
                    IMOperation.LIST_CONFIGURED,
                    cls._profile_rows,
                    cls._prepare_profiles,
                    SyscallCeiling.LOCAL,
                ),
                (
                    IMOperation.LIST_SESSIONS,
                    cls._session_rows,
                    cls._prepare_sessions,
                    SyscallCeiling.LOCAL,
                ),
                (
                    IMOperation.DISCONNECT,
                    cls._disconnect,
                    cls._prepare_disconnect,
                    SyscallCeiling.EXTERNAL,
                ),
                (
                    IMOperation.ACTIVATION_CANCEL,
                    cls._cancel_activation,
                    cls._prepare_cancel,
                    SyscallCeiling.LOCAL,
                ),
            )
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def shutdown(self) -> None:
        return None

    def _adapter_gateway_specs(self) -> tuple[IMProviderSpec, ...]:
        return tuple(
            spec
            for spec in self.gateway_specs.list_gateway_specs()
            if spec.delivery_transport is IMDeliveryTransport.ADAPTER
        )

    async def _prepare_profiles(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        if arguments:
            raise ValueError("im.list_configured requires empty arguments")
        requirement = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=ctx.instance_id, context_id=ctx.context_id
            ),
            level=PermissionLevel.READ,
        )
        await ctx.require_permissions(
            (requirement,),
            ownership=(requirement,),
            reason="Read this Context's configured IM profile metadata",
        )
        sessions = _sessions(ctx)
        runtime_profiles = {item.profile_id: item for item in sessions.profiles()}
        rows = []
        for spec in self._adapter_gateway_specs():
            contract = build_setup_contract(spec)
            service, config = await read_im_profiles(ctx, spec.platform)
            for configured in config.profiles:
                if not configured.enabled:
                    continue
                owner = resolve_im_profile_owner(
                    service.read_plugin_config_value_sources(), name=configured.name
                )
                profile_id = gateway_profile_id(owner, spec.platform, configured.name)
                runtime = (
                    sessions.profile_runtime(profile_id)
                    if profile_id in runtime_profiles
                    else _configured_without_runtime()
                )
                discovered = tuple(
                    item
                    for item in sessions.sessions(
                        platform=spec.platform, connection_name=configured.name
                    )
                    if item.profile_id == profile_id
                )
                rows.append(
                    IMConfiguredProfileRow.model_validate(
                        {
                            "platform": spec.platform,
                            "name": configured.name,
                            "scope": owner.scope.value,
                            **runtime,
                            "ingress_mechanisms": contract.ingress_mechanisms,
                            "inbound_supported": contract.inbound_supported,
                            "outbound_supported": contract.outbound_supported,
                            "attachment_supported": contract.attachment_supported,
                            "reply_addressable": contract.reply_addressable,
                            "requires_user_first_message": not configured.setup_principal
                            and _awaits_first_message(discovered),
                        }
                    )
                )
        return PreparedEffect(
            provider_input=PreparedIMProfileRows(rows=tuple(rows)),
            _execute=self._profile_rows,
            requirements=(requirement,),
            ownership=(requirement,),
        )

    async def _profile_rows(
        self, prepared: PreparedIMProfileRows, ctx: StepKernelCtx
    ) -> JsonValue:
        return [row.model_dump(mode="json") for row in prepared.rows]

    async def _prepare_sessions(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        request = IMProfileRequest.model_validate(arguments)
        account = await resolve_im_account(
            ctx, platform=request.platform, name=request.name
        )
        requirement = PermissionRequirement(object=account, level=PermissionLevel.READ)
        await ctx.require_permissions(
            (requirement,),
            reason="Inspect the exact IM account's discovered conversations",
        )
        profile_id = gateway_profile_id(account.owner, request.platform, request.name)
        rows = []
        for item in _sessions(ctx).sessions(
            platform=request.platform, connection_name=request.name
        ):
            if item.profile_id != profile_id:
                continue
            discovered = _discovered_session(item)
            binding = _run_operations(ctx).messaging.im_session_binding(
                platform=request.platform,
                name=request.name,
                chat_id=discovered.session_id,
            )
            rows.append(
                discovered.model_copy(
                    update={
                        "status": binding.status.value,
                        "channel_id": binding.channel_id,
                        "owner_context_id": binding.owner_context_id,
                    }
                )
            )
        seen = {row.session_id for row in rows}
        for discovered in _run_operations(ctx).messaging.setup_conversations(account):
            if discovered.session_id in seen:
                continue
            binding = _run_operations(ctx).messaging.im_session_binding(
                platform=request.platform,
                name=request.name,
                chat_id=discovered.session_id,
            )
            rows.append(
                discovered.model_copy(
                    update={
                        "status": binding.status.value,
                        "channel_id": binding.channel_id,
                        "owner_context_id": binding.owner_context_id,
                    }
                )
            )
        return PreparedEffect(
            provider_input=PreparedIMSessionRows(account=account, rows=tuple(rows)),
            _execute=self._session_rows,
            requirements=(requirement,),
        )

    async def _session_rows(
        self, prepared: PreparedIMSessionRows, ctx: StepKernelCtx
    ) -> JsonValue:
        return [row.model_dump(mode="json") for row in prepared.rows]

    async def _prepare_activation(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        request = IMActivationRequest.model_validate(arguments)
        account = await resolve_im_account(
            ctx, platform=request.platform, name=request.name
        )
        read = PermissionRequirement(object=account, level=PermissionLevel.READ)
        await ctx.require_permissions(
            (read,), reason="Resolve the explicitly selected IM conversation"
        )
        profile_id = gateway_profile_id(account.owner, request.platform, request.name)
        setup_person = ""
        session = None
        if request.chat_id is None:
            _service, config = await read_im_profiles(ctx, request.platform)
            setup_person = next(
                (
                    profile.setup_principal
                    for profile in config.profiles
                    if profile.name == request.name and profile.enabled
                ),
                "",
            )
            if not setup_person:
                raise ValueError(
                    "IM activation requires an explicit discovered chat_id or a verified setup person"
                )
            counterpart_id = setup_person
        else:
            matching = tuple(
                _discovered_session(item)
                for item in _sessions(ctx).sessions(
                    platform=request.platform, connection_name=request.name
                )
                if item.profile_id == profile_id
                and _provider_session_id(item) == request.chat_id
            )
            known = {row.session_id: row for row in matching}
            known.update(
                (row.session_id, row)
                for row in _run_operations(ctx).messaging.setup_conversations(account)
                if row.session_id == request.chat_id
            )
            if len(known) != 1:
                raise ValueError(
                    "IM activation requires one explicitly discovered or authenticated setup conversation"
                )
            session = next(iter(known.values()))
            counterpart_id = session.session_id
        counterpart = PermissionRequirement(
            object=MessagingCounterpartPermissionObject(
                instance_id=ctx.instance_id,
                account=account,
                counterpart_kind=MessagingCounterpartKind.CHAT,
                counterpart_id=counterpart_id,
            ),
            level=PermissionLevel.READ_WRITE,
        )
        account_write = PermissionRequirement(
            object=account, level=PermissionLevel.READ_WRITE
        )
        owned_session = await owns_setup_counterpart(ctx, account, counterpart_id)
        ownership = (counterpart,) if owned_session else ()
        return PreparedEffect(
            provider_input=PreparedIMActivation(
                account=account,
                request=request,
                session=session,
                setup_person=setup_person,
                setup_person_conversation=owned_session,
            ),
            _execute=self._activate_for_context,
            requirements=(account_write, counterpart),
            ownership=ownership,
        )

    async def _activate_for_context(
        self, prepared: PreparedIMActivation, ctx: StepKernelCtx
    ) -> JsonObject:
        request = prepared.request
        current = await resolve_im_account(
            ctx, platform=request.platform, name=request.name
        )
        if current != prepared.account:
            raise PermissionError("IM account changed after activation preparation")
        activation_id = secrets.token_hex(_ACTIVATION_ID_BYTES)
        operation_id = OperationId(
            f"handle:im-activation:{ctx.context_id}:{activation_id}"
        )
        operations = _run_operations(ctx)
        if prepared.setup_person:
            correlation = await operations.messaging.post_setup_person_greeting(
                {
                    "platform": request.platform,
                    "name": request.name,
                    "chat_id": request.chat_id,
                    "greeting": request.greeting,
                },
                person=prepared.setup_person,
                account=prepared.account,
                ctx=ctx,
                activation_id=operation_id,
            )
            await operations.submit_handle_operation(
                HandleOperationSubmission(
                    operation_id=operation_id,
                    identity=IMActivationIdentity(
                        activation_id=activation_id,
                        platform=request.platform,
                        name=request.name,
                        delivery=correlation,
                    ),
                    operation=IMOperation.ACTIVATION.value,
                    timeout_seconds=None,
                )
            )
            return {
                "operation_id": str(operation_id),
                "activation_id": activation_id,
                "platform": request.platform,
                "name": request.name,
            }
        if prepared.session is None:
            raise ValueError("Explicit activation lost its prepared conversation")
        result = await _attach_and_greet(
            {
                "platform": request.platform,
                "name": request.name,
                "chat_id": request.chat_id,
                "greeting": request.greeting,
            },
            ctx,
            session=prepared.session,
            account=prepared.account,
            greeting_text=request.greeting,
            activation_id=operation_id,
        )
        if prepared.setup_person_conversation:
            result = _as_setup_person_conversation(result)
        activation = IMActivationResult.model_validate(result)
        pending = bool(activation.verification_message_id)
        identity = IMActivationIdentity(
            activation_id=activation_id,
            platform=request.platform,
            name=request.name,
            delivery=(
                IMActivationDelivery(
                    channel_id=ChannelId(activation.channel_id),
                    session_id=activation.attached_session_id,
                    message_id=MessageId(activation.verification_message_id),
                    setup_person_conversation=activation.setup_person_conversation,
                )
                if pending
                else None
            ),
        )
        await operations.submit_handle_operation(
            HandleOperationSubmission(
                operation_id=operation_id,
                identity=identity,
                operation=IMOperation.ACTIVATION.value,
                timeout_seconds=None,
            )
        )
        if not pending:
            completion = (
                HandleCompletionWithError(
                    operation_id=operation_id,
                    identity=identity,
                    operation=IMOperation.ACTIVATION.value,
                    status=(
                        OperationOutcome.OUTCOME_UNKNOWN
                        if activation.verification_possibly_delivered
                        else OperationOutcome.FAILED
                    ),
                    error=im_activation_delivery_error(activation),
                )
                if activation.status is IMActivationStatus.ATTACHED_VERIFICATION_FAILED
                else HandleCompletionWithResult(
                    operation_id=operation_id,
                    identity=identity,
                    operation=IMOperation.ACTIVATION.value,
                    result=SyscallResult(value=result),
                )
            )
            await operations.complete_handle_operation(completion)
        return {
            "operation_id": str(operation_id),
            "activation_id": activation_id,
            "platform": request.platform,
            "name": request.name,
        }

    async def _prepare_disconnect(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        request = IMProfileRequest.model_validate(arguments)
        account = await resolve_im_account(
            ctx, platform=request.platform, name=request.name
        )
        profile_id = gateway_profile_id(account.owner, request.platform, request.name)
        sessions = tuple(
            item
            for item in _sessions(ctx).sessions(
                platform=request.platform, connection_name=request.name
            )
            if item.profile_id == profile_id
        )
        requirement = PermissionRequirement(
            object=account, level=PermissionLevel.READ_WRITE
        )
        held = any(
            item.profile_id == profile_id and not item.retired
            for item in _sessions(ctx).profiles()
        )
        ownership = (
            (requirement,)
            if held and account.owner == IMProfileOwner.context(ctx.context_id)
            else ()
        )
        return PreparedEffect(
            provider_input=PreparedIMDisconnect(
                account=account, request=request, sessions=sessions
            ),
            _execute=self._disconnect,
            requirements=(requirement,),
            ownership=ownership,
        )

    async def _disconnect(
        self, prepared: PreparedIMDisconnect, ctx: StepKernelCtx
    ) -> JsonObject:
        request = prepared.request
        if (
            await resolve_im_account(ctx, platform=request.platform, name=request.name)
            != prepared.account
        ):
            raise PermissionError("IM account changed after disconnect preparation")
        result = await _access(ctx).im_operations.disconnect(
            platform=request.platform, name=request.name
        )
        for session in prepared.sessions:
            await _sessions(ctx).remove(
                session.session_id, operation_id=ctx.operation_id
            )
        return result

    async def _prepare_cancel(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        request = IMCancelRequest.model_validate(arguments)
        record = _run_operations(ctx).handle_operation_record(request.operation_id)
        if record is None or record.context_id != ctx.context_id:
            raise PermissionError("IM activation belongs to another Context")
        requirement = PermissionRequirement(
            object=RuntimeResourcePermissionObject(
                instance_id=ctx.instance_id,
                context_id=ctx.context_id,
                resource_kind="im_activation",
                resource_identity=str(request.operation_id),
            ),
            level=PermissionLevel.READ_WRITE,
        )
        return PreparedEffect(
            provider_input=request,
            _execute=self._cancel_activation,
            requirements=(requirement,),
            ownership=(requirement,),
        )

    async def _cancel_activation(
        self, prepared: IMCancelRequest, ctx: StepKernelCtx
    ) -> JsonObject:
        operations = _run_operations(ctx)
        record = operations.handle_operation_record(prepared.operation_id)
        if record is None or record.context_id != ctx.context_id:
            raise PermissionError("IM activation belongs to another Context")
        if record.outcome is not None:
            return control_status(ControlState.ALREADY_ENDED)
        arguments = record.request.arguments
        if not isinstance(arguments, dict):
            raise PermissionError("IM activation has no recorded identity")
        from_identity = arguments.get("identity")
        identity = IMActivationIdentity.model_validate(from_identity)
        if (
            identity.activation_id != prepared.activation_id
            or identity.platform != prepared.platform
            or identity.name != prepared.name
        ):
            raise PermissionError("IM activation cancellation names another identity")
        await operations.complete_context_handle_operation(
            HandleCompletionWithError(
                operation_id=prepared.operation_id,
                identity=identity,
                operation=IMOperation.ACTIVATION.value,
                status=OperationOutcome.CANCELLED,
                error=SyscallError(
                    category=SyscallErrorCategory.EXTERNAL,
                    code=SyscallErrorCode("im_activation_cancelled"),
                    developer=DeveloperDiagnostic(
                        summary="IM activation was cancelled"
                    ),
                    agent_sentence=stated_text_sentence(
                        None,
                        "IM activation was cancelled",
                        FailureClause.DID_NOT_COMPLETE,
                        subject="This call",
                    ),
                    details={"platform": prepared.platform, "name": prepared.name},
                ),
            )
        )
        return control_status(ControlState.CANCELLED)


async def _attach(
    arguments: dict[str, object],
    ctx: StepKernelCtx,
    *,
    session: IMDiscoveredSession,
    account: MessagingAccountPermissionObject,
) -> str:
    attach_data = _json_result(
        await _run_operations(ctx).messaging.attach_im_session_for_activation(
            _json_object(arguments), session=session, account=account, ctx=ctx
        ),
        location="IMExecutionProvider activation attach",
    )
    return _required_result_text(
        attach_data, "channel_id", location="IMExecutionProvider activation attach"
    )


async def _attach_and_greet(
    arguments: dict[str, object],
    ctx: StepKernelCtx,
    *,
    session: IMDiscoveredSession,
    account: MessagingAccountPermissionObject,
    greeting_text: str,
    activation_id: OperationId,
) -> JsonObject:
    """Attach a discovered session and post its verification greeting once."""

    channel_id = await _attach(arguments, ctx, session=session, account=account)
    run_operations = _run_operations(ctx)
    policy = im_verification_policy(session.platform)
    if not policy.outbound_supported:
        return _activation_connected(
            session=session,
            channel_id=channel_id,
            verification_message_id="",
            verification_supported=False,
        )
    try:
        generation = 0
        abandoned: SentMessageDelivery | None = None
        greeting = run_operations.messaging.owned_message_delivery(
            channel_id=channel_id,
            identity=_verification_greeting_identity(ctx, generation),
        )
        while (
            greeting is not None
            and greeting.state is SentMessageDeliveryState.FAILED
            and not greeting.possibly_delivered
        ):
            abandoned = greeting
            generation += 1
            greeting = run_operations.messaging.owned_message_delivery(
                channel_id=channel_id,
                identity=_verification_greeting_identity(ctx, generation),
            )
        replaced = abandoned if greeting is None else None
        if greeting is None:
            greeting = await run_operations.messaging.post_owned_message(
                channel_id=channel_id,
                identity=_verification_greeting_identity(ctx, generation),
                text=greeting_text,
                account=account,
                activation_id=activation_id,
            )
    except Exception as verification_error:
        return _activation_verification_failed(
            session=session,
            channel_id=channel_id,
            error_type=type(verification_error).__name__,
            error=str(verification_error),
        )
    return _activation_from_greeting_delivery(
        session=session,
        channel_id=channel_id,
        delivery=greeting,
        abandoned_predecessor=replaced,
    )


def _configured_without_runtime() -> JsonObject:
    return {
        "status": im_profile_status(
            failed=False,
            runtime_ready=False,
            configured=True,
        ).value,
        "generation_id": "",
        "failure_stage": "",
        "last_error_type": "",
        "last_error": "",
        "guide": "",
    }


def _awaits_first_message(discovered: tuple[GatewaySession, ...]) -> bool:
    """A profile no session was discovered for needs a person to write first.

    The one statement of that fact for a listing row.
    """

    return not discovered


def _profile(arguments: dict[str, object], *, operation: str) -> tuple[str, str]:
    platform = str(arguments.get("platform") or "").strip()
    name = str(arguments.get("name") or "").strip()
    if not platform or not name:
        raise ValueError(
            f"{operation}: platform and name must be non-empty strings; "
            f"platform={platform!r} name={name!r}"
        )
    return platform, name


def _as_setup_person_conversation(result: JsonObject) -> JsonObject:
    return (
        IMActivationResult.model_validate(result)
        .model_copy(update={"setup_person_conversation": True})
        .model_dump(mode="json")
    )


def _json_object(arguments: dict[str, object]) -> JsonObject:
    return validate_json_object_projection(
        arguments,
        location="IMExecutionProvider arguments",
    )


@runtime_checkable
class IMExecutionContext(Protocol):
    @property
    def gateway_sessions(self) -> GatewaySessionLifecyclePort: ...

    @property
    def im_operations(self) -> IMOperationPort: ...

    @property
    def run_owned_operations(self) -> RunOwnedOperationPort: ...


def _access(ctx: StepKernelCtx) -> IMExecutionContext:
    if isinstance(ctx, IMExecutionContext):
        return ctx
    raise RuntimeError(
        "IMExecutionProvider requires gateway_sessions and im_operations "
        "Step capabilities"
    )


def _sessions(ctx: StepKernelCtx) -> GatewaySessionLifecyclePort:
    return _access(ctx).gateway_sessions


def _run_operations(ctx: StepKernelCtx) -> RunOwnedOperationPort:
    return _access(ctx).run_owned_operations


def _provider_session_id(session: GatewaySession) -> str:
    parsed = parse_endpoint_id(str(session.session_id))
    if parsed is None or not parsed.session:
        raise ValueError(
            "IMExecutionProvider requires canonical IM session identity; "
            f"session_id={session.session_id!r}"
        )
    return parsed.session


def _discovered_session(session: GatewaySession) -> IMDiscoveredSession:
    return IMDiscoveredSession(
        platform=session.platform,
        name=session.connection_name,
        session_id=_provider_session_id(session),
        title=session.title,
        display_name=session.display_name,
    )


def _json_result(result: object, *, location: str) -> JsonObject:
    return validate_json_object_projection(result, location=location)


def _required_result_text(
    result: JsonObject,
    field: str,
    *,
    location: str,
) -> str:
    value = result.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{location}: expected non-empty {field}; actual={value!r}")
    return value.strip()


def _activation_connected(
    *,
    session: IMDiscoveredSession,
    channel_id: str,
    verification_message_id: str,
    verification_supported: bool = True,
) -> JsonObject:
    return IMActivationResult(
        status=IMActivationStatus.CONNECTED,
        platform=session.platform,
        name=session.name,
        activation_phase=IMActivationPhase.TASK_ATTACHED,
        next_action=IMActivationNextAction.USE_ATTACHED_SESSION,
        context_addressable=True,
        attached_session_id=session.session_id,
        channel_id=channel_id,
        verification_supported=verification_supported,
        verification_delivered=verification_supported,
        verification_message_id=verification_message_id,
    ).model_dump(mode="json")


def _activation_from_greeting_delivery(
    *,
    session: IMDiscoveredSession,
    channel_id: str,
    delivery: SentMessageDelivery,
    abandoned_predecessor: SentMessageDelivery | None,
) -> JsonObject:
    """State an activation from the provider delivery of its greeting.

    ``connected`` is the provider's acknowledgement and nothing weaker, on a
    first call and on every later one. A greeting still on its way is pending.
    A greeting no provider delivery exists for, or whose delivery was
    abandoned, is a failure with that cause.
    """

    if delivery.state is SentMessageDeliveryState.DELIVERED:
        return _activation_connected(
            session=session,
            channel_id=channel_id,
            verification_message_id=str(delivery.message_id),
        )
    if delivery.state is SentMessageDeliveryState.PENDING:
        return IMActivationResult(
            status=IMActivationStatus.ATTACHED_VERIFICATION_PENDING,
            platform=session.platform,
            name=session.name,
            activation_phase=IMActivationPhase.TASK_ATTACHED,
            next_action=IMActivationNextAction.AWAIT_VERIFICATION,
            context_addressable=False,
            attached_session_id=session.session_id,
            channel_id=channel_id,
            verification_delivered=False,
            verification_message_id=str(delivery.message_id),
            verification_error_type=(
                ""
                if abandoned_predecessor is None
                else abandoned_predecessor.error_category
            ),
            verification_error=(
                ""
                if abandoned_predecessor is None
                else abandoned_predecessor.error_detail
            ),
            verification_possibly_delivered=(
                abandoned_predecessor is not None
                and abandoned_predecessor.possibly_delivered
            ),
        ).model_dump(mode="json")
    if delivery.state is SentMessageDeliveryState.FAILED:
        failed = _activation_verification_failed(
            session=session,
            channel_id=channel_id,
            error_type=delivery.error_category,
            error=delivery.error_detail,
            possibly_delivered=delivery.possibly_delivered,
        )
        failed["verification_message_id"] = str(delivery.message_id)
        return failed
    return _activation_verification_failed(
        session=session,
        channel_id=channel_id,
        error_type=delivery.state.value,
        error=(
            "the verification greeting has no provider delivery, so nothing "
            f"can acknowledge it; message_id={delivery.message_id!r} "
            f"channel_id={channel_id!r}"
        ),
    )


def _activation_verification_failed(
    *,
    session: IMDiscoveredSession,
    channel_id: str,
    error_type: str,
    error: str,
    possibly_delivered: bool = False,
) -> JsonObject:
    return IMActivationResult(
        status=IMActivationStatus.ATTACHED_VERIFICATION_FAILED,
        platform=session.platform,
        name=session.name,
        activation_phase=IMActivationPhase.TASK_ATTACHED,
        next_action=unconfirmed_greeting_action(possibly_delivered),
        context_addressable=False,
        attached_session_id=session.session_id,
        channel_id=channel_id,
        verification_delivered=False,
        verification_error_type=error_type,
        verification_error=error,
        verification_possibly_delivered=possibly_delivered,
    ).model_dump(mode="json")


def _verification_greeting_identity(ctx: StepKernelCtx, generation: int) -> str:
    """The identity of the greeting one call posts in a session Channel.

    Activation owns its greeting by this name instead of looking for it in the
    Channel's history, so no traffic in the Channel and no run that withholds
    history makes the call, made again, post a second one. A generation is used up only
    by an abandoned delivery; the next one names its replacement.
    """

    return f"im-verification-greeting:{ctx.operation_id}:{generation}"


__all__ = [
    "IMExecutionContext",
    "IMExecutionProvider",
    "IMOperationPort",
]
