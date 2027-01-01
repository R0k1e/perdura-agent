"""Bind native Handle calls to the shared Context Plugin mutation authority."""

from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextRegisterMcpServerRequest,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.abi.plugin.configuration import PluginConfigEntryRemoval
from perdura.abi.plugin.runtime_settings import MCPServerConfig
from perdura.abi.plugin.security import OpaqueSecretRef, SecretArg
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_execution_port import (
    ContextExecutionAccess,
    ContextExecutionMessages,
)
from perdura.app.context_plugin_use_cases import ContextPluginUseCases
from perdura.contracts.dashboard.context_plugins import (
    ContextPluginBindingDecision,
    ContextPluginBindingRequest,
    ContextPluginConfigPatchRequest,
)
from perdura.kernel.context.plugin_commands import (
    ContextPluginBound,
    ContextPluginConfigured,
    ContextPluginDisabled,
)
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_intent_digest,
    derive_message_id,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    PluginName,
    PluginVersion,
)
from pydantic import TypeAdapter


class ContextAgentPlugins:
    def __init__(
        self,
        *,
        access: ContextExecutionAccess,
        coordinator: ContextAdmissionCoordinator,
        plugins: ContextPluginUseCases,
        messages: ContextExecutionMessages,
    ) -> None:
        self._access = access
        self._coordinator = coordinator
        self._plugins = plugins
        self._messages = messages

    async def _revision(
        self,
        caller: ContextCaller,
        target: ContextId,
        operation: ContextHostOperation,
        arguments: JsonObject,
        command_name: CommandName,
    ) -> tuple[int, IdempotencyKey]:
        key = IdempotencyKey(
            derive_intent_digest(
                "context.agent.plugin", caller.model_dump_json(), str(target)
            )
        )
        command_id = derive_ingress_command_id(key, command_name)
        async with self._coordinator.hold():
            await self._access.validate_call(caller, operation, arguments)
            state = await self._access.target(caller, target, FileAccess.READ_WRITE)
            receipt = await self._access.read_target_command_receipt(
                caller, target, command_id
            )
            if receipt is None:
                return state.record.revision, key
            fact = await self._messages.get_message(
                target, derive_message_id(command_id, 0)
            )
            if (
                fact is None
                or not isinstance(
                    fact[2].data,
                    ContextPluginBound
                    | ContextPluginConfigured
                    | ContextPluginDisabled,
                )
                or fact[2].data.context_id != target
            ):
                raise ValueError("Plugin mutation receipt lacks its actual owning fact")
            return fact[2].data.expected_revision, key

    async def enable(
        self,
        caller: ContextCaller,
        context_id: ContextId,
        name: PluginName,
        version: PluginVersion,
    ) -> JsonObject:
        revision, key = await self._revision(
            caller,
            context_id,
            ContextHostOperation.ENABLE_PLUGIN,
            {"context_id": context_id, "name": name, "version": version},
            CommandName("context.bind_plugin"),
        )
        return (
            await self._plugins.binding_agent(
                caller,
                context_id,
                name,
                ContextPluginBindingRequest(
                    expected_revision=revision,
                    decision=ContextPluginBindingDecision.BIND,
                    version=version,
                ),
                idempotency_key=key,
            )
        ).model_dump(mode="json", exclude={"inference_id"})

    async def disable(
        self, caller: ContextCaller, context_id: ContextId, name: PluginName
    ) -> JsonObject:
        revision, key = await self._revision(
            caller,
            context_id,
            ContextHostOperation.DISABLE_PLUGIN,
            {"context_id": context_id, "name": name},
            CommandName("context.disable_plugin"),
        )
        return (
            await self._plugins.binding_agent(
                caller,
                context_id,
                name,
                ContextPluginBindingRequest(
                    expected_revision=revision,
                    decision=ContextPluginBindingDecision.DISABLE,
                ),
                idempotency_key=key,
            )
        ).model_dump(mode="json", exclude={"inference_id"})

    async def register_mcp_server(
        self,
        caller: ContextCaller,
        request: ContextRegisterMcpServerRequest,
        server: MCPServerConfig,
    ) -> JsonObject:
        revision, key = await self._revision(
            caller,
            caller.context_id,
            ContextHostOperation.REGISTER_MCP_SERVER,
            TypeAdapter(JsonObject).validate_python(
                request.model_dump(mode="json", exclude_unset=True)
            ),
            CommandName("context.configure_plugin"),
        )
        return (
            await self._plugins.register_agent_mcp_server(
                caller,
                server=server,
                expected_revision=revision,
                idempotency_key=key,
            )
        ).model_dump(mode="json")

    async def configure(
        self,
        caller: ContextCaller,
        context_id: ContextId,
        name: PluginName,
        *,
        params: JsonObject,
        secret_args: dict[str, SecretArg],
        removals: tuple[PluginConfigEntryRemoval, ...],
    ) -> JsonObject:
        arguments: JsonObject = {
            "context_id": context_id,
            "name": name,
            "params": params,
            "secret_args": {
                key: value.model_dump(mode="json")
                if isinstance(value, OpaqueSecretRef)
                else value
                for key, value in secret_args.items()
            },
            "removals": [removal.model_dump(mode="json") for removal in removals],
        }
        revision, key = await self._revision(
            caller,
            context_id,
            ContextHostOperation.CONFIGURE_PLUGIN,
            arguments,
            CommandName("context.configure_plugin"),
        )
        return (
            await self._plugins.configure_agent(
                caller,
                context_id,
                name,
                ContextPluginConfigPatchRequest(
                    expected_revision=revision, values=params, removals=removals
                ),
                idempotency_key=key,
                secret_inputs=secret_args,
            )
        ).model_dump(mode="json", exclude={"inference_id"})
