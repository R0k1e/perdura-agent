"""Prepare the Context calls of a CodeRun for the shared driver.

A CodeRun speaks for its whole Context: it names no Run, so it delegates,
creates and sends with the Context's own identity.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial

from perdura.abi.context_reference import ReferenceRecord
from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.context_operation_names import (
    CONTEXT_CREATION_OPERATIONS,
    ContextHostOperation,
)
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextCreateOptions,
    ContextDelegateRequest,
    ContextFetchRequest,
    ContextHistoryRequest,
    ContextReferenceRequest,
    ContextRequest,
    ContextSendRequest,
    ContextTargetRequest,
    DeliveredFile,
    validate_context_request,
)
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import (
    JsonObject,
    JsonValue,
    validate_json_object_projection,
)
from perdura.abi.notice.message import EndpointMessageSource, MessageSourceKind
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.host_ports import (
    PermissionTargetEvidence,
    PreparedEffect,
    PreparedEffectPort,
)
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequirement,
    workspace_folder_object,
)
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextNotFoundError,
    require_context_control_access,
)
from perdura.app.context_agent_reads import context_execution_history
from perdura.app.context_capabilities import ContextCapabilitiesQuery
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.app.context_delegation import Attach
from perdura.app.plugin_host.code_run_tool_surface import absent_operations
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.coderun.host_services import CodeHostServices
from perdura.infra.runtime.context_agent_creation import ContextAgentCreation
from perdura.infra.runtime.execution.recorded_call import RecordedCall
from perdura.kernel.communication.context_opening import parent_context_channel_id
from perdura.kernel.context.export_commands import (
    ATTACH_CONTEXT_REFERENCE,
    AttachContextReference,
)
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.run.runtime_projection import (
    flags_for_a_child,
    instance_flags,
)
from perdura.primitive.identities import ContextId

# What code does with its Context's own identity. The rest is prepared as for a
# Step, under the same checks.
_PREPARED_HERE = frozenset(
    {
        *CONTEXT_CREATION_OPERATIONS,
        ContextHostOperation.SEND,
        ContextHostOperation.DELEGATE,
        ContextHostOperation.REFERENCE,
        ContextHostOperation.HISTORY,
        ContextHostOperation.CAPABILITIES,
    }
)
_READS = frozenset({ContextHostOperation.HISTORY, ContextHostOperation.CAPABILITIES})


def require_available_to_code(
    registry: PluginRegistry,
    configuration: ResolvedContext,
    name: str,
    arguments: JsonObject,
    *,
    caller: ContextId,
) -> None:
    """Refuse a call that no Tool or Handle offers code of this Agent."""

    if name in absent_operations(registry):
        raise ContextAccessDenied(f"{name} is not available to code")
    availabilities = registry.syscall_availabilities(name)
    if not availabilities:
        # Internal to ``me`` and Handles; its typed preparation decides.
        return
    # Any callable that offers the operation to this Agent admits it; the
    # Plugin that performs it checks its own callables again.
    if not any(
        availability.allows(configuration.layer, caller=caller, arguments=arguments)
        for availability in availabilities
    ):
        raise ContextAccessDenied(f"{name} is not available to this Agent and target")


@dataclass(frozen=True)
class CodeContextOperations:
    """The Context operations of one recorded call this Context's code made."""

    runtime: CodeHostServices
    call: RecordedCall
    conversations: ContextConversationDispatcher
    creation: ContextAgentCreation
    capabilities: ContextCapabilitiesQuery
    security: RequestFlags
    attach: Callable[[tuple[str, ...], ContextId], Attach | None]
    item_value: Callable[[WorkItemRecord], JsonObject]

    async def prepare(
        self,
        operation: ContextHostOperation,
        request: ContextRequest,
        *,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort:
        validate_context_request(operation, request)
        if operation not in _PREPARED_HERE:
            return await self.runtime.authorities.operations.prepare(
                operation, request, ctx=ctx
            )
        target_id = (
            request.context_id
            if isinstance(request, ContextTargetRequest)
            else self.call.context_id
        )
        async with self.call.coordinator.hold():
            await self._current_held(operation, request)
            owned = await self._is_own_held(target_id)
        target = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=ctx.instance_id, context_id=target_id
            ),
            level=PermissionLevel.READ
            if operation in _READS
            else PermissionLevel.READ_WRITE,
        )
        ownership = (target,) if owned else ()
        # An Agent this one does not own is refused where the call executes.
        requirements = (target,) if owned or operation in _READS else ()

        def effect[Request: ContextRequest](
            admitted: Request,
            execute: Callable[[Request, StepKernelCtx], Awaitable[JsonValue]],
            *asked: PermissionTargetEvidence,
        ) -> PreparedEffectPort:
            return PreparedEffect(
                provider_input=admitted,
                _execute=execute,
                requirements=(
                    *requirements,
                    *(
                        PermissionRequirement(
                            object=item.object, level=PermissionLevel.READ_WRITE
                        )
                        for item in asked
                    ),
                ),
                ownership=ownership,
                target_evidence=asked,
            )

        match request:
            case ContextCreateOptions():
                folder = self.creation.admit_options(request, operation)
                create = partial(self._create, operation, folder)
                if folder is None:
                    return effect(request, create)
                # The person answers the folder itself before anything opens.
                return effect(
                    request,
                    create,
                    PermissionTargetEvidence(
                        object=workspace_folder_object(
                            ctx.instance_id, self.call.context_id, folder
                        ),
                        reason=f"Open a workspace in this folder: {folder}",
                    ),
                )
            case ContextSendRequest():
                return effect(request, self._send)
            case ContextDelegateRequest():
                return effect(request, self._delegate)
            case ContextReferenceRequest():
                return effect(request, self._reference)
            case ContextHistoryRequest():
                return effect(request, self._history)
            case ContextTargetRequest() if (
                operation is ContextHostOperation.CAPABILITIES
            ):
                return effect(request, self._capabilities)
            case _:
                raise OperationRefused(
                    f"Code cannot call {operation.value}, so nothing was done.",
                    details={"operation": operation.value},
                )

    async def delivered_file(
        self,
        caller: ContextCaller,
        request: ContextFetchRequest,
        *,
        preparation: bool,
    ) -> DeliveredFile:
        return await self.runtime.authorities.operations.delivered_file(
            caller, request, preparation=preparation
        )

    async def _current_held(
        self, operation: ContextHostOperation, request: ContextRequest
    ) -> ContextNow:
        arguments = validate_json_object_projection(
            request.model_dump(mode="json", exclude_unset=True),
            location="Context call of code",
        )
        state = await self.call.validate(operation.value, arguments)
        configurations = self.runtime.configurations
        configuration = await configurations.configuration_for_held(state)
        require_available_to_code(
            configurations.runtime_for(configuration).registry,
            configuration,
            operation.value,
            arguments,
            caller=state.record.context_id,
        )
        return state

    async def _is_own_held(self, target_id: ContextId) -> bool:
        source_id = self.call.context_id
        if target_id == source_id:
            return True
        try:
            target = await self.runtime.contexts.now(target_id)
        except ContextNotFoundError:
            return False
        return target.record.parent_context_id == source_id

    async def _create(
        self,
        operation: ContextHostOperation,
        folder: str | None,
        request: ContextCreateOptions,
        _ctx: StepKernelCtx,
    ) -> JsonObject:
        call = self.call
        async with call.coordinator.hold():
            state = await self._current_held(operation, request)
            if call.sources is not None:
                await call.sources.confirm_held()
            policy = await self.runtime.configurations.runtime_file_policy(state)
            receipt = await self.creation.create_from_code_held(
                state,
                request,
                operation,
                operation_id=call.operation_id,
                folder=folder,
                child_flags=flags_for_a_child(
                    self.security, instance=instance_flags(policy)
                ),
            )
        return validate_json_object_projection(
            receipt.model_dump(mode="json"), location="Agent creation receipt"
        )

    async def _send(
        self, request: ContextSendRequest, _ctx: StepKernelCtx
    ) -> JsonObject:
        call = self.call
        message_id = await self.conversations.send_from_code_operation(
            call.context_id,
            call.operation_origin,
            call.operation_id,
            request,
            attach=self.attach(request.files, request.context_id),
        )
        return {
            "message_id": str(message_id),
            "channel_id": str(
                parent_context_channel_id(request.context_id, call.context_id)
            ),
        }

    async def _delegate(
        self, request: ContextDelegateRequest, _ctx: StepKernelCtx
    ) -> JsonObject:
        call = self.call
        return self.item_value(
            await self.conversations.delegate_from_code_operation(
                call.context_id,
                call.operation_origin,
                call.operation_id,
                request,
                attach=self.attach(request.files, request.context_id),
            )
        )

    async def _capabilities(
        self, request: ContextTargetRequest, _ctx: StepKernelCtx
    ) -> JsonValue:
        async with self.call.coordinator.hold():
            state = await self._current_held(ContextHostOperation.CAPABILITIES, request)
            if not await self._is_own_held(request.context_id):
                raise PermissionError(
                    "Only an Agent itself and the one that opened it read its "
                    "capabilities"
                )
            view = await self.capabilities.read_held(
                state
                if request.context_id == self.call.context_id
                else await self.runtime.contexts.now(request.context_id)
            )
        return view.model_dump(mode="json")

    async def _reference(
        self, request: ContextReferenceRequest, _ctx: StepKernelCtx
    ) -> JsonObject:
        call = self.call
        async with call.coordinator.hold():
            await self._current_held(ContextHostOperation.REFERENCE, request)
            exports = self.runtime.authorities.exports
            export = await exports.resolve_version_held(
                request.source_context_id,
                request.export_id,
                request.version,
                grantee=request.context_id,
            )
            command_id = call.command_id(ContextHostOperation.REFERENCE.value)
            reference = ReferenceRecord(
                reference_id=derive_message_id(command_id, 0),
                owner_context_id=request.context_id,
                source_context_id=request.source_context_id,
                export_id=request.export_id,
                mode=request.mode,
                version=request.version,
                label=export.label,
            )
            await call.access.submit_target(
                call.caller,
                request.context_id,
                Command(
                    command_id=command_id,
                    name=ATTACH_CONTEXT_REFERENCE,
                    data=AttachContextReference(
                        reference=reference,
                        message_id=reference.reference_id,
                        occurred_at=call.clock(),
                        source=EndpointMessageSource(
                            kind=MessageSourceKind.ENDPOINT,
                            endpoint_id=context_endpoint_id(call.context_id),
                        ),
                    ),
                ),
            )
        return validate_json_object_projection(
            reference.model_dump(mode="json"), location="Agent reference"
        )

    async def _history(
        self, request: ContextHistoryRequest, _ctx: StepKernelCtx
    ) -> JsonObject:
        call = self.call
        configurations = self.runtime.configurations
        async with call.coordinator.hold():
            state = await self._current_held(ContextHostOperation.HISTORY, request)
            target = (
                state
                if request.context_id == call.context_id
                else await self.runtime.contexts.now(request.context_id)
            )
            require_context_control_access(
                await configurations.lineage_for_held(target),
                call.context_id,
                FileAccess.READ_ONLY,
            )
            reader = await configurations.configuration_for_held(state)
            page = await context_execution_history(
                self.runtime.contexts,
                request.context_id,
                limit=request.limit,
                step_seq=request.step_seq,
                before=request.before,
                work_item_id=request.work_item_id,
                subscription_id=request.subscription_id,
                refs=request.refs,
                timezone_name=reader.settings.user_timezone,
            )
            return page.response(request.context_id)


__all__ = ["CodeContextOperations", "require_available_to_code"]
