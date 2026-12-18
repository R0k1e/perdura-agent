"""Prepare external Context declarations through their canonical authorities."""

from dataclasses import dataclass

from perdura.abi.execution.context_creation import ContextCreationIMProfile
from perdura.abi.json import JsonObject
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.configuration import PluginConfigEntryRemoval
from perdura.abi.plugin.runtime_settings import MCPSettingsView
from perdura.app.application_boundary import (
    BoundaryError,
    MutationCallContext,
    boundary_result_passthrough,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_execution_port import ContextExecutionMessages
from perdura.app.context_plugin_use_cases import (
    ContextPluginRuntime,
    ContextPluginUseCases,
)
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.file_use_cases import FileApplicationService
from perdura.app.plugin.skills import EffectiveSkillPackage
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_host.runtime_config_binding import (
    effective_context_plugin_configuration,
)
from perdura.contracts.dashboard.context_plugins import (
    ContextPluginBindingDecision,
    ContextPluginBindingRequest,
    ContextPluginConfigPatchRequest,
)
from perdura.contracts.public.context_creation import ContextCreateRequest
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.kernel.context.plugin_commands import (
    CONTEXT_PLUGIN_CONFIGURED,
    ContextPluginBound,
    ContextPluginConfigured,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.messaging.definition_publication_names import CONTEXT_PLUGIN_BOUND
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_intent_digest,
    stored_message_id,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import CommandName, ContextId, PluginName
from returns.result import Failure, Result, Success


@dataclass(frozen=True)
class ExternalContextBootstrap:
    runtime: ContextPluginRuntime
    queries: ContextRuntimeQueries
    contexts: ContextExecutionMessages
    plugins: PluginUseCases
    context_plugins: ContextPluginUseCases
    files: FileApplicationService

    async def prepare(
        self,
        call: MutationCallContext,
        request: ContextCreateRequest,
        context_id: ContextId,
        *,
        im_profile: ContextCreationIMProfile | None,
    ) -> Result[tuple[EffectiveSkillPackage, ...], BoundaryError]:
        async def operation() -> Result[
            tuple[EffectiveSkillPackage, ...], BoundaryError
        ]:
            LocalOperatorContextReads.authorize_operator_call(call.call)
            await self._configuration(call, context_id)
            for index, source in enumerate(request.spec.plugins):
                admitted = await self.plugins.admit_declared_package(
                    self.runtime,
                    source=source,
                    context_id=context_id,
                    idempotency_key=self._call(
                        call, context_id, f"package:{index}"
                    ).idempotency_key,
                )
                binding_call = self._call(call, context_id, f"binding:{index}")
                prior = await self._fact(
                    binding_call,
                    context_id,
                    CommandName("context.bind_plugin"),
                    CONTEXT_PLUGIN_BOUND,
                    ContextPluginBound,
                )
                revision = (
                    prior.expected_revision
                    if prior is not None
                    else (await self._configuration(call, context_id))
                    .lineage[-1]
                    .revision
                )
                bound = await self.context_plugins.binding(
                    binding_call,
                    context_id,
                    admitted.name,
                    ContextPluginBindingRequest(
                        expected_revision=revision,
                        decision=ContextPluginBindingDecision.BIND,
                        version=admitted.version,
                    ),
                )
                if isinstance(bound, Failure):
                    return Failure(bound.failure())

            configuration = await self._configuration(call, context_id)
            mcp = PluginName("tool-mcp")
            if self._selected(configuration, mcp):
                patch_call = self._call(call, context_id, "mcp")
                prior = await self._fact(
                    patch_call,
                    context_id,
                    CommandName("context.configure_plugin"),
                    CONTEXT_PLUGIN_CONFIGURED,
                    ContextPluginConfigured,
                )
                if prior is None:
                    registry = self.queries.runtime_for(configuration).registry
                    effective = effective_context_plugin_configuration(
                        configuration,
                        mcp,
                        inheritance_units=registry.plugin_config_inheritance_units(mcp),
                    )
                    settings = (
                        MCPSettingsView()
                        if effective.config is None
                        else MCPSettingsView.model_validate(effective.config.values)
                    )
                    names = frozenset(
                        server.name for server in request.spec.mcp_servers
                    )
                    removals = tuple(
                        PluginConfigEntryRemoval(
                            field_name="servers", entry_key=server.name
                        )
                        for server in settings.servers
                        if server.name not in names
                    )
                else:
                    removals = prior.configuration.config.removals
                patched = await self.context_plugins.patch(
                    patch_call,
                    context_id,
                    mcp,
                    ContextPluginConfigPatchRequest(
                        expected_revision=configuration.lineage[-1].revision
                        if prior is None
                        else prior.expected_revision,
                        values={
                            "servers": [
                                server.model_dump(mode="json")
                                for server in request.spec.mcp_servers
                            ],
                            "mcp_eager_activation": request.spec.mcp_eager_activation,
                        },
                        removals=removals,
                    ),
                )
                if isinstance(patched, Failure):
                    return Failure(patched.failure())
            elif request.spec.mcp_servers or request.spec.mcp_eager_activation:
                raise ValueError(
                    "External MCP configuration requires an effective mcp package pin"
                )

            if im_profile is not None:
                name = PluginName(im_profile.platform)
                configuration = await self._configuration(call, context_id)
                if not self._selected(configuration, name):
                    raise ValueError(
                        "External IM profile requires its effective platform package pin"
                    )
                patch_call = self._call(call, context_id, "im")
                prior = await self._fact(
                    patch_call,
                    context_id,
                    CommandName("context.configure_plugin"),
                    CONTEXT_PLUGIN_CONFIGURED,
                    ContextPluginConfigured,
                )
                values: JsonObject = {
                    "profiles": [
                        {
                            "name": im_profile.name,
                            "enabled": True,
                            "fields": im_profile.fields,
                            "secret_refs": {},
                        }
                    ],
                }
                patched = await self.context_plugins.patch(
                    patch_call,
                    context_id,
                    name,
                    ContextPluginConfigPatchRequest(
                        expected_revision=configuration.lineage[-1].revision
                        if prior is None
                        else prior.expected_revision,
                        values=values,
                    ),
                )
                if isinstance(patched, Failure):
                    return Failure(patched.failure())

            configuration = await self._configuration(call, context_id)
            skills = self.plugins.effective_skills(
                self.runtime, configuration=configuration
            )
            by_name = {skill.declaration.name: skill for skill in skills}
            missing = tuple(
                name
                for name in request.spec.skill_eager_activation
                if name not in by_name
            )
            if missing:
                raise ValueError(
                    f"External eager Skills are not effective: {missing!r}"
                )
            return Success(
                tuple(by_name[name] for name in request.spec.skill_eager_activation)
            )

        return await boundary_result_passthrough(operation)

    @staticmethod
    def _call(
        call: MutationCallContext, context_id: ContextId, step: str
    ) -> MutationCallContext:
        return MutationCallContext(
            call=call.call,
            idempotency_key=IdempotencyKey(
                derive_intent_digest(
                    "external-context-bootstrap",
                    str(call.call.principal_id),
                    str(call.idempotency_key),
                    str(context_id),
                    step,
                )
            ),
        )

    @staticmethod
    def _selected(configuration: ResolvedContext, name: PluginName) -> bool:
        return any(
            item.name == name and item.binding is not None
            for item in configuration.plugins
        )

    async def _configuration(
        self, call: MutationCallContext, context_id: ContextId
    ) -> ResolvedContext:
        async with self.runtime.hold():
            state = await self.runtime.snapshot(call.call, context_id)
            await self.runtime.require_context_access_held(context_id)
            return await self.queries.configuration_for_held(state)

    async def _fact[FactT: (ContextPluginBound, ContextPluginConfigured)](
        self,
        call: MutationCallContext,
        context_id: ContextId,
        command_name: CommandName,
        message_name: MessageName,
        model: type[FactT],
    ) -> FactT | None:
        async with self.runtime.hold():
            await self.runtime.snapshot(call.call, context_id)
            command_id = derive_ingress_command_id(call.idempotency_key, command_name)
            receipt = await self.runtime.read_command_receipt(
                call.call, context_id, command_id
            )
            if receipt is None:
                return None
            stored_id = stored_message_id(command_id, receipt.receipt.message_ids)
            if stored_id is None:
                raise ContextRuntimeUnavailableError(context_id)
            message_id = stored_id
            positioned = await self.contexts.get_message(context_id, message_id)
            if positioned is None:
                raise ContextRuntimeUnavailableError(context_id)
            message = positioned[2]
            if message.meta.name != message_name or not isinstance(message.data, model):
                raise ContextRuntimeUnavailableError(context_id)
            if message.data.context_id != context_id:
                raise ContextRuntimeUnavailableError(context_id)
            return message.data
