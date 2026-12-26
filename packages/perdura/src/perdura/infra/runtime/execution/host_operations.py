"""Prepare the Host operations of a call, and commit each under one hold."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import anyio
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.event_operations import EventRequest
from perdura.abi.execution.plugin_operations import PluginRequest
from perdura.abi.execution.run_owned_operations import (
    EventOperation,
    InteractionOperation,
    PluginOperation,
    SkillOperation,
    WorkOperation,
)
from perdura.abi.execution.work_operations import (
    WorkCancelRequest,
    WorkCreateRequest,
    WorkRequest,
)
from perdura.abi.json import (
    JsonObject,
    JsonValue,
    validate_json_object_projection,
)
from perdura.abi.plugin.channel import (
    ChannelOperation,
    ChannelSendIntent,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.host_ports import (
    PreparedEffect,
    PreparedEffectPort,
)
from perdura.abi.plugin.ownership import (
    IMProfileOwner,
)
from perdura.abi.plugin.permission import (
    PermissionLevel,
)
from perdura.abi.plugin.security import (
    NamedSecretBindings,
    SecretBindingMetadata,
)
from perdura.app.context_actor_access import (
    ContextAccessDenied,
)
from perdura.app.plugin_agent_use_cases import PluginAgentUseCasesPort
from perdura.app.prepared_communication_targets import (
    StepChannelTargetAuthority,
    channel_target_requirements,
)
from perdura.app.reclaimed_workspace_reopening import deliver_to_workspace
from perdura.infra.runtime.execution.call_conversations import CallConversations
from perdura.infra.runtime.execution.call_files import CallFiles
from perdura.infra.runtime.execution.call_secrets import CallSecrets
from perdura.infra.runtime.execution.recorded_call import RecordedCall
from perdura.infra.runtime.execution.run_communication_operations import (
    PreparedCrossContextChannelSend,
)
from perdura.infra.runtime.execution.run_event_operations import EventServices
from perdura.infra.runtime.execution.run_interaction_operations import (
    PreparedInteractionQuery,
)
from perdura.infra.runtime.execution.run_work_operations import RunWorkOperations
from perdura.kernel.communication.channel_rows import channel_owner, is_member
from perdura.kernel.context.now import ContextNow
from perdura.primitive.identities import (
    ContextId,
    OperationId,
)


@dataclass(frozen=True)
class HostOperations:
    call: RecordedCall
    files: CallFiles
    conversations: CallConversations
    secrets: CallSecrets
    events: EventServices
    plugin_agent: PluginAgentUseCasesPort
    cancel_delegated: Callable[[WorkCancelRequest, OperationId], Awaitable[JsonObject]]

    async def prepare_work(
        self, operation: WorkOperation, request: WorkRequest, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        arguments = validate_json_object_projection(
            request.model_dump(mode="json", exclude_unset=True),
            location="Work canonical source proof",
        )
        async with self.call.coordinator.hold():
            await self.call.validate(operation.value, arguments)
            if operation is WorkOperation.CANCEL and request.context_id not in {
                None,
                self.call.context_id,
            }:
                return self._prepare_delegated_cancel(request)
            if isinstance(request, WorkCreateRequest):
                for ref in request.initial_refs:
                    if (
                        await self.call.contexts.get_message(self.call.context_id, ref)
                        is None
                    ):
                        raise PermissionError(
                            "WorkItem citation does not belong to this Context"
                        )
            prepared = await RunWorkOperations(self.call, self.files).prepare(
                operation, request, ctx
            )

        return self.call.committed_under_hold(prepared)

    def _prepare_delegated_cancel(self, request: WorkRequest) -> PreparedEffectPort:
        """Ask the owner of a WorkItem this Agent delegated to stop it."""

        if not isinstance(request, WorkCancelRequest):
            raise PermissionError("Work Handle receiver belongs to another Context")

        async def execute(
            target: WorkCancelRequest, _execution: StepKernelCtx
        ) -> JsonValue:
            return await self.cancel_delegated(target, self.call.operation_id)

        return PreparedEffect(provider_input=request, _execute=execute, requirements=())

    async def prepare_event(
        self, operation: EventOperation, request: EventRequest, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        arguments = validate_json_object_projection(
            request.model_dump(mode="json", exclude_unset=True),
            location="Event canonical source proof",
        )
        async with self.call.coordinator.hold():
            state = await self.call.validate(operation.value, arguments)
            await self.call.may_read_context_held(
                "Read the actual Context event and credential declarations"
            )
            queries = self.call.configurations
            configuration = queries.resolve_lineage(
                await queries.lineage_for_held(state)
            )
            bindings = NamedSecretBindings(
                {
                    str(item.name): SecretBindingMetadata(
                        name=item.name,
                        owner=IMProfileOwner.context(item.origin.context_id),
                        binding_identity=item.binding.binding_identity,
                    )
                    for item in configuration.secrets
                    if item.binding is not None
                }
            )
            prepared = await self.events.operations(
                self.call, self.secrets, bindings
            ).prepare(operation, request, ctx)

        return self.call.committed_under_hold(prepared)

    async def prepare_interaction(
        self, operation: InteractionOperation, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        async with self.call.coordinator.hold():
            await self.call.validate(operation.value, arguments)
            prepared = await self.conversations.interactions(self.call).prepare(
                operation, arguments, ctx
            )
        value = prepared.provider_input
        if (
            not isinstance(value, PreparedInteractionQuery)
            or operation is not InteractionOperation.GET
            or value.query.settle_seconds == 0
        ):
            return self.call.committed_under_hold(prepared)

        async def observe(
            query: PreparedInteractionQuery, execution: StepKernelCtx
        ) -> JsonValue:
            subscription = self.call.contexts.subscribe(self.call.context_id)

            async def read() -> tuple[JsonValue, bool]:
                async with self.call.coordinator.hold():
                    await self.call.require_permissions_held(
                        prepared.requirements,
                        ownership=prepared.ownership,
                        disclosure=prepared.disclosure,
                        reason="Read this exact retained interaction result",
                    )
                    interactions = self.conversations.interactions(self.call)
                    return (
                        await interactions.query_result(query, execution),
                        await interactions.is_open(query.query),
                    )

            async def answered() -> JsonValue:
                while True:
                    result, is_open = await read()
                    if not is_open:
                        return result
                    await subscription.receive()

            try:
                if query.query.settle_seconds is None:
                    return await answered()
                with anyio.move_on_after(query.query.settle_seconds):
                    return await answered()
                return (await read())[0]
            finally:
                with anyio.CancelScope(shield=True):
                    await subscription.aclose()

        return PreparedEffect(
            provider_input=value,
            _execute=observe,
            requirements=prepared.requirements,
            ownership=prepared.ownership,
            disclosure=prepared.disclosure,
            target_evidence=prepared.target_evidence,
        )

    async def prepare_plugin(
        self, operation: PluginOperation, request: PluginRequest, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        arguments = validate_json_object_projection(
            request.model_dump(mode="json", exclude_unset=True),
            location="Plugin canonical source proof",
        )
        async with self.call.coordinator.hold():
            await self.call.validate(operation.value, arguments)
        return await self.plugin_agent.prepare(
            operation=operation,
            request=request,
            caller=self.call.caller,
            ctx=ctx,
            filesystem_projection=self.conversations.filesystem,
        )

    async def skill(
        self, operation: SkillOperation, arguments: JsonObject
    ) -> JsonValue:
        async with self.call.coordinator.hold():
            await self.call.validate(operation.value, arguments)
        return await self.plugin_agent.execute_skill(
            operation=operation,
            arguments=arguments,
            caller=self.call.caller,
        )

    async def prepare_channel(
        self,
        operation: ChannelOperation,
        arguments: JsonObject,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort:
        async def admit() -> tuple[ContextId | None, ContextId | None]:
            await self.call.validate(operation.value, arguments)
            if operation is not ChannelOperation.SEND:
                return None, None
            intent = ChannelSendIntent.model_validate(arguments)
            member, owner = await self.call.read(
                lambda rows: (
                    is_member(
                        rows,
                        intent.channel_id,
                        context_endpoint_id(self.call.context_id),
                    ),
                    channel_owner(rows, intent.channel_id),
                )
            )
            if not member:
                raise ContextAccessDenied(
                    "Context sender is not a member of its Channel"
                )
            # A reply on a Channel another Context owns is a message to it.
            if owner == self.call.context_id:
                return None, None
            return owner, owner

        async def prepare_held(
            owner: ContextId | None, _restored: ContextNow | None
        ) -> tuple[PreparedEffectPort, bool]:
            """The prepared effect, and whether it posts into another Context."""

            if owner is None:
                return (
                    await self.conversations.communication(self.call).prepare_channel(
                        operation,
                        arguments,
                        ctx,
                        files=self.files,
                        instance_root=self.call.instance_root,
                    ),
                    False,
                )
            intent = ChannelSendIntent.model_validate(arguments)
            target = await self.files.messages.inspect_channel(
                self.call.caller, intent, expected_owner=owner
            )
            (
                requirements,
                ownership,
                targets,
                members,
            ) = await channel_target_requirements(
                StepChannelTargetAuthority(ctx),
                channel_owner=owner,
                channel_id=intent.channel_id,
                sender_endpoint_id=target.sender_endpoint_id,
                endpoints=target.endpoints,
                level=PermissionLevel.READ_WRITE,
            )
            return (
                PreparedEffect(
                    provider_input=PreparedCrossContextChannelSend(
                        intent=intent,
                        target_context_id=owner,
                        targets=targets,
                        members=members,
                        requirements=requirements,
                        ownership=ownership,
                    ),
                    _execute=self._execute_cross_context_channel_send,
                    requirements=requirements,
                    ownership=ownership,
                ),
                True,
            )

        (
            prepared,
            cross_context,
        ) = await deliver_to_workspace(
            self.call.coordinator.hold,
            self.files.messages.workspace_sender(self.call.caller),
            admit,
            prepare_held,
        )
        if cross_context:
            return prepared

        return self.call.committed_under_hold(prepared)

    async def _execute_cross_context_channel_send(
        self, prepared: PreparedCrossContextChannelSend, ctx: StepKernelCtx
    ) -> JsonValue:
        async def admit() -> tuple[None, ContextId]:
            await self.call.live_held()
            return None, prepared.target_context_id

        async def send_held(
            _admitted: None, _restored: ContextNow | None
        ) -> JsonObject | None:
            await self.call.require_permissions_held(
                prepared.requirements,
                reason="Execute the exact prepared effect",
                ownership=prepared.ownership,
            )
            await self.conversations.communication(self.call).require_delivery_accounts(
                ctx, prepared.targets
            )
            if self.call.sources is not None:
                await self.call.sources.confirm_held()
            return await self.files.messages.send_channel(
                self.call.caller,
                prepared.intent,
                expected_owner=prepared.target_context_id,
                delivery_targets=prepared.targets,
                expected_members=prepared.members,
                publications=self.files.submission_files,
            )

        result = await deliver_to_workspace(
            self.call.coordinator.hold,
            self.files.messages.workspace_sender(self.call.caller),
            admit,
            send_held,
        )
        if result is None:
            raise ContextAccessDenied(
                "Prepared Channel no longer has its referenced owner"
            )
        return result
