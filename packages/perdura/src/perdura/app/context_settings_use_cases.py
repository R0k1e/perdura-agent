"""Operator settings over the canonical live or frozen Context configuration."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from functools import partial
from typing import NamedTuple, Protocol, Self

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    ChannelPermissionObject,
    ContextPermissionObject,
    PermissionConfiguration,
    PermissionDecider,
    PermissionObject,
    PluginBindingPermissionObject,
)
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    IdempotencyConflictBoundaryError,
    MutationCallContext,
    ValidationBoundaryError,
    authorize_operator_call,
    boundary_result,
    boundary_result_passthrough,
)
from perdura.app.config.owner_scoped_secrets import ScopedSecretFieldState
from perdura.app.config.scoped_settings import ScopedSettingsPatch
from perdura.app.config.scoped_settings_document import (
    build_context_settings_document,
    context_settings_intent,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_permission_rules import (
    materialize_permission_rules,
    rule_without_effect,
)
from perdura.app.context_row_reads import OperatorRowReads
from perdura.app.settings_use_cases import (
    InstanceSettingsRuntime,
    SettingsConfig,
    SettingsUseCases,
)
from perdura.app.task_permissions import (
    TaskPermissionRevocation,
    TaskPermissionsListing,
    read_task_permissions,
    revoke_context_task_permission,
)
from perdura.app.unavailable_contexts import unavailable_context
from perdura.contracts.config.sections.secrets import SecretLocatorView
from perdura.contracts.dashboard.context_permissions import (
    ContextPermissionsPatchRequest,
    DashboardContextPermissionScopeView,
    DashboardContextPermissionsView,
    DashboardPermissionObjectCatalogView,
)
from perdura.contracts.dashboard.context_resources import (
    ContextResourceGrantsPatchRequest,
    DashboardContextResourceGrantsView,
)
from perdura.contracts.dashboard.scopes import (
    ConfigValueSource,
    DashboardScopedSettingsDocumentView,
)
from perdura.contracts.public.context_list import PublicUnavailableContext
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.permissions import (
    rule_applies_to_context,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.resolution import ContextLineage, ResolvedContext
from perdura.kernel.context.rows import CHANNEL, addressed_inference
from perdura.kernel.context.security_commands import (
    ChangeContextPermissions,
    ChangeContextResourceGrants,
    ChangeContextSecret,
    ContextPermissionsChanged,
)
from perdura.kernel.context.settings_commands import (
    CHANGE_CONTEXT_SETTINGS,
    ChangeContextSettings,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_intent_digest,
    derive_message_id,
    derive_secret_binding_id,
    stored_message_id,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    PositionedMessage,
)
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    CommandName,
    ContextId,
    InferenceAddress,
    MessageId,
    RuntimeComponentId,
    SecretName,
)
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from returns.result import Failure, Result


class _PermissionsAsked(NamedTuple):
    now: ContextNow
    goal_epoch: int


def _permissions_asked(
    rows: ContextRows, *, inference_id: InferenceAddress | None
) -> _PermissionsAsked:
    """The Context, and the goal whose rules hold: its own or an Inference's."""

    now = context_now(rows)
    admission = (
        None if inference_id is None else addressed_inference(rows, inference_id)
    )
    return _PermissionsAsked(
        now=now,
        goal_epoch=now.record.permission_goal_epoch
        if admission is None
        else admission.permission_goal_epoch,
    )


class _KnownObjects(NamedTuple):
    now: ContextNow
    open_channels: tuple[ChannelId, ...]


def _known_objects(rows: ContextRows) -> _KnownObjects:
    return _KnownObjects(
        now=context_now(rows),
        open_channels=tuple(
            channel.definition.channel_id
            for channel in rows.all(CHANNEL)
            if channel.is_open
        ),
    )


class ContextSettingsRuntime(InstanceSettingsRuntime, OperatorRowReads, Protocol):
    async def pending_requests(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> tuple[PostedCommunicationMessage, ...]: ...

    async def snapshot_directory(
        self, call_context: BoundaryCallContext
    ) -> ContextDirectory: ...

    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None: ...

    def hold(self) -> AbstractAsyncContextManager[None]: ...
    async def require_context_access_held(self, context_id: ContextId) -> None: ...
    async def submit(
        self, call_context: MutationCallContext, context_id: ContextId, command: Command
    ) -> AppendReceipt: ...
    async def read_command_receipt(
        self,
        call_context: BoundaryCallContext,
        context_id: ContextId,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None: ...
    async def now(
        self, call_context: BoundaryCallContext, context_id: ContextId
    ) -> ContextNow: ...
    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...

    async def read_configuration(
        self, state: ContextNow, run_id: InferenceAddress | None = None
    ) -> ResolvedContext: ...
    async def read_configuration_held(
        self, state: ContextNow, run_id: InferenceAddress | None = None
    ) -> ResolvedContext: ...
    async def lineage_for_held(self, state: ContextNow) -> ContextLineage: ...


class ContextSettingsApplicationService(Protocol):
    async def permission_objects(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardPermissionObjectCatalogView, BoundaryError]: ...

    async def read(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress | None = None,
    ) -> Result[DashboardScopedSettingsDocumentView, BoundaryError]: ...
    async def patch(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request: ContextSettingsPatchRequest,
    ) -> Result[DashboardScopedSettingsDocumentView, BoundaryError]: ...
    async def decide_secret(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        name: SecretName,
        request: ContextSecretDecisionRequest,
    ) -> Result[DashboardScopedSettingsDocumentView, BoundaryError]: ...
    async def resource_grants(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardContextResourceGrantsView, BoundaryError]: ...
    async def patch_resource_grants(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request: ContextResourceGrantsPatchRequest,
    ) -> Result[DashboardContextResourceGrantsView, BoundaryError]: ...
    async def permissions(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress | None = None,
    ) -> Result[DashboardContextPermissionsView, BoundaryError]: ...
    async def patch_permissions(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request: ContextPermissionsPatchRequest,
    ) -> Result[DashboardContextPermissionsView, BoundaryError]: ...
    async def list_task_permissions(
        self, call: BoundaryCallContext
    ) -> Result[TaskPermissionsListing, BoundaryError]: ...
    async def revoke_task_permission(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        entry: AlwaysAllowEntry,
    ) -> Result[TaskPermissionRevocation, BoundaryError]: ...


class ContextSettingsUseCases:
    def __init__(
        self,
        runtime: ContextSettingsRuntime,
        config: SettingsConfig,
        *,
        settings: SettingsUseCases,
    ) -> None:
        self._runtime = runtime
        self._config = config
        self._settings = settings

    async def read(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress | None = None,
    ) -> Result[DashboardScopedSettingsDocumentView, BoundaryError]:
        async def operation() -> DashboardScopedSettingsDocumentView:
            async with self._runtime.hold():
                state = await self._runtime.now(call, context_id)
                configuration = await self._runtime.read_configuration_held(
                    state, inference_id
                )
                lineage = await self._runtime.lineage_for_held(state)
                read_only = inference_id is not None or any(
                    node.lifecycle is not ContextLifecycle.OPEN
                    for node in lineage.nodes
                )
            leaf = configuration.lineage[-1]
            locators = tuple(
                SecretLocatorView(
                    key=str(item.name),
                    origin=item.origin,
                    configured=item.binding is not None,
                    source=ConfigValueSource.CONTEXT,
                    effective_source=ConfigValueSource.CONTEXT
                    if item.binding is not None
                    else None,
                    local_decision=(
                        SecretLocalDecision.INHERIT
                        if item.origin != leaf
                        else SecretLocalDecision.DISABLE
                        if item.binding is None
                        else SecretLocalDecision.BIND
                    ),
                )
                for item in configuration.secrets
            )
            return build_context_settings_document(
                configuration=configuration,
                context_id=context_id,
                inference_id=inference_id,
                read_only=read_only,
                provider_options_catalog=self._config.provider_options_catalog(),
                instance_model_ids=tuple(
                    str(item.model_id) for item in self._runtime.state.settings.models
                ),
                secret_field_state=ScopedSecretFieldState(
                    local_locators=tuple(
                        item for item in locators if item.origin == leaf
                    ),
                    effective_locators=locators,
                    inherited_from=ConfigValueSource.CONTEXT
                    if locators
                    else ConfigValueSource.BUILTIN,
                ),
            )

        return await boundary_result(operation)

    async def patch(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request: ContextSettingsPatchRequest,
    ) -> Result[DashboardScopedSettingsDocumentView, BoundaryError]:
        async def operation() -> Result[
            DashboardScopedSettingsDocumentView, BoundaryError
        ]:
            authorize_operator_call(call.call)
            values, fields = context_settings_intent(request.patch)
            if values.default_model_id is not None and values.default_model_id not in {
                str(item.model_id) for item in self._runtime.state.settings.models
            }:
                raise ValueError(
                    "Context model must exist in the Instance model catalog"
                )
            command_id = derive_ingress_command_id(
                call.idempotency_key, CHANGE_CONTEXT_SETTINGS
            )
            async with self._runtime.hold():
                await self._runtime.now(call.call, context_id)
                receipt = await self._runtime.read_command_receipt(
                    call.call, context_id, command_id
                )
                if receipt is None:
                    await self._runtime.require_context_access_held(context_id)
                await self._runtime.submit(
                    call,
                    context_id,
                    Command(
                        command_id=command_id,
                        name=CHANGE_CONTEXT_SETTINGS,
                        data=ChangeContextSettings(
                            context_id=context_id,
                            expected_revision=request.expected_revision,
                            settings=values,
                            fields=fields,
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=self._runtime.command_time(),
                            source=_source(),
                        ),
                    ),
                )
            return await self.read(call.call, context_id)

        return await boundary_result_passthrough(operation)

    async def decide_secret(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        name: SecretName,
        request: ContextSecretDecisionRequest,
    ) -> Result[DashboardScopedSettingsDocumentView, BoundaryError]:
        async def operation() -> Result[
            DashboardScopedSettingsDocumentView, BoundaryError
        ]:
            canonical_name = SecretName(str(name).strip())
            if not canonical_name:
                raise ValueError("Secret binding requires a non-empty name")
            command_name = CommandName("context.change_secret")
            command_id = derive_ingress_command_id(call.idempotency_key, command_name)
            async with self._runtime.hold():
                state = await self._runtime.now(call.call, context_id)
                receipt = await self._runtime.read_command_receipt(
                    call.call, context_id, command_id
                )
                if receipt is None:
                    await self._runtime.require_context_access_held(context_id)
                    if state.record.revision != request.expected_revision:
                        raise ContextCommandRefused("Context secret revision is stale")
                prepared = ()
                binding = None
                if request.decision is SecretLocalDecision.BIND:
                    if request.value is None:
                        raise ValueError("Secret bind is missing its value")
                    prepared = await self._settings.prepare_context_secret_batch(
                        context_id=context_id,
                        command_id=command_id,
                        fields=(
                            (str(canonical_name), request.value.get_secret_value()),
                        ),
                        binding_identities=(
                            (
                                canonical_name,
                                next(
                                    (
                                        item.binding_identity
                                        for item in state.record.declarations.secret_bindings
                                        if item.name == canonical_name
                                    ),
                                    derive_secret_binding_id(
                                        command_id, canonical_name
                                    ),
                                ),
                            ),
                        ),
                    )
                    binding = InstanceSecretBinding(
                        name=canonical_name,
                        revision=prepared[0].revision,
                        binding_identity=prepared[0].binding_identity,
                    )
                await self._runtime.submit(
                    call,
                    context_id,
                    Command(
                        command_id=command_id,
                        name=command_name,
                        data=ChangeContextSecret(
                            context_id=context_id,
                            expected_revision=request.expected_revision,
                            name=canonical_name,
                            decision=request.decision,
                            binding=binding,
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=self._runtime.command_time(),
                            source=_source(),
                        ),
                    ),
                )
                if prepared:
                    settled = await self._runtime.now(call.call, context_id)
                    await self._settings.finalize_secret_batch(
                        prepared, before=state.record, after=settled.record
                    )
            return await self.read(call.call, context_id)

        return await boundary_result_passthrough(operation)

    async def resource_grants(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
    ) -> Result[DashboardContextResourceGrantsView, BoundaryError]:
        async def operation() -> DashboardContextResourceGrantsView:
            async with self._runtime.hold():
                state = await self._runtime.now(call, context_id)
                lineage = await self._runtime.lineage_for_held(state)
                return DashboardContextResourceGrantsView(
                    context_id=state.record.context_id,
                    revision=state.record.revision,
                    read_only=any(
                        node.lifecycle is not ContextLifecycle.OPEN
                        for node in lineage.nodes
                    ),
                    resource_grants=state.record.declarations.resource_grants,
                )

        return await boundary_result(operation)

    async def patch_resource_grants(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request: ContextResourceGrantsPatchRequest,
    ) -> Result[DashboardContextResourceGrantsView, BoundaryError]:
        async def operation() -> Result[
            DashboardContextResourceGrantsView, BoundaryError
        ]:
            command_name = CommandName("context.change_resource_grants")
            command_id = derive_ingress_command_id(call.idempotency_key, command_name)
            async with self._runtime.hold():
                await self._runtime.now(call.call, context_id)
                await self._runtime.submit(
                    call,
                    context_id,
                    Command(
                        command_id=command_id,
                        name=command_name,
                        data=ChangeContextResourceGrants(
                            context_id=context_id,
                            expected_revision=request.expected_revision,
                            resource_grants=request.resource_grants,
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=self._runtime.command_time(),
                            source=_source(),
                        ),
                    ),
                )
            return await self.resource_grants(call.call, context_id)

        return await boundary_result_passthrough(operation)

    async def permissions(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress | None = None,
    ) -> Result[DashboardContextPermissionsView, BoundaryError]:
        async def operation() -> DashboardContextPermissionsView:
            async with self._runtime.hold():
                state, goal_epoch = await self._runtime.read(
                    call,
                    context_id,
                    partial(_permissions_asked, inference_id=inference_id),
                )
                configuration = await self._runtime.read_configuration_held(
                    state, inference_id
                )
                lineage = await self._runtime.lineage_for_held(state)
                read_only = inference_id is not None or any(
                    node.lifecycle is not ContextLifecycle.OPEN
                    for node in lineage.nodes
                )
            leaf = configuration.permission_scopes[-1]
            return DashboardContextPermissionsView(
                context_id=context_id,
                inference_id=inference_id,
                revision=leaf.origin.revision,
                read_only=read_only,
                lineage=configuration.lineage,
                local_permissions=leaf.permissions,
                effective_scopes=tuple(
                    DashboardContextPermissionScopeView(
                        origin=item.origin,
                        permissions=PermissionConfiguration(
                            rules=tuple(
                                rule
                                for rule in item.permissions.rules
                                if rule_applies_to_context(
                                    rule, item.origin.context_id, context_id, goal_epoch
                                )
                            )
                        ),
                    )
                    for item in configuration.permission_scopes
                ),
            )

        return await boundary_result(operation)

    async def permission_objects(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardPermissionObjectCatalogView, BoundaryError]:
        async def operation() -> DashboardPermissionObjectCatalogView:
            authorize_operator_call(call)
            known = await self._runtime.read(call, context_id, _known_objects)
            state = known.now
            pending = await self._runtime.pending_requests(call, context_id)
            objects: list[PermissionObject] = [
                AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID)
            ]
            configuration = await self._runtime.read_configuration(state)
            for scope in configuration.permission_scopes:
                objects.extend(rule.object for rule in scope.permissions.rules)
            for message in pending:
                content = message.content
                if isinstance(content, InteractionRequestContent) and isinstance(
                    content.request, ApprovalRequest
                ):
                    objects.extend(
                        requirement.object
                        for permission in content.request.permissions
                        for requirement in permission.requirements
                    )
            unavailable: list[PublicUnavailableContext] = []
            directory = await self._runtime.snapshot_directory(call)
            for entry in directory.entries:
                if entry.phase is not ContextProvisioningPhase.READY:
                    continue
                target_id = entry.intent.context_id
                objects.append(
                    ContextPermissionObject(
                        instance_id=LOCAL_INSTANCE_ID, context_id=target_id
                    )
                )
                try:
                    target, resolved = (
                        (known, configuration)
                        if target_id == context_id
                        else await self._target(call, target_id)
                    )
                except ContextRuntimeUnavailableError as error:
                    unavailable.append(
                        await unavailable_context(self._runtime, call, entry, error)
                    )
                    continue
                objects.extend(
                    ChannelPermissionObject(
                        instance_id=LOCAL_INSTANCE_ID,
                        context_id=target_id,
                        channel_id=channel_id,
                    )
                    for channel_id in target.open_channels
                )
                objects.extend(
                    PluginBindingPermissionObject(
                        instance_id=LOCAL_INSTANCE_ID,
                        context_id=target_id,
                        package_name=str(plugin.binding.name),
                    )
                    for plugin in resolved.plugins
                    if plugin.binding is not None
                )
            unique = {
                object.model_dump_json(): object
                for object in objects
                if object.decided_by is not PermissionDecider.SANDBOX_MODE
            }
            return DashboardPermissionObjectCatalogView(
                context_id=context_id,
                revision=state.record.revision,
                objects=tuple(unique.values()),
                unavailable=tuple(unavailable),
            )

        return await boundary_result(operation)

    async def _target(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> tuple[_KnownObjects, ResolvedContext]:
        known = await self._runtime.read(call, context_id, _known_objects)
        return known, await self._runtime.read_configuration(known.now)

    async def patch_permissions(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        request: ContextPermissionsPatchRequest,
    ) -> Result[DashboardContextPermissionsView, BoundaryError]:
        async def operation() -> Result[DashboardContextPermissionsView, BoundaryError]:
            authorize_operator_call(call.call)
            refusal = rule_without_effect(request.permissions)
            if refusal is not None:
                return Failure(
                    ValidationBoundaryError(problem=BoundaryProblem(message=refusal))
                )
            command_name = CommandName("context.change_permissions")
            command_id = derive_ingress_command_id(call.idempotency_key, command_name)
            message_id = derive_message_id(command_id, 0)
            intent_digest = derive_intent_digest(
                "context-permission-edit", request.model_dump_json()
            )
            async with self._runtime.hold():
                state = await self._runtime.now(call.call, context_id)
                prior = await self._runtime.read_command_receipt(
                    call.call, context_id, command_id
                )
                if prior is not None:
                    stored_id = stored_message_id(command_id, prior.receipt.message_ids)
                    if stored_id is None:
                        raise RuntimeError(
                            "Permission edit receipt does not identify its canonical fact"
                        )
                    message_id = stored_id
                    positioned = await self._runtime.get_message(context_id, message_id)
                    if (
                        positioned is None
                        or positioned[2].meta.id != message_id
                        or not isinstance(positioned[2].data, ContextPermissionsChanged)
                        or positioned[2].data.context_id != context_id
                    ):
                        raise RuntimeError(
                            "Permission edit receipt does not identify its canonical fact"
                        )
                    if (
                        positioned[2].data.edit_intent_digest is None
                        or positioned[2].data.edit_intent_digest != intent_digest
                    ):
                        return Failure(
                            IdempotencyConflictBoundaryError(
                                problem=BoundaryProblem(
                                    message="Idempotency-Key was reused with different input.",
                                    detail={"command_id": str(command_id)},
                                )
                            )
                        )
                else:
                    await self._runtime.require_context_access_held(context_id)
                    permissions = materialize_permission_rules(
                        request.permissions,
                        context_id=context_id,
                        goal_epoch=state.record.permission_goal_epoch,
                        command_id=command_id,
                        existing=state.record.declarations.permissions.rules,
                    )
                    await self._runtime.submit(
                        call,
                        context_id,
                        Command(
                            command_id=command_id,
                            name=command_name,
                            data=ChangeContextPermissions(
                                edit_intent_digest=intent_digest,
                                context_id=context_id,
                                expected_revision=request.expected_revision,
                                permissions=permissions,
                                message_id=message_id,
                                occurred_at=self._runtime.command_time(),
                                source=_source(),
                            ),
                        ),
                    )
            return await self.permissions(call.call, context_id)

        return await boundary_result_passthrough(operation)

    async def list_task_permissions(
        self, call: BoundaryCallContext
    ) -> Result[TaskPermissionsListing, BoundaryError]:
        return await boundary_result(lambda: read_task_permissions(self._runtime, call))

    async def revoke_task_permission(
        self,
        call: MutationCallContext,
        context_id: ContextId,
        entry: AlwaysAllowEntry,
    ) -> Result[TaskPermissionRevocation, BoundaryError]:
        return await boundary_result(
            lambda: revoke_context_task_permission(
                self._runtime, call, context_id, entry
            )
        )


def _source() -> RuntimeMessageSource:
    return RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("context-settings"),
    )


class ContextSettingsPatchRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    expected_revision: int = Field(ge=0)
    patch: ScopedSettingsPatch


class ContextSecretDecisionRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    expected_revision: int = Field(ge=0)
    decision: SecretLocalDecision
    value: SecretStr | None = None

    @model_validator(mode="after")
    def _valid_value(self) -> Self:
        if self.decision is SecretLocalDecision.BIND:
            if self.value is None or not self.value.get_secret_value():
                raise ValueError("Secret bind requires a nonempty value")
        elif self.value is not None:
            raise ValueError("Secret release or disable cannot carry plaintext")
        return self
