"""Admit the setup session of an IM account and run its work."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from perdura.abi.execution.handle_work import HandleWork
from perdura.abi.execution.run_owned_operations import (
    IMSetupLifecycleSubmission,
    im_setup_lifecycle_id,
)
from perdura.abi.execution.syscall import (
    SyscallName,
    SyscallRequest,
)
from perdura.abi.json import (
    JsonObject,
    JsonValue,
    validate_json_value,
)
from perdura.abi.plugin.im_setup_permission import im_setup_permission
from perdura.abi.plugin.ownership import (
    OwnerScopeKind,
    PluginInstanceKey,
)
from perdura.app.context_actor_access import (
    ContextAccessDenied,
)
from perdura.infra.runtime.execution.recorded_call import RecordedCall
from perdura.kernel.context.permissions import (
    resolve_context_permissions,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.syscall.commands import (
    RecordSyscallRequest,
    handle_command_id,
)
from perdura.primitive.identities import (
    OperationId,
)


@dataclass(frozen=True)
class IMSetupCalls:
    call: RecordedCall
    # Runs work a call started on an Operation of its own, which outlives the call.
    run_beside: Callable[[RecordSyscallRequest, HandleWork], Awaitable[None]]

    async def run(
        self, submission: IMSetupLifecycleSubmission, work: HandleWork
    ) -> OperationId:
        """Admit a host-owned IM setup lifetime before any provider work starts."""

        async with self.call.coordinator.hold():
            state = await self.call.access.now(self.call.caller)
            source = await self.call.read(self.call.recorded)
            source_arguments = source.request.arguments
            if not isinstance(source_arguments, dict):
                raise ContextAccessDenied("IM setup source arguments are not an object")
            if source.request.name not in {
                SyscallName("im.setup.begin"),
                SyscallName("im.setup.refresh"),
            }:
                raise ContextAccessDenied(
                    "IM setup lifecycle requires its exact begin or refresh call"
                )
            expected_tool_suffix = (
                ".setup.begin"
                if source.request.name == SyscallName("im.setup.begin")
                else ".setup.refresh"
            )
            if (
                source.request.tool_name is None
                or not source.request.tool_name.startswith("comms.")
                or not source.request.tool_name.endswith(expected_tool_suffix)
            ):
                raise ContextAccessDenied(
                    "IM setup lifecycle requires a native Context setup Tool"
                )

            platform_from_tool = source.request.tool_name.removeprefix("comms.")
            platform_from_tool = platform_from_tool.removesuffix(expected_tool_suffix)
            if platform_from_tool != submission.platform:
                raise ContextAccessDenied(
                    "IM setup lifecycle provider does not match its source Tool"
                )
            if source.request.name == SyscallName("im.setup.begin"):
                if source_arguments.get("scope") != "context":
                    raise ContextAccessDenied(
                        "IM setup lifecycle requires an own-Context setup.begin"
                    )
                recorded_name = source_arguments.get("name") or "main"
                if recorded_name != submission.name:
                    raise ContextAccessDenied(
                        "IM setup lifecycle profile does not match setup.begin"
                    )
            elif source_arguments.get("session_id") != submission.session_id:
                raise ContextAccessDenied(
                    "IM setup lifecycle session does not match setup.refresh"
                )

            configuration = await self.call.configurations.configuration_for_held(state)
            registry = self.call.configurations.runtime_for(configuration).registry
            tool_specs = tuple(
                spec
                for spec in registry.iter_tool_specs()
                if spec.qualified_name == source.request.tool_name
            )
            if len(tool_specs) != 1 or not tool_specs[0].owner:
                raise ContextAccessDenied(
                    "IM setup source Tool has no exact registered Plugin owner"
                )
            owner = tool_specs[0].owner
            provider_bindings = tuple(
                item.binding
                for item in configuration.plugins
                if item.binding is not None
                and PluginInstanceKey(
                    owner_kind=OwnerScopeKind.CONTEXT,
                    owner_id=item.origin.context_id,
                    name=item.name,
                    plugin_version=item.binding.version,
                ).registry_key
                == owner
            )
            if len(provider_bindings) != 1:
                raise ContextAccessDenied(
                    "IM setup source Plugin is not bound at its exact Context scope"
                )
            permission_basis: list[JsonValue] = [
                {
                    "origin": validate_json_value(
                        item.origin.model_dump(mode="json", include={"context_id"}),
                        location="im_setup.lifecycle.permission_basis.origin",
                    ),
                    "permissions": validate_json_value(
                        item.permissions.model_dump(mode="json"),
                        location="im_setup.lifecycle.permission_basis.permissions",
                    ),
                }
                for item in configuration.permission_scopes
            ]
            requirement = im_setup_permission(
                LOCAL_INSTANCE_ID,
                self.call.context_id,
                platform=submission.platform,
                name=submission.name,
                session_id=(
                    submission.session_id
                    if source.request.name == SyscallName("im.setup.refresh")
                    else None
                ),
            )
            lineage = await self.call.configurations.lineage_for_held(state)
            current = resolve_context_permissions(
                lineage,
                (requirement,),
                goal_epoch=lineage.nodes[-1].permission_goal_epoch,
                ownership=(requirement,),
            )
            if not current.permits_effect:
                raise PermissionError(
                    "Current object permissions refuse IM setup admission"
                )
            arguments: JsonObject = {
                "kind": "im_setup_lifecycle",
                "session_id": submission.session_id,
                "platform": submission.platform,
                "name": submission.name,
                "source_operation_id": str(self.call.operation_id),
                "provider_binding": provider_bindings[0].model_dump(mode="json"),
                "permission_basis": permission_basis,
                "permission_requirement": requirement.model_dump(mode="json"),
            }
            request = SyscallRequest(
                name=SyscallName("im.setup.lifecycle"),
                result_authority=source.request.result_authority,
                tool_name=source.request.tool_name,
                invocation_key=source.request.invocation_key,
                arguments=arguments,
            )
            operation_id = im_setup_lifecycle_id(self.call.operation_id)
            await self.run_beside(
                RecordSyscallRequest(
                    context_id=self.call.context_id,
                    run_id=None,
                    operation_id=operation_id,
                    origin=self.call.operation_origin,
                    request=request,
                    message_id=derive_message_id(
                        handle_command_id(operation_id, "request"), 0
                    ),
                    occurred_at=self.call.clock(),
                    deadline_at=None,
                    host_handle_source_operation_id=self.call.operation_id,
                ),
                work,
            )
            return operation_id
