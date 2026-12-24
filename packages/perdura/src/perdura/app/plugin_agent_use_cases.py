"""Typed Agent boundary for the exact Plugin operation catalog."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.plugin_operations import (
    PluginEmptyRequest,
    PluginExactPackageRequest,
    PluginExternalCandidateRequest,
    PluginExternalSearchRequest,
    PluginInstallRequest,
    PluginPathRequest,
    PluginRemoteInstallRequest,
    PluginRequest,
    require_plugin_request_pair,
)
from perdura.abi.execution.run_owned_operations import (
    PluginOperation,
    SkillOperation,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject, JsonValue, validate_json_object_projection
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.catalog import PluginLibraryView
from perdura.abi.plugin.host_ports import (
    PermissionTargetEvidence,
    PreparedEffect,
    PreparedEffectPort,
)
from perdura.abi.plugin.permission import (
    INSTANCE_PLUGIN_CHANGE_RESOURCE,
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequirement,
    PluginBindingPermissionObject,
    PluginCatalogPermissionObject,
    PluginRequestAction,
    PluginRequestSource,
    person_answered_object,
)
from perdura.app.context_actor_access import ContextActorAccess
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin.catalog import PluginLibraryRuntime
from perdura.app.plugin.library import (
    PreparedPluginRemoval,
    install_facts,
    plugin_request_facts,
    require_workspace_for_app_authoring,
)
from perdura.app.plugin.package import CanonicalPluginPackage
from perdura.app.plugin.skills import EffectiveSkillPackage
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.kernel.context.code_run_state import CodeRunClaim, InferenceAdmission
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.operation_source import calling_code
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.skill.commands import (
    ACTIVATE_INFERENCE_SKILL,
    ACTIVATE_RUN_SKILL,
    DEACTIVATE_INFERENCE_SKILL,
    DEACTIVATE_RUN_SKILL,
    ActivateInferenceSkill,
    ActivateRunSkill,
    DeactivateInferenceSkill,
    DeactivateRunSkill,
    RunSkillRefusalReason,
    RunSkillRefused,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.skill import SkillState
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt, CommandCommitReceipt
from perdura.kernel.run.models import RunRecord
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    MessageId,
    RuntimeComponentId,
)
from pydantic import BaseModel, ConfigDict, Field

_UNCHANGED_SKILL_REFUSALS = frozenset(
    {RunSkillRefusalReason.ALREADY_ACTIVE, RunSkillRefusalReason.NOT_ACTIVE}
)


def _require_plugin_invocation(prepared: StepKernelCtx, current: StepKernelCtx) -> None:
    if (
        prepared.instance_id,
        prepared.context_id,
        prepared.run_id,
        prepared.operation_id,
    ) != (
        current.instance_id,
        current.context_id,
        current.run_id,
        current.operation_id,
    ):
        raise PermissionError("Prepared Plugin effect belongs to another invocation")


class _SkillNameRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)


class PreparedPluginList(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    view: PluginLibraryView


class PreparedPluginRemove(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    target: PreparedPluginRemoval
    key: IdempotencyKey


class PreparedPluginLocalPreview(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    package: CanonicalPluginPackage


class PreparedPluginLocalInstall(PreparedPluginLocalPreview):
    request: PluginInstallRequest
    key: IdempotencyKey


class PluginAgentUseCasesPort(Protocol):
    async def prepare(
        self,
        *,
        operation: PluginOperation,
        request: PluginRequest,
        caller: ContextCaller,
        ctx: StepKernelCtx,
        filesystem_projection: ContextFilesystemProjection,
    ) -> PreparedEffectPort: ...

    async def authorize_owned_effect(
        self,
        *,
        identity: str,
        arguments: JsonObject,
        caller: ContextCaller,
        filesystem_projection: ContextFilesystemProjection,
    ) -> bool: ...

    async def execute_skill(
        self,
        *,
        operation: SkillOperation,
        arguments: JsonObject,
        caller: ContextCaller,
    ) -> JsonValue: ...

    async def submit_instance(self, command: Command) -> AppendReceipt: ...

    async def read_instance_command_receipt(
        self, command_id: CommandId
    ) -> CommandCommitReceipt | None: ...

    async def read_instance_message(self, message_id: MessageId) -> Message | None: ...


class PluginAgentUseCases:
    def __init__(
        self,
        use_cases: PluginUseCases,
        runtime: PluginLibraryRuntime,
        *,
        contexts: ContextActorAccess,
        configurations: ContextRuntimeQueries,
        deadline_factory: Callable[[], LocalDeadline],
        catalog: PluginCatalogPermissionObject,
    ) -> None:
        self._catalog = catalog
        self._use_cases = use_cases
        self._runtime = runtime
        self._contexts = contexts
        self._configurations = configurations
        self._skills = SkillAgentUseCases(
            use_cases,
            runtime,
            contexts=contexts,
            configurations=configurations,
            deadline_factory=deadline_factory,
        )

    async def prepare(
        self,
        *,
        operation: PluginOperation,
        request: PluginRequest,
        caller: ContextCaller,
        ctx: StepKernelCtx,
        filesystem_projection: ContextFilesystemProjection,
    ) -> PreparedEffectPort:
        require_plugin_request_pair(operation, request)
        await self._configurations.require_context_access(caller.context_id)
        configuration = self._require_caller(caller, filesystem_projection)
        if (ctx.instance_id, ctx.context_id, ctx.run_id, ctx.operation_id) != (
            self._catalog.instance_id,
            caller.context_id,
            caller.run_id,
            caller.operation_id,
        ):
            raise ValueError("Plugin preparation requires its exact canonical caller")
        read = PermissionRequirement(object=self._catalog, level=PermissionLevel.READ)
        context_read = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=ctx.instance_id, context_id=caller.context_id
            ),
            level=PermissionLevel.READ,
        )
        await ctx.require_permissions((context_read, read), ownership=(context_read,))
        if operation is PluginOperation.LIST and type(request) is PluginEmptyRequest:
            view = PluginLibraryView.model_validate(
                await self._use_cases.agent_list(self._runtime)
            )

            async def invoke_list(
                value: PreparedPluginList, current: StepKernelCtx
            ) -> JsonValue:
                _require_plugin_invocation(ctx, current)
                await current.require_permissions(
                    (context_read, read), ownership=(context_read,)
                )
                return value.view.model_dump(mode="json")

            return PreparedEffect(
                provider_input=PreparedPluginList(view=view),
                _execute=invoke_list,
                requirements=(context_read, read),
                ownership=(context_read,),
            )
        if operation in (PluginOperation.PREPARE_INSTALL, PluginOperation.INSTALL):
            if not isinstance(request, PluginPathRequest):
                raise TypeError(
                    "Local Plugin acquisition requires a typed path request"
                )
            if (
                isinstance(request, PluginInstallRequest)
                and request.context_id != caller.context_id
            ):
                raise ValueError("Plugin install requires its caller Context")
            captured = await self._use_cases.capture_agent_plugin_source(
                ctx=ctx, path=request.path
            )
            require_workspace_for_app_authoring(
                configuration.layer, manifest=captured.package.manifest
            )
            install = isinstance(request, PluginInstallRequest)
            if isinstance(request, PluginInstallRequest) and (
                request.name != captured.package.manifest.name
                or request.version != captured.package.manifest.version
                or request.content_digest != captured.package.content_digest
                or request.facts != install_facts(captured.package)
            ):
                raise ValueError(
                    "Local Plugin source differs from its frozen preparation"
                )
            binding = PermissionRequirement(
                object=PluginBindingPermissionObject(
                    instance_id=ctx.instance_id,
                    context_id=caller.context_id,
                    package_name=str(captured.package.manifest.name),
                ),
                level=PermissionLevel.READ_WRITE,
            )
            requirements = (
                context_read,
                read,
                *((binding,) if install else ()),
                *captured.requirements,
            )
            intent = (
                PreparedPluginLocalInstall(
                    package=captured.package,
                    request=request,
                    key=IdempotencyKey(
                        f"plugin-agent:{caller.operation_id}:{operation.value}"
                    ),
                )
                if isinstance(request, PluginInstallRequest)
                else PreparedPluginLocalPreview(package=captured.package)
            )

            async def invoke_local(
                prepared: PreparedPluginLocalPreview, current: StepKernelCtx
            ) -> JsonValue:
                if (
                    current.instance_id,
                    current.context_id,
                    current.run_id,
                    current.operation_id,
                ) != (
                    ctx.instance_id,
                    caller.context_id,
                    caller.run_id,
                    caller.operation_id,
                ):
                    raise PermissionError(
                        "Prepared Plugin artifact belongs to another invocation"
                    )
                await current.require_permissions(
                    requirements,
                    ownership=(context_read, *current.filesystem_ownership),
                    refusal_aliases=captured.refusal_aliases,
                )
                if isinstance(prepared, PreparedPluginLocalInstall):
                    approved = prepared.request
                    return await self._use_cases.agent_install_captured(
                        self._runtime,
                        package=prepared.package,
                        context_id=approved.context_id,
                        expected_name=approved.name,
                        expected_version=approved.version,
                        expected_content_digest=approved.content_digest,
                        expected_facts=approved.facts,
                        idempotency_key=prepared.key,
                    )
                package = prepared.package
                return {
                    "name": package.manifest.name,
                    "version": package.manifest.version,
                    "content_digest": package.content_digest,
                    "facts": install_facts(package).model_dump(mode="json"),
                }

            return PreparedEffect(
                provider_input=intent,
                _execute=invoke_local,
                requirements=requirements,
                ownership=(context_read, *ctx.filesystem_ownership),
                refusal_aliases=captured.refusal_aliases,
                display=(
                    plugin_request_facts(
                        captured.package,
                        action=PluginRequestAction.INSTALL,
                        source=PluginRequestSource.WORKSPACE,
                    )
                    if install
                    else None
                ),
            )
        if operation in (
            PluginOperation.NEW,
            PluginOperation.CHECKOUT,
            PluginOperation.PACK,
        ):
            if not isinstance(request, (PluginExactPackageRequest, PluginPathRequest)):
                raise TypeError("Plugin authoring requires its typed request")
            authoring = await self._use_cases.prepare_agent_plugin_authoring(
                self._runtime,
                operation=operation,
                request=request,
                role=configuration.layer,
                filesystem_projection=filesystem_projection,
                ctx=ctx,
            )

            async def invoke_authoring(
                value: BaseModel, current: StepKernelCtx
            ) -> JsonValue:
                _require_plugin_invocation(ctx, current)
                if value != authoring.provider_input:
                    raise ValueError("Plugin authoring intent changed")
                await current.require_permissions(
                    (context_read, read), ownership=(context_read,)
                )
                return validate_json_object_projection(
                    await authoring.invoke(current), location="Plugin.authoring.result"
                )

            return PreparedEffect(
                provider_input=authoring.provider_input,
                _execute=invoke_authoring,
                requirements=(context_read, read, *authoring.requirements),
                ownership=(context_read, *authoring.ownership),
                refusal_aliases=authoring.refusal_aliases,
                _close=authoring.close,
            )
        if operation in (
            PluginOperation.SEARCH,
            PluginOperation.PREPARE_REMOTE_INSTALL,
            PluginOperation.INSTALL_REMOTE,
        ):
            if (
                operation is PluginOperation.SEARCH
                and type(request) is PluginExternalSearchRequest
            ):
                search = await self._use_cases.prepare_agent_external_search(
                    ctx=ctx, query=request.query, source=request.source
                )
                requirements = (context_read, read, *search.requirements)

                async def invoke_search(
                    value: PluginExternalSearchRequest, current: StepKernelCtx
                ) -> JsonValue:
                    _require_plugin_invocation(ctx, current)
                    await current.require_permissions(
                        requirements,
                        ownership=(context_read, *current.filesystem_ownership),
                        refusal_aliases=search.refusal_aliases,
                    )
                    snapshot = await search.search(current)
                    view = self._use_cases.agent_external_search_view(
                        self._runtime,
                        snapshot=snapshot,
                        query=value.query,
                        source=value.source,
                    )
                    return view.model_dump(mode="json")

                return PreparedEffect(
                    provider_input=request,
                    _execute=invoke_search,
                    requirements=requirements,
                    ownership=(context_read, *ctx.filesystem_ownership),
                    refusal_aliases=search.refusal_aliases,
                    _close=search.close,
                )
            if not isinstance(request, PluginExternalCandidateRequest):
                raise TypeError(
                    "Remote Plugin acquisition requires its typed candidate"
                )
            acquisition = await self._use_cases.prepare_agent_external_package(
                ctx=ctx, candidate_id=request.candidate_id
            )
            try:
                await ctx.require_permissions(
                    acquisition.requirements,
                    ownership=ctx.filesystem_ownership,
                    refusal_aliases=acquisition.refusal_aliases,
                )
                package = await acquisition.capture(ctx)
                if package.candidate_id != request.candidate_id:
                    raise ValueError(
                        "Prepared remote Plugin source changed candidate identity"
                    )
                if isinstance(request, PluginRemoteInstallRequest) and (
                    package.manifest.name,
                    package.manifest.version,
                    package.content_digest,
                ) != (request.name, request.version, request.content_digest):
                    raise ValueError(
                        "Remote Plugin artifact does not match its frozen approval proof"
                    )
            except BaseException:
                acquisition.close()
                raise
            binding = PermissionRequirement(
                object=PluginBindingPermissionObject(
                    instance_id=ctx.instance_id,
                    context_id=caller.context_id,
                    package_name=str(package.manifest.name),
                ),
                level=PermissionLevel.READ_WRITE,
            )
            requirements = (
                context_read,
                read,
                *(
                    (binding,)
                    if isinstance(request, PluginRemoteInstallRequest)
                    else ()
                ),
                *acquisition.requirements,
            )

            async def invoke_remote(
                value: PluginExternalCandidateRequest, current: StepKernelCtx
            ) -> JsonValue:
                _require_plugin_invocation(ctx, current)
                await current.require_permissions(
                    requirements,
                    ownership=(context_read, *current.filesystem_ownership),
                    refusal_aliases=acquisition.refusal_aliases,
                )
                if package.candidate_id != value.candidate_id:
                    raise ValueError(
                        "Frozen remote Plugin intent changed candidate identity"
                    )
                if isinstance(value, PluginRemoteInstallRequest):
                    if (
                        package.manifest.name,
                        package.manifest.version,
                        package.content_digest,
                    ) != (value.name, value.version, value.content_digest):
                        raise ValueError(
                            "Remote Plugin artifact does not match its frozen approval proof"
                        )
                    await current.require_permissions(
                        requirements,
                        ownership=(context_read, *current.filesystem_ownership),
                        refusal_aliases=acquisition.refusal_aliases,
                    )
                    return await self._use_cases.agent_install_remote_prepared(
                        self._runtime,
                        context_id=caller.context_id,
                        package=package,
                        idempotency_key=IdempotencyKey(
                            f"plugin-agent:{caller.operation_id}:{operation.value}"
                        ),
                    )
                return {
                    "candidate_id": package.candidate_id,
                    "name": package.manifest.name,
                    "version": package.manifest.version,
                    "content_digest": package.content_digest,
                    "source": package.source.value,
                }

            return PreparedEffect(
                provider_input=request,
                _execute=invoke_remote,
                requirements=requirements,
                ownership=(context_read, *ctx.filesystem_ownership),
                refusal_aliases=acquisition.refusal_aliases,
                display=(
                    plugin_request_facts(
                        package,
                        action=PluginRequestAction.INSTALL,
                        source=PluginRequestSource(package.source.value),
                    )
                    if isinstance(request, PluginRemoteInstallRequest)
                    else None
                ),
                _close=acquisition.close,
            )
        if (
            operation is PluginOperation.REMOVE
            and type(request) is PluginExactPackageRequest
        ):
            target = self._use_cases.prepare_plugin_removal(
                self._runtime, name=request.name, version=request.version
            )
            remove_requirement = PermissionRequirement(
                object=self._catalog, level=PermissionLevel.READ_WRITE
            )
            # The instance loses the package, so only the person's answer on a
            # card naming it removes it.
            removed = person_answered_object(
                ctx.instance_id,
                caller.context_id,
                INSTANCE_PLUGIN_CHANGE_RESOURCE,
                f"remove {request.name}@{request.version}",
            )
            person_answer = PermissionRequirement(
                object=removed, level=PermissionLevel.READ_WRITE
            )

            async def invoke_remove(
                value: PreparedPluginRemove, current: StepKernelCtx
            ) -> JsonValue:
                _require_plugin_invocation(ctx, current)
                await current.require_permissions(
                    (context_read, remove_requirement, person_answer),
                    ownership=(context_read,),
                )
                return await self._remove_prepared(value, current)

            return PreparedEffect(
                provider_input=PreparedPluginRemove(
                    target=target,
                    key=IdempotencyKey(
                        f"plugin-agent:{caller.operation_id}:{operation.value}"
                    ),
                ),
                _execute=invoke_remove,
                requirements=(context_read, remove_requirement, person_answer),
                ownership=(context_read,),
                target_evidence=(
                    PermissionTargetEvidence(
                        object=removed,
                        reason=(
                            f"Remove the Plugin {request.name} {request.version} "
                            "from the instance catalog"
                        ),
                    ),
                ),
            )
        raise TypeError("Plugin operation and typed request do not match")

    async def _remove_prepared(
        self, intent: PreparedPluginRemove, ctx: StepKernelCtx
    ) -> JsonValue:
        return await self._use_cases.agent_remove_prepared(
            self._runtime, target=intent.target, idempotency_key=intent.key
        )

    async def authorize_owned_effect(
        self,
        *,
        identity: str,
        arguments: JsonObject,
        caller: ContextCaller,
        filesystem_projection: ContextFilesystemProjection,
    ) -> bool:
        if identity in {"skill.list", "skill.activate", "skill.deactivate"}:
            await self._configurations.require_context_access_held(caller.context_id)
            self._skills.require_skill_authority(
                operation={
                    "skill.list": SkillOperation.LIST,
                    "skill.activate": SkillOperation.ACTIVATE,
                    "skill.deactivate": SkillOperation.DEACTIVATE,
                }[identity],
                arguments=arguments,
                caller=caller,
            )
            return True
        return False

    def _require_caller(
        self,
        caller: ContextCaller,
        filesystem_projection: ContextFilesystemProjection,
    ) -> ResolvedContext:
        state = self._contexts.resident_state(caller.context_id)
        configuration = _caller_configuration(state, caller, self._configurations)
        if (filesystem_projection.context_id, filesystem_projection.run_id) != (
            caller.context_id,
            caller.run_id,
        ):
            raise ValueError(
                "Plugin operation requires its caller's exact filesystem capability"
            )
        return configuration

    async def execute_skill(
        self,
        *,
        operation: SkillOperation,
        arguments: JsonObject,
        caller: ContextCaller,
    ) -> JsonValue:
        return await self._skills.execute_skill(
            operation=operation,
            arguments=arguments,
            caller=caller,
        )

    async def submit_instance(self, command: Command) -> AppendReceipt:
        return await self._runtime.submit_instance(command)

    async def read_instance_command_receipt(
        self, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        return await self._runtime.read_instance_command_receipt(command_id)

    async def read_instance_message(self, message_id: MessageId) -> Message | None:
        return await self._runtime.read_instance_message(message_id)


class SkillAgentUseCases:
    """Skill activation belongs to one admitted Run's frozen configuration."""

    def __init__(
        self,
        use_cases: PluginUseCases,
        runtime: PluginLibraryRuntime,
        *,
        contexts: ContextActorAccess,
        configurations: ContextRuntimeQueries,
        deadline_factory: Callable[[], LocalDeadline],
    ) -> None:
        self._use_cases = use_cases
        self._runtime = runtime
        self._contexts = contexts
        self._configurations = configurations
        self._deadline_factory = deadline_factory

    def require_skill_authority(
        self,
        *,
        operation: SkillOperation,
        arguments: JsonObject,
        caller: ContextCaller,
    ) -> tuple[RunRecord | InferenceAdmission, tuple[EffectiveSkillPackage, ...]]:
        state = self._contexts.resident_state(caller.context_id)
        effective = self._use_cases.effective_skills(
            self._runtime,
            configuration=_caller_configuration(state, caller, self._configurations),
        )
        if operation is SkillOperation.LIST:
            if arguments:
                raise ValueError("Skill listing takes no arguments")
        else:
            request = _SkillNameRequest.model_validate(arguments)
            if not any(item.declaration.name == request.name for item in effective):
                raise ValueError(
                    f"Skill is not effective in the admitted Run: {request.name}"
                )
        if caller.run_id is not None:
            return _caller_run(state, caller), effective
        if not state.code_runs.admissions:
            raise ValueError("Skill operation requires an admitted Inference")
        _skill_claim(state, caller, operation)
        return state.code_runs.admissions[-1], effective

    async def execute_skill(
        self,
        *,
        operation: SkillOperation,
        arguments: JsonObject,
        caller: ContextCaller,
    ) -> JsonValue:
        await self._configurations.require_context_access(caller.context_id)
        run, effective = self.require_skill_authority(
            operation=operation,
            arguments=arguments,
            caller=caller,
        )
        pins = (
            run.effective_skills
            if isinstance(run, InferenceAdmission)
            else run.execution_skills
        )
        active = frozenset(item.name for item in pins)
        if operation is SkillOperation.LIST:
            return [
                {
                    "name": item.declaration.name,
                    "description": item.declaration.description,
                    "when_to_use": item.declaration.when_to_use,
                    "state": (
                        SkillState.ACTIVE
                        if item.declaration.name in active
                        else SkillState.INACTIVE
                    ).value,
                }
                for item in effective
            ]
        request = _SkillNameRequest.model_validate(arguments)
        selected = next(
            (item for item in effective if item.declaration.name == request.name), None
        )
        if selected is None:
            raise ValueError(
                f"Skill is not effective in the admitted Run: {request.name}"
            )
        source = RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("skill.agent"),
        )
        activating = operation is SkillOperation.ACTIVATE
        if isinstance(run, InferenceAdmission):
            state = self._contexts.resident_state(caller.context_id)
            claim = _skill_claim(state, caller, operation)
            # An ended Inference's pinned configuration may be unloaded after
            # restart. Load that exact digest before granting a Skill.
            if activating:
                await self._configurations.inference_execution(
                    state, run.origin.operation_id
                )
            command_name = (
                ACTIVATE_INFERENCE_SKILL if activating else DEACTIVATE_INFERENCE_SKILL
            )
            command_id = _skill_command_id(caller, operation, command_name)
            message_id = derive_message_id(command_id, 0)
            occurred_at = self._runtime.command_time()
            data = (
                ActivateInferenceSkill(
                    context_id=caller.context_id,
                    inference_id=run.origin.operation_id,
                    operation_id=caller.operation_id,
                    claim_id=claim.claim_id,
                    plugin_name=selected.plugin_name,
                    name=request.name,
                    message_id=message_id,
                    occurred_at=occurred_at,
                    source=source,
                )
                if activating
                else DeactivateInferenceSkill(
                    context_id=caller.context_id,
                    inference_id=run.origin.operation_id,
                    operation_id=caller.operation_id,
                    claim_id=claim.claim_id,
                    name=request.name,
                    message_id=message_id,
                    occurred_at=occurred_at,
                    source=source,
                )
            )
        else:
            command_name = ACTIVATE_RUN_SKILL if activating else DEACTIVATE_RUN_SKILL
            command_id = _skill_command_id(caller, operation, command_name)
            message_id = derive_message_id(command_id, 0)
            occurred_at = self._runtime.command_time()
            data = (
                ActivateRunSkill(
                    context_id=caller.context_id,
                    run_id=run.invocation.run_id,
                    plugin_name=selected.plugin_name,
                    name=request.name,
                    message_id=message_id,
                    occurred_at=occurred_at,
                    source=source,
                )
                if activating
                else DeactivateRunSkill(
                    context_id=caller.context_id,
                    run_id=run.invocation.run_id,
                    name=request.name,
                    message_id=message_id,
                    occurred_at=occurred_at,
                    source=source,
                )
            )
        try:
            await self._contexts.submit(
                caller.context_id,
                Command(command_id=command_id, name=command_name, data=data),
                deadline=self._deadline_factory(),
            )
            changed = True
        except RunSkillRefused as refused:
            # Repeating the state the Skill is already in is an idempotent
            # outcome; the Skill decision is the one lifecycle authority.
            if refused.reason not in _UNCHANGED_SKILL_REFUSALS:
                raise
            changed = False
        if operation is SkillOperation.DEACTIVATE:
            return {
                "name": request.name,
                "state": SkillState.INACTIVE.value,
                "changed": changed,
            }
        return {
            "name": request.name,
            "state": SkillState.ACTIVE.value,
            "changed": changed,
        }


def _caller_configuration(
    state: ContextState, caller: ContextCaller, configurations: ContextRuntimeQueries
) -> ResolvedContext:
    """A Run keeps the configuration it was admitted with; code reads the current one."""

    if caller.run_id is None:
        return configurations.resident_configuration(caller.context_id)
    return _caller_run(state, caller).configuration


def _skill_claim(
    state: ContextState, caller: ContextCaller, operation: SkillOperation
) -> CodeRunClaim:
    record = state.current_operations.get(caller.operation_id)
    claim = None if record is None else calling_code(state, record)
    if (
        state.record.context_id != caller.context_id
        or claim is None
        or record is None
        or record.request.name != operation.value
    ):
        raise ValueError("Skill operation requires its actual live CodeRun call")
    return claim


def _skill_command_id(
    caller: ContextCaller, operation: SkillOperation, command_name: CommandName
) -> CommandId:
    return derive_ingress_command_id(
        IdempotencyKey(f"skill-agent:{caller.operation_id}:{operation.value}"),
        command_name,
    )


def _caller_run(state: ContextState, caller: ContextCaller) -> RunRecord:
    if state.record.context_id != caller.context_id:
        raise ValueError("Plugin operation resolved a different Context")
    run = next(
        (
            item
            for item in legacy_runs.retained_runs(state)
            if item.invocation.run_id == caller.run_id
        ),
        None,
    )
    if run is None or run.phase in (
        RunPhase.SUCCEEDED,
        RunPhase.FAILED,
        RunPhase.CANCELLED,
    ):
        raise ValueError("Plugin operation requires its own active admitted Run")
    return run


__all__ = ["PluginAgentUseCases", "PluginAgentUseCasesPort", "SkillAgentUseCases"]
