"""The single native Context syscall application dispatcher."""

from collections.abc import Callable
from functools import partial
from typing import Protocol, assert_never

from perdura.abi.context import ContextControlAction
from perdura.abi.context_reference import ContextReferenceView
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextConfigureRequest,
    ContextCreateAdmission,
    ContextCreateReceipt,
    ContextEnableRequest,
    ContextFetchRequest,
    ContextHistoryRequest,
    ContextHostOperation,
    ContextListRequest,
    ContextPluginConfigureRequest,
    ContextPluginRequest,
    ContextReferenceRequest,
    ContextRegisterMcpServerRequest,
    ContextRenameRequest,
    ContextRequest,
    ContextReviseRequest,
    ContextSearchRequest,
    ContextSecretRequest,
    ContextSendRequest,
    ContextStoreSecretRequest,
    ContextSubscriptionRequest,
    ContextTargetRequest,
    DeliveredFile,
    require_context_operations,
    require_context_request,
    validate_context_request,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.channel import ChannelSendIntent
from perdura.abi.plugin.configuration import PluginConfigEntryRemoval
from perdura.abi.plugin.host_ports import (
    PermissionTargetEvidence,
    PreparedEffect,
    PreparedEffectPort,
)
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_http_endpoint
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    WORKSPACE_DELETION_RESOURCE,
    ContextPermissionObject,
    McpServerPermissionObject,
    PermissionLevel,
    PermissionRequirement,
    PluginBindingPermissionObject,
    person_answered_object,
    workspace_folder_object,
)
from perdura.abi.plugin.runtime_settings import (
    MCPServerConfig,
    agent_registered_mcp_server,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import (
    SecretArg,
    SecretBindingMetadata,
    SecretResolverPort,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_agent_deliveries import ContextAgentDeliveries
from perdura.app.context_agent_lifecycle import ContextAgentLifecycle
from perdura.app.context_agent_messages import (
    ContextAgentMessages,
    ReferencedChannelTarget,
)
from perdura.app.context_agent_reads import ContextAgentReads
from perdura.app.context_agent_references import ContextAgentReferences
from perdura.app.context_agent_run_control import ContextAgentRunControl
from perdura.app.context_agent_secrets import (
    ContextAgentSecrets,
    context_secret_write_command_id,
)
from perdura.app.context_agent_settings import ContextAgentSettings
from perdura.app.context_agent_workspaces import (
    ContextAgentWorkspaces,
    WorkspaceDeletionTarget,
)
from perdura.app.context_capabilities import ContextCapabilitiesQuery
from perdura.app.context_execution_port import ContextExecutionAccess
from perdura.app.personal_instance_administration import (
    INSTANCE_OPERATIONS,
    InstanceChange,
    PersonalInstanceAdministration,
)
from perdura.app.reclaimed_workspace_reopening import ReclaimedWorkspaceSender
from perdura.kernel.communication.message_commands import DirectDeliveryTarget
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    MessageId,
    PluginName,
    PluginVersion,
    RunId,
    SecretBindingId,
)
from pydantic import BaseModel, ConfigDict, TypeAdapter

_JSON = TypeAdapter(JsonValue)
_JSON_OBJECT = TypeAdapter(JsonObject)


class AgentRunAdmission(Protocol):
    async def __call__(
        self,
        caller: ContextCaller,
        requested: ContextCreateAdmission,
        operation: ContextHostOperation,
        *,
        folder: str | None = None,
    ) -> ContextCreateReceipt: ...

    def admit_options(
        self, requested: ContextCreateAdmission, operation: ContextHostOperation
    ) -> str | None:
        """The resolved folder, or the refusal of the folder or the model."""
        ...


class AgentPluginCommands(Protocol):
    async def enable(
        self,
        caller: ContextCaller,
        context_id: ContextId,
        name: PluginName,
        version: PluginVersion,
    ) -> JsonObject: ...
    async def disable(
        self, caller: ContextCaller, context_id: ContextId, name: PluginName
    ) -> JsonObject: ...
    async def configure(
        self,
        caller: ContextCaller,
        context_id: ContextId,
        name: PluginName,
        *,
        params: JsonObject,
        secret_args: dict[str, SecretArg],
        removals: tuple[PluginConfigEntryRemoval, ...],
    ) -> JsonObject: ...
    async def register_mcp_server(
        self,
        caller: ContextCaller,
        request: ContextRegisterMcpServerRequest,
        server: MCPServerConfig,
    ) -> JsonObject: ...


class PreparedContextCreation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    caller: ContextCaller
    request: ContextCreateAdmission
    # The resolved folder the person approved, re-admitted before provisioning.
    folder: str | None


class PreparedWorkspaceDeletion(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    caller: ContextCaller
    target: WorkspaceDeletionTarget


class PreparedInstanceChange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    caller: ContextCaller
    change: InstanceChange


class PreparedContextList(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    caller: ContextCaller
    request: ContextListRequest
    context_ids: tuple[ContextId, ...]


class PreparedContextMcpRegistration(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    caller: ContextCaller
    request: ContextRegisterMcpServerRequest
    server: MCPServerConfig


class PreparedContextSecretStore(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    caller: ContextCaller
    request: ContextStoreSecretRequest
    binding: SecretBindingMetadata
    expected_binding_identity: SecretBindingId | None


class ContextHostOperations:
    def __init__(
        self,
        *,
        access: ContextExecutionAccess,
        coordinator: ContextAdmissionCoordinator,
        runs: AgentRunAdmission,
        reads: ContextAgentReads,
        settings: ContextAgentSettings,
        secrets: ContextAgentSecrets,
        plugins: AgentPluginCommands,
        capabilities: ContextCapabilitiesQuery,
        references: ContextAgentReferences,
        run_control: ContextAgentRunControl,
        lifecycle: ContextAgentLifecycle,
        messages: ContextAgentMessages,
        deliveries: ContextAgentDeliveries,
        workspaces: ContextAgentWorkspaces,
        instance: PersonalInstanceAdministration,
        execution_secrets: Callable[[ContextState, RunId], SecretResolverPort]
        | None = None,
    ) -> None:
        self._deliveries = deliveries
        self._workspaces = workspaces
        self._instance = instance
        self._access = access
        self._coordinator = coordinator
        self._runs = runs
        self._reads = reads
        self._settings = settings
        self._secrets = secrets
        self._plugins = plugins
        self._capabilities = capabilities
        self._references = references
        self._run_control = run_control
        self._lifecycle = lifecycle
        self._messages = messages
        self._execution_secrets = execution_secrets

    async def prepare(
        self,
        operation: ContextHostOperation,
        request: ContextRequest,
        *,
        caller: ContextCaller,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort:
        validate_context_request(operation, request)
        native = require_context_operations(ctx)
        if caller != ContextCaller(
            context_id=native.context_id,
            run_id=native.run_id,
            operation_id=native.operation_id,
        ):
            raise PermissionError(
                "Context preparation requires the exact admitted caller"
            )
        target_id = (
            request.context_id
            if isinstance(request, ContextTargetRequest)
            else request.context_id or caller.context_id
            if isinstance(request, ContextSearchRequest)
            else caller.context_id
        )
        level = (
            PermissionLevel.READ
            if operation
            in {
                ContextHostOperation.LIST,
                ContextHostOperation.SEARCH,
                ContextHostOperation.SETTINGS_SCHEMA,
                ContextHostOperation.SETTINGS,
                ContextHostOperation.CAPABILITIES,
                ContextHostOperation.SECRETS,
                ContextHostOperation.HISTORY,
                ContextHostOperation.DELIVERIES,
                ContextHostOperation.FETCH,
            }
            else PermissionLevel.READ_WRITE
        )
        target_read = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=ctx.instance_id, context_id=target_id
            ),
            level=PermissionLevel.READ,
        )
        async with self._coordinator.hold():
            source = await self._access.validate_preparation(
                caller,
                operation,
                _JSON_OBJECT.validate_python(
                    request.model_dump(mode="json", exclude_unset=True)
                ),
            )
            target = await self._access.preparation_target(
                caller, target_id, FileAccess.READ_ONLY
            )
            owns_target = (
                target_id == caller.context_id
                or target.record.parent_context_id == caller.context_id
            )
        if operation in {ContextHostOperation.SEND, ContextHostOperation.LIST}:
            await ctx.require_permissions(
                (target_read,),
                ownership=(target_read,) if owns_target else (),
                reason="Read canonical Context metadata before preparing targets",
            )
        requirement = PermissionRequirement(object=target_read.object, level=level)
        requirements = (requirement,)
        ownership = (requirement,) if owns_target else ()
        if isinstance(request, ContextPluginRequest):
            requirements += (
                PermissionRequirement(
                    object=PluginBindingPermissionObject(
                        instance_id=ctx.instance_id,
                        context_id=request.context_id,
                        package_name=str(request.name),
                    ),
                    level=PermissionLevel.READ_WRITE,
                ),
            )
        if isinstance(request, ContextRegisterMcpServerRequest):
            server = agent_registered_mcp_server(
                request.name,
                request.url,
                query_credentials=request.query_credentials,
                userinfo=request.userinfo,
            )
            if server.url is None:
                raise ValueError("Registered MCP server requires an HTTP endpoint")
            resolver = (
                None
                if self._execution_secrets is None
                else self._execution_secrets(source, caller.run_id)
            )
            endpoint = prepare_mcp_http_endpoint(
                server.url,
                query_credentials=request.query_credentials,
                userinfo=request.userinfo,
                instance_id=ctx.instance_id,
                resolver=resolver,
            )
            requirements += (
                PermissionRequirement(
                    object=McpServerPermissionObject(
                        instance_id=ctx.instance_id,
                        owner=IMProfileOwner.context(caller.context_id),
                        name=server.name,
                        endpoint_identity=endpoint.identity,
                    ),
                    level=PermissionLevel.READ_WRITE,
                ),
                *endpoint.requirements,
            )
            prepared_server = server.model_copy(update={"url": endpoint.declared_url})
            return PreparedEffect(
                provider_input=PreparedContextMcpRegistration(
                    caller=caller, request=request, server=prepared_server
                ),
                _execute=self._execute_mcp_registration,
                requirements=requirements,
                ownership=ownership,
            )
        if isinstance(request, ContextStoreSecretRequest):
            if request.context_id != caller.context_id:
                raise PermissionError(
                    "Secret storage requires the caller's own Context binding"
                )
            current = next(
                (
                    item
                    for item in target.record.declarations.secret_bindings
                    if item.name == request.name
                ),
                None,
            )
            binding = SecretBindingMetadata(
                name=request.name,
                owner=IMProfileOwner.context(caller.context_id),
                binding_identity=current.binding_identity
                if current is not None
                else derive_secret_binding_id(
                    context_secret_write_command_id(caller, request.context_id),
                    request.name,
                ),
            )
            secret_write = PermissionRequirement(
                object=secret_binding_object(ctx.instance_id, binding),
                level=PermissionLevel.READ_WRITE,
            )
            return PreparedEffect(
                provider_input=PreparedContextSecretStore(
                    caller=caller,
                    request=request,
                    binding=binding,
                    expected_binding_identity=None
                    if current is None
                    else current.binding_identity,
                ),
                _execute=self._execute_secret_store,
                requirements=(*requirements, secret_write),
                ownership=(*ownership, secret_write) if current is None else ownership,
            )
        if isinstance(request, ContextReferenceRequest):
            source_read = PermissionRequirement(
                object=ContextPermissionObject(
                    instance_id=ctx.instance_id, context_id=request.source_context_id
                ),
                level=PermissionLevel.READ,
            )
            async with self._coordinator.hold():
                source = await self._access.preparation_target(
                    caller, request.source_context_id, FileAccess.READ_ONLY
                )
                owns_source = (
                    request.source_context_id == caller.context_id
                    or source.record.parent_context_id == caller.context_id
                )
            requirements += (source_read,)
            if owns_source:
                ownership += (source_read,)
        if operation is ContextHostOperation.LIST:
            list_request = require_context_request(request, ContextListRequest)
            context_ids = await self._reads.list_targets(
                caller, include_archived=list_request.include_archived
            )
            children = tuple(
                PermissionRequirement(
                    object=ContextPermissionObject(
                        instance_id=ctx.instance_id, context_id=context_id
                    ),
                    level=PermissionLevel.READ,
                )
                for context_id in context_ids
            )
            return PreparedEffect(
                provider_input=PreparedContextList(
                    caller=caller, request=list_request, context_ids=context_ids
                ),
                _execute=self._execute_list,
                requirements=(*requirements, *children),
                ownership=(*ownership, *children),
            )
        if operation is ContextHostOperation.SEND:
            return await self._messages.prepare_send(
                caller,
                require_context_request(request, ContextSendRequest),
                ctx,
                requirements=requirements,
                ownership=ownership,
            )
        if operation in INSTANCE_OPERATIONS:
            async with self._coordinator.hold():
                change = self._instance.prepare(caller, operation, request)
            # Only the person's answer on a card naming the change makes it.
            changed = person_answered_object(
                ctx.instance_id, caller.context_id, change.kind, change.identity
            )
            return PreparedEffect(
                provider_input=PreparedInstanceChange(caller=caller, change=change),
                _execute=self._execute_instance_change,
                requirements=(
                    *requirements,
                    PermissionRequirement(
                        object=changed, level=PermissionLevel.READ_WRITE
                    ),
                ),
                ownership=ownership,
                target_evidence=(
                    PermissionTargetEvidence(object=changed, reason=change.reason),
                ),
            )
        if operation is ContextHostOperation.DELETE:
            deletion = await self._workspaces.deletion_target(
                caller,
                context_id=require_context_request(
                    request, ContextTargetRequest
                ).context_id,
            )
            # Only the person's answer on a card naming the workspace deletes it.
            doomed = person_answered_object(
                ctx.instance_id,
                caller.context_id,
                WORKSPACE_DELETION_RESOURCE,
                str(deletion.context_id),
            )
            return PreparedEffect(
                provider_input=PreparedWorkspaceDeletion(
                    caller=caller, target=deletion
                ),
                _execute=self._execute_deletion,
                requirements=(
                    *requirements,
                    PermissionRequirement(
                        object=doomed, level=PermissionLevel.READ_WRITE
                    ),
                ),
                ownership=ownership,
                target_evidence=(
                    PermissionTargetEvidence(
                        object=doomed,
                        reason=(
                            f"Delete the workspace {deletion.title!r} "
                            f"({deletion.context_id}) with its files, records and "
                            "agents; this cannot be undone"
                        ),
                    ),
                ),
            )
        if isinstance(request, ContextCreateAdmission):
            folder = self._runs.admit_options(request, operation)
            evidence: tuple[PermissionTargetEvidence, ...] = ()
            if folder is not None:
                # The person answers the folder itself before anything opens.
                target = workspace_folder_object(
                    ctx.instance_id, caller.context_id, folder
                )
                requirements += (
                    PermissionRequirement(
                        object=target, level=PermissionLevel.READ_WRITE
                    ),
                )
                evidence = (
                    PermissionTargetEvidence(
                        object=target,
                        reason=f"Open a workspace in this folder: {folder}",
                    ),
                )
            return PreparedEffect(
                provider_input=PreparedContextCreation(
                    caller=caller, request=request, folder=folder
                ),
                _execute=partial(self._execute_creation, operation),
                requirements=requirements,
                ownership=ownership,
                target_evidence=evidence,
            )
        return PreparedEffect(
            provider_input=request,
            _execute=partial(self._execute, operation, caller),
            requirements=requirements,
            ownership=ownership,
        )

    async def _execute_creation(
        self,
        operation: ContextHostOperation,
        prepared: PreparedContextCreation,
        ctx: StepKernelCtx,
    ) -> JsonObject:
        native = require_context_operations(ctx)
        caller = ContextCaller(
            context_id=native.context_id,
            run_id=native.run_id,
            operation_id=native.operation_id,
        )
        if caller != prepared.caller:
            raise PermissionError("Prepared Context creation belongs to another caller")
        return (
            await self._runs(
                caller, prepared.request, operation, folder=prepared.folder
            )
        ).model_dump(mode="json")

    async def _execute_instance_change(
        self, prepared: PreparedInstanceChange, ctx: StepKernelCtx
    ) -> JsonObject:
        native = require_context_operations(ctx)
        caller = ContextCaller(
            context_id=native.context_id,
            run_id=native.run_id,
            operation_id=native.operation_id,
        )
        if caller != prepared.caller:
            raise PermissionError("Prepared instance change belongs to another caller")
        async with self._coordinator.hold():
            await self._access.validate_call(
                caller, prepared.change.operation, prepared.change.arguments
            )
        return await self._instance.execute(caller, prepared.change)

    async def _execute_deletion(
        self, prepared: PreparedWorkspaceDeletion, ctx: StepKernelCtx
    ) -> JsonObject:
        native = require_context_operations(ctx)
        caller = ContextCaller(
            context_id=native.context_id,
            run_id=native.run_id,
            operation_id=native.operation_id,
        )
        if caller != prepared.caller:
            raise PermissionError("Prepared deletion belongs to another caller")
        return await self._workspaces.delete(caller, prepared.target)

    async def _execute_secret_store(
        self, prepared: PreparedContextSecretStore, ctx: StepKernelCtx
    ) -> JsonObject:
        return (
            await self._secrets.store(
                prepared.caller,
                prepared.request.context_id,
                prepared.request.name,
                prepared.request.secret_value,
                binding=prepared.binding,
                expected_binding_identity=prepared.expected_binding_identity,
                ctx=ctx,
            )
        ).model_dump(mode="json")

    async def _execute_mcp_registration(
        self, prepared: PreparedContextMcpRegistration, ctx: StepKernelCtx
    ) -> JsonObject:
        native = require_context_operations(ctx)
        caller = ContextCaller(
            context_id=native.context_id,
            run_id=native.run_id,
            operation_id=native.operation_id,
        )
        if caller != prepared.caller:
            raise PermissionError("Prepared MCP registration belongs to another caller")
        return await self._plugins.register_mcp_server(
            caller, prepared.request, prepared.server
        )

    async def _execute_list(
        self, prepared: PreparedContextList, ctx: StepKernelCtx
    ) -> JsonObject:
        native = require_context_operations(ctx)
        caller = ContextCaller(
            context_id=native.context_id,
            run_id=native.run_id,
            operation_id=native.operation_id,
        )
        if caller != prepared.caller:
            raise PermissionError("Prepared Context listing belongs to another caller")
        return await self._reads.list(
            caller,
            include_archived=prepared.request.include_archived,
            context_ids=prepared.context_ids,
        )

    async def _execute(
        self,
        operation: ContextHostOperation,
        prepared_caller: ContextCaller,
        request: ContextRequest,
        ctx: StepKernelCtx,
    ) -> JsonValue:
        native = require_context_operations(ctx)
        caller = ContextCaller(
            context_id=native.context_id,
            run_id=native.run_id,
            operation_id=native.operation_id,
        )
        if caller != prepared_caller:
            raise PermissionError(
                "Prepared Context operation belongs to another caller"
            )
        arguments = _JSON_OBJECT.validate_python(
            request.model_dump(mode="json", exclude_unset=True)
        )
        match operation:
            case ContextHostOperation.SEND:
                raise RuntimeError(
                    "Context sends require their prepared Channel targets"
                )
            case ContextHostOperation.CREATE | ContextHostOperation.OPEN:
                raise RuntimeError(
                    "Context creation requires its prepared folder admission"
                )
            case ContextHostOperation.LIST:
                raise RuntimeError(
                    "Context listing requires its prepared child identities"
                )
            case ContextHostOperation.SEARCH:
                request = require_context_request(request, ContextSearchRequest)
                return await self._reads.search(
                    caller,
                    context_id=request.context_id or caller.context_id,
                    query=request.query,
                    plane=request.plane,
                    limit=request.limit,
                    arguments=arguments,
                )
            case ContextHostOperation.SETTINGS_SCHEMA:
                return await self._settings.schema(
                    caller,
                    require_context_request(request, ContextTargetRequest).context_id,
                )
            case ContextHostOperation.SETTINGS:
                readings = await self._settings.read(
                    caller,
                    require_context_request(request, ContextTargetRequest).context_id,
                )
                return {
                    key: value.model_dump(mode="json")
                    for key, value in readings.items()
                }
            case ContextHostOperation.CONFIGURE:
                request = require_context_request(request, ContextConfigureRequest)
                readings = await self._settings.configure(
                    caller, request.context_id, request.patch, reason=request.reason
                )
                return {
                    key: value.model_dump(mode="json")
                    for key, value in readings.items()
                }
            case ContextHostOperation.ENABLE_PLUGIN:
                request = require_context_request(request, ContextEnableRequest)
                enabled = await self._plugins.enable(
                    caller, request.context_id, request.name, request.version
                )
                async with self._coordinator.hold():
                    target = await self._access.target(
                        caller, request.context_id, FileAccess.READ_ONLY
                    )
                    app_link = await self._capabilities.app_link_held(
                        target, request.name
                    )
                return {**enabled, "app_link": app_link}
            case ContextHostOperation.DISABLE_PLUGIN:
                request = require_context_request(request, ContextPluginRequest)
                return await self._plugins.disable(
                    caller, request.context_id, request.name
                )
            case ContextHostOperation.CONFIGURE_PLUGIN:
                request = require_context_request(
                    request, ContextPluginConfigureRequest
                )
                return await self._plugins.configure(
                    caller,
                    request.context_id,
                    request.name,
                    params=request.params,
                    secret_args=request.secret_args,
                    removals=request.removals,
                )
            case ContextHostOperation.REGISTER_MCP_SERVER:
                raise RuntimeError(
                    "MCP registration requires its prepared server identity"
                )
            case ContextHostOperation.CAPABILITIES:
                request = require_context_request(request, ContextTargetRequest)
                async with self._coordinator.hold():
                    await self._access.validate_call(caller, operation, arguments)
                    target = await self._access.target(
                        caller, request.context_id, FileAccess.READ_ONLY
                    )
                    return (await self._capabilities.read_held(target)).model_dump(
                        mode="json"
                    )
            case ContextHostOperation.SECRETS:
                request = require_context_request(request, ContextTargetRequest)
                return [
                    value.model_dump(mode="json")
                    for value in await self._secrets.list(caller, request.context_id)
                ]
            case ContextHostOperation.STORE_SECRET:
                raise RuntimeError(
                    "Secret storage requires its frozen prepared binding"
                )
            case ContextHostOperation.REFERENCE:
                request = require_context_request(request, ContextReferenceRequest)
                reference = await self._references.attach(
                    caller, **request.model_dump()
                )
                return ContextReferenceView(
                    reference_id=reference.reference_id,
                    owner_context_id=reference.owner_context_id,
                    source_context_id=reference.source_context_id,
                    export_id=reference.export_id,
                    mode=reference.mode,
                    version=reference.version,
                    label=reference.label,
                    origin_context_id=reference.origin_context_id,
                ).model_dump(mode="json")
            case (
                ContextHostOperation.CANCEL
                | ContextHostOperation.PAUSE
                | ContextHostOperation.RESUME
            ):
                request = require_context_request(request, ContextTargetRequest)
                return await self._run_control.control(
                    caller,
                    context_id=request.context_id,
                    action=ContextControlAction(operation.value.rsplit(".", 1)[1]),
                )
            case ContextHostOperation.CLOSE:
                return await self._lifecycle.close(
                    caller,
                    context_id=require_context_request(
                        request, ContextTargetRequest
                    ).context_id,
                )
            case ContextHostOperation.REOPEN:
                return await self._lifecycle.reopen(
                    caller,
                    context_id=require_context_request(
                        request, ContextTargetRequest
                    ).context_id,
                )
            case ContextHostOperation.RENAME:
                request = require_context_request(request, ContextRenameRequest)
                return await self._workspaces.change(
                    caller,
                    operation,
                    context_id=request.context_id,
                    arguments=arguments,
                    title=request.title.strip(),
                )
            case ContextHostOperation.REVISE:
                request = require_context_request(request, ContextReviseRequest)
                return await self._workspaces.change(
                    caller,
                    operation,
                    context_id=request.context_id,
                    arguments=arguments,
                    goal=request.goal,
                )
            case ContextHostOperation.CANCEL_SUBSCRIPTION:
                request = require_context_request(request, ContextSubscriptionRequest)
                return await self._workspaces.cancel_subscription(
                    caller,
                    context_id=request.context_id,
                    subscription_id=request.subscription_id,
                )
            case ContextHostOperation.DELETE:
                raise RuntimeError("Workspace deletion requires its prepared card")
            case ContextHostOperation.DELETE_SECRET:
                request = require_context_request(request, ContextSecretRequest)
                await self._secrets.delete(caller, request.context_id, request.name)
                return {"name": request.name, "deleted": True}
            case (
                ContextHostOperation.INSTANCE_DELETE_SECRET
                | ContextHostOperation.INSTANCE_ENABLE_PLUGIN
                | ContextHostOperation.INSTANCE_DISABLE_PLUGIN
                | ContextHostOperation.INSTANCE_CONFIGURE_PLUGIN
                | ContextHostOperation.INSTANCE_WRITE_SETTING
            ):
                raise RuntimeError("An instance change requires its prepared card")
            case ContextHostOperation.DELIVERIES:
                return await self._deliveries.deliveries(
                    caller,
                    context_id=require_context_request(
                        request, ContextTargetRequest
                    ).context_id,
                    arguments=arguments,
                )
            case ContextHostOperation.FETCH:
                raise RuntimeError("Context fetches require their prepared destination")
            case ContextHostOperation.HISTORY:
                request = require_context_request(request, ContextHistoryRequest)
                return await self._reads.history(
                    caller,
                    context_id=request.context_id,
                    limit=request.limit,
                    step_seq=request.step_seq,
                    arguments=arguments,
                    before=request.before,
                    work_item_id=request.work_item_id,
                )
            case _:
                assert_never(operation)

    async def delivered_file(
        self,
        caller: ContextCaller,
        request: ContextFetchRequest,
        *,
        preparation: bool,
    ) -> DeliveredFile:
        return await self._deliveries.file(caller, request, preparation=preparation)

    def workspace_sender(
        self, caller: ContextCaller
    ) -> ReclaimedWorkspaceSender | None:
        return self._messages.workspace_sender(caller)

    async def result_attachment(
        self, caller: ContextCaller, version_id: MessageId
    ) -> ResourceAttachment:
        return await self._messages.result_attachment(caller, version_id)

    async def inspect_channel(
        self,
        caller: ContextCaller,
        intent: ChannelSendIntent,
        *,
        expected_owner: ContextId,
    ) -> ReferencedChannelTarget:
        return await self._messages.inspect_channel(
            caller, intent, expected_owner=expected_owner
        )

    async def send_channel(
        self,
        caller: ContextCaller,
        intent: ChannelSendIntent,
        *,
        expected_owner: ContextId,
        delivery_targets: tuple[DirectDeliveryTarget, ...],
        expected_members: tuple[EndpointId, ...],
    ) -> JsonObject | None:
        return await self._messages.send_channel(
            caller,
            intent,
            expected_owner=expected_owner,
            delivery_targets=delivery_targets,
            expected_members=expected_members,
        )
