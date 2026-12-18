"""Provision an operator Context before activating its first actionable input."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from json import dumps
from pathlib import Path

from anyio import to_thread
from loguru import logger
from perdura.abi.context import ContextTitleSource
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.context_creation import (
    ContextCreationIMProfile,
    ContextCreationInput,
    ContextCreationPreparation,
    ContextCreationProfileReference,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.json import JsonValue
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.endpoint import ImportedSpeakerRole, dashboard_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    BoundarySourcePlane,
    BoundaryTraceContext,
    IdempotencyConflictBoundaryError,
    MutationCallContext,
    ValidationBoundaryError,
    boundary_result_passthrough,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_command_admission import ContextCommandAdmission
from perdura.app.context_provisioning import (
    ContextProvisioningService,
    context_provisioning_command_id,
)
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.context_use_cases import workspace_responsible
from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretBindingOwnerKind,
    SecretOperationPort,
)
from perdura.app.workspace_folder import WorkspaceFolderPolicy
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.contracts.public.context_creation import (
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
)
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.runtime.context_external_bootstrap import ExternalContextBootstrap
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.history_import_commands import (
    IMPORT_CHANNEL_HISTORY,
    ImportChannelHistory,
    ImportedHistoryMessage,
    import_history_message_ids,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.creation import (
    ACTIVATE_CONTEXT_CREATION,
    ActivateContextCreation,
)
from perdura.kernel.context.goal import ContextGoalSignature
from perdura.kernel.context.initial_skill import InitialRunSkill
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.resource_access import parent_context_control_grant
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.python_value import (
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_intent_digest,
    derive_message_id,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    OccurredAt,
    OperationId,
    PrincipalId,
    RequestId,
    RuntimeComponentId,
)
from pydantic import TypeAdapter
from returns.result import Failure, Result, Success

# What a public-API Context returns: one JSON value. None is not one; a bare
# return is refused where a contract is declared, so the contract states it.
_PUBLIC_RETURN_CONTRACT = TypeAdapter(
    bool | int | float | str | list[JsonValue] | dict[str, JsonValue]
)


@dataclass(frozen=True)
class LocalExternalContextCreation:
    directory: Callable[[], ContextDirectory]
    contexts: ContextSupervisor
    reads: LocalOperatorContextReads
    commands: ContextCommandAdmission
    coordinator: ContextAdmissionCoordinator
    configurations: ContextRuntimeQueries
    provisioning: ContextProvisioningService
    bootstrap: ExternalContextBootstrap
    secrets: SecretOperationPort
    folders: WorkspaceFolderPolicy
    instance_root: Path
    clock: Callable[[], OccurredAt]
    deadline: Callable[[], LocalDeadline]

    async def create(
        self,
        call: MutationCallContext,
        request: ContextCreateRequest,
        *,
        im_profile: ContextCreationIMProfile | None = None,
    ) -> Result[ContextCreated, BoundaryError]:
        if request.spec.layer is AgentRole.PERSONAL:
            if im_profile is not None:
                return Failure(
                    ValidationBoundaryError(
                        problem=BoundaryProblem(
                            message="A Task sent to Personal takes no IM profile."
                        )
                    )
                )
            return await boundary_result_passthrough(
                partial(self._deliver_to_personal, call, request)
            )

        async def operation() -> Result[ContextCreated, BoundaryError]:
            self.reads.authorize_operator_call(call.call)
            principal_id = call.call.principal_id
            if principal_id is None:
                raise ValueError("Context creation requires an authenticated principal")
            identity = derive_intent_digest(
                "public.context.create",
                str(call.call.principal_id),
                str(call.idempotency_key),
            )
            request_digest = derive_intent_digest(
                "public.context.create.request",
                dumps(
                    {
                        "request": request.model_dump(mode="json"),
                        "im_profile": None
                        if im_profile is None
                        else im_profile.model_dump(mode="json"),
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            )
            async with self.coordinator.hold():
                directory = await self.reads.directory(call.call)
                source_identity = (None, None, OperationId(identity))
                context_id = directory.mint_context_id(identity, source_identity)
                retained = directory.entry(context_id)
                if retained is not None:
                    if retained.intent.source_request_digest != request_digest:
                        return Failure(
                            IdempotencyConflictBoundaryError(
                                problem=BoundaryProblem(
                                    message="Idempotency-Key was reused with different input."
                                )
                            )
                        )
                    intent = retained.intent
                    await self._provision_parent_held(directory, intent)
                else:
                    admitted = self.folders.admit_requested(request.spec.folder)
                    if isinstance(admitted, Failure):
                        return Failure(admitted.failure())
                    folder = admitted.unwrap()
                    personal_id = directory.personal_context_id
                    if personal_id is None:
                        raise ContextCommandRefused(
                            "Personal Context has not been provisioned"
                        )
                    personal = await self.reads.snapshot(call.call, personal_id)
                    endpoint_id = personal.record.responsible_endpoint_id
                    if endpoint_id is None:
                        raise ValueError("Personal Context has no responsible endpoint")
                    responsible = personal.communication.endpoint(
                        endpoint_id
                    ).endpoint.descriptor
                    if not isinstance(responsible, ContextEndpointDescriptor):
                        raise ValueError(
                            "Personal Context responsibility has another endpoint kind"
                        )
                    if request.spec.layer is AgentRole.CHILD:
                        container = self._container_intent(
                            directory=directory,
                            principal_id=principal_id,
                            call=call,
                            personal_id=personal_id,
                            personal=responsible,
                            title=request.spec.name,
                            folder=folder,
                        )
                        await self.provisioning.create_held(container)
                        parent_id = container.context_id
                        parent_endpoint = container.initial_responsible
                        folder = None
                    else:
                        parent_id = personal_id
                        parent_endpoint = responsible
                    intent = self._task_intent(
                        call,
                        request,
                        context_id=context_id,
                        identity=identity,
                        request_digest=request_digest,
                        principal_id=principal_id,
                        parent_id=parent_id,
                        parent_endpoint=parent_endpoint,
                        personal=responsible,
                        folder=folder,
                    )
                if retained is None and im_profile is not None:
                    command_id = context_provisioning_command_id(intent)
                    binding = self._profile_binding(intent)
                    receipt = await to_thread.run_sync(
                        self.secrets.set,
                        command_id,
                        binding,
                        im_profile.model_dump_json(),
                    )
                    revision = receipt.revision
                    if revision is None:
                        raise ValueError(
                            "Context profile preparation requires an opaque secret revision"
                        )
                    preparation = intent.creation_preparation
                    if preparation is None:
                        raise ValueError(
                            "Context profile requires retained preparation"
                        )
                    intent = intent.model_copy(
                        update={
                            "creation_preparation": preparation.model_copy(
                                update={
                                    "profile": ContextCreationProfileReference(
                                        secret_name=binding.name, revision=revision
                                    ),
                                }
                            )
                        }
                    )
                await self.provisioning.create_held(intent)
                if (
                    intent.creation_preparation is not None
                    and intent.creation_preparation.profile is not None
                ):
                    await to_thread.run_sync(
                        self.secrets.mark_committed,
                        context_provisioning_command_id(intent),
                    )
            return await self._finish(call, intent, request)

        return await boundary_result_passthrough(operation)

    def _container_intent(
        self,
        *,
        directory: ContextDirectory,
        principal_id: PrincipalId,
        call: MutationCallContext,
        personal_id: ContextId,
        personal: ContextEndpointDescriptor,
        title: str | None,
        folder: str | None,
    ) -> ContextProvisioningIntent:
        """The Task's own empty workspace: no goal, so it never starts a Step."""

        identity = derive_intent_digest(
            "public.context.create.workspace",
            str(principal_id),
            str(call.idempotency_key),
        )
        container_id = directory.mint_context_id(
            identity, (None, None, OperationId(identity))
        )
        return ContextProvisioningIntent(
            context_id=container_id,
            parent_context_id=personal_id,
            layer=AgentRole.WORKSPACE,
            operation_id=OperationId(identity),
            title=title,
            title_source=ContextTitleSource.UNKNOWN
            if title is None
            else ContextTitleSource.MANUAL,
            goal="",
            initial_responsible=workspace_responsible(personal, container_id),
            initial_declarations=ContextDeclarations(
                resource_grants=(parent_context_control_grant(personal_id),)
            ),
            parent_endpoint=personal,
            workspace_folder=folder,
        )

    def _task_intent(
        self,
        call: MutationCallContext,
        request: ContextCreateRequest,
        *,
        context_id: ContextId,
        identity: str,
        request_digest: str,
        principal_id: PrincipalId,
        parent_id: ContextId,
        parent_endpoint: ContextEndpointDescriptor,
        personal: ContextEndpointDescriptor,
        folder: str | None,
    ) -> ContextProvisioningIntent:
        spec = request.spec
        occurred_at = self.clock()
        values = FilesystemPythonValueRepository(
            context_store_root(self.instance_root, context_id)
        )
        producer = PythonValueProducer(
            kind=PythonValueProducerKind.CONTEXT,
            producer_id=PythonValueProducerId(str(context_id)),
        )
        signature = ContextGoalSignature(
            arguments=values.write(
                request.args,
                producer=producer,
                slot=PythonValueSlot.CONTEXT_ARGUMENTS,
                created_at=occurred_at,
            ),
            arguments_excerpt=dumps(request.args, sort_keys=True),
            return_contract=values.write(
                _PUBLIC_RETURN_CONTRACT,
                producer=producer,
                slot=PythonValueSlot.CONTEXT_RETURN_CONTRACT,
                created_at=occurred_at,
            ),
            return_contract_excerpt="any JSON value except None",
        )
        intent = ContextProvisioningIntent(
            context_id=context_id,
            parent_context_id=parent_id,
            layer=request.spec.layer,
            operation_id=OperationId(identity),
            source_request_digest=request_digest,
            title=spec.name,
            title_source=ContextTitleSource.UNKNOWN
            if spec.name is None
            else ContextTitleSource.MANUAL,
            goal=request.goal,
            goal_signature=signature,
            creation_preparation=ContextCreationPreparation(
                input=values.write_text(
                    ContextCreationInput(declarations=spec).model_dump_json(),
                    producer=producer,
                    slot=PythonValueSlot.CONTEXT_CREATION_INPUT,
                    created_at=occurred_at,
                ),
                principal_id=principal_id,
                capabilities=tuple(sorted(call.call.capabilities)),
                source_plane=call.call.source_plane.value,
                idempotency_key=call.idempotency_key,
                created_at=occurred_at,
            ),
            initial_responsible=workspace_responsible(
                personal, context_id, model_id=spec.model_id
            ),
            parent_endpoint=parent_endpoint,
            initial_declarations=ContextDeclarations(
                settings=ExecutionSettings(
                    default_model_id=spec.model_id,
                    user_timezone=spec.user_timezone,
                    sandbox=spec.sandbox,
                    approval=spec.approval,
                    interaction_mode=spec.interaction_mode,
                ),
            ),
            workspace_folder=folder,
        )
        return intent

    async def _provision_parent_held(
        self, directory: ContextDirectory, intent: ContextProvisioningIntent
    ) -> None:
        """Finish a Task's own workspace before the Task beneath it."""

        if intent.layer is AgentRole.PERSONAL or intent.parent_context_id is None:
            return
        parent = directory.entry(intent.parent_context_id)
        if parent is not None and parent.phase is ContextProvisioningPhase.INTENT:
            await self.provisioning.create_held(parent.intent)

    async def _deliver_to_personal(
        self, call: MutationCallContext, request: ContextCreateRequest
    ) -> Result[ContextCreated, BoundaryError]:
        """Send the Task to Personal the way the Dashboard does: one message."""

        self.reads.authorize_operator_call(call.call)
        async with self.coordinator.hold():
            directory = await self.reads.directory(call.call)
            personal_id = directory.personal_context_id
            if personal_id is None:
                raise ContextCommandRefused("Personal Context has not been provisioned")
            await self.reads.snapshot(call.call, personal_id)
            await self.configurations.require_context_access_held(personal_id)
            channel_id = operator_channel_id(personal_id)
            command_id = derive_ingress_command_id(call.idempotency_key, POST_MESSAGE)
            message_id = derive_message_id(command_id, 0)
            await self.commands.submit_held(
                personal_id,
                Command(
                    command_id=command_id,
                    name=POST_MESSAGE,
                    data=PostCommunicationMessage(
                        channel_id=channel_id,
                        sender_endpoint_id=dashboard_endpoint_id(personal_id),
                        content=TextMessageContent(
                            kind=MessageContentKind.TEXT, text=request.goal
                        ),
                        attachments=(),
                        message_id=message_id,
                        occurred_at=self.clock(),
                        reply_to=None,
                        origin=None,
                    ),
                ),
                deadline=self.deadline(),
            )
            positioned = await self.contexts.get_message(personal_id, message_id)
        if positioned is None:
            raise ValueError("The Task sent to Personal is not in its Channel")
        return Success(
            ContextCreated(
                context_id=personal_id,
                channel_id=channel_id,
                message_cursor=encode_message_log_cursor(
                    positioned[0], context_id=personal_id, channel_id=channel_id
                ),
            )
        )

    async def _finish(
        self,
        call: MutationCallContext,
        intent: ContextProvisioningIntent,
        request: ContextCreateRequest,
    ) -> Result[ContextCreated, BoundaryError]:
        async with self.coordinator.hold():
            state = await self.reads.snapshot(call.call, intent.context_id)
            if state.record.creation_message_id is not None:
                return Success(await self._created(state))
        preparation = intent.creation_preparation
        if preparation is None:
            raise ValueError("Public Context has no retained creation preparation")
        prepared = await self.bootstrap.prepare(
            call, request, intent.context_id, im_profile=await self._profile(intent)
        )
        if isinstance(prepared, Failure):
            return Failure(prepared.failure())
        async with self.coordinator.hold():
            state = await self.reads.snapshot(call.call, intent.context_id)
            if state.record.creation_message_id is not None:
                return Success(await self._created(state))
            await self.configurations.require_context_access_held(intent.context_id)
            configuration = await self.configurations.configuration_for_held(state)
            for skill in prepared.unwrap():
                binding = next(
                    (
                        item.binding
                        for item in configuration.plugins
                        if item.name == skill.plugin_name
                    ),
                    None,
                )
                if binding is None or (binding.version, binding.content_digest) != (
                    skill.plugin_version,
                    skill.content_digest,
                ):
                    raise ContextCommandRefused(
                        "Initial Skill package changed before Context activation"
                    )
            occurred_at = preparation.created_at
            source = RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("context.creation.operator"),
            )
            channel_id = operator_channel_id(intent.context_id)
            history = request.spec.initial_channel_history
            if history:
                command_id = self._command(intent, "history")
                await self.commands.submit_held(
                    intent.context_id,
                    Command(
                        command_id=command_id,
                        name=IMPORT_CHANNEL_HISTORY,
                        data=ImportChannelHistory(
                            channel_id=channel_id,
                            source="public-context",
                            conversation=str(intent.operation_id),
                            messages=tuple(
                                ImportedHistoryMessage(
                                    role=ImportedSpeakerRole(item.role.value),
                                    content=item.content,
                                )
                                for item in history
                            ),
                            fact_message_ids=import_history_message_ids(
                                command_id, len(history)
                            ),
                            occurred_at=occurred_at,
                        ),
                    ),
                    deadline=self.deadline(),
                )
            for index, item in enumerate(request.spec.initial_messages):
                command_id = self._command(intent, f"message:{index}")
                await self.commands.submit_held(
                    intent.context_id,
                    Command(
                        command_id=command_id,
                        name=POST_MESSAGE,
                        data=PostCommunicationMessage(
                            channel_id=channel_id,
                            sender_endpoint_id=dashboard_endpoint_id(intent.context_id),
                            content=TextMessageContent(
                                kind=MessageContentKind.TEXT, text=item.content
                            ),
                            attachments=(),
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=occurred_at,
                            reply_to=None,
                            origin=None,
                        ),
                    ),
                    deadline=self.deadline(),
                )
            command_id = self._command(intent, "activate")
            provisioning_message_id = state.record.provisioning_message_id
            if provisioning_message_id is None:
                raise ValueError("Context activation requires its provisioning Message")
            await self.commands.submit_held(
                intent.context_id,
                Command(
                    command_id=command_id,
                    name=ACTIVATE_CONTEXT_CREATION,
                    data=ActivateContextCreation(
                        context_id=intent.context_id,
                        provisioning_message_id=provisioning_message_id,
                        initial_skills=tuple(
                            InitialRunSkill(
                                plugin_name=item.plugin_name, name=item.declaration.name
                            )
                            for item in prepared.unwrap()
                        ),
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=occurred_at,
                        source=source,
                    ),
                ),
                deadline=self.deadline(),
            )
            return Success(
                await self._created(await self.contexts.snapshot(intent.context_id))
            )

    async def reconcile(self) -> None:
        """Complete retained creation preparation before Host publication."""
        entries = self.directory().entries
        for entry in entries:
            preparation = entry.intent.creation_preparation
            if preparation is None or entry.phase in {
                ContextProvisioningPhase.DELETING,
                ContextProvisioningPhase.DELETED,
            }:
                continue
            recovered = MutationCallContext(
                call=BoundaryCallContext(
                    request_id=RequestId("context-creation-recovery"),
                    principal_id=preparation.principal_id,
                    capabilities=frozenset(preparation.capabilities),
                    source_plane=BoundarySourcePlane(preparation.source_plane),
                    trace_context=BoundaryTraceContext(),
                ),
                idempotency_key=preparation.idempotency_key,
            )
            try:
                async with self.coordinator.hold():
                    await self._provision_parent_held(self.directory(), entry.intent)
                    await self.provisioning.create_held(entry.intent)
                    # Whether creation completed is current state: start loads
                    # no Context's history to answer it.
                    state = await self.reads.current(
                        recovered.call, entry.intent.context_id
                    )
                    if state.record.creation_message_id is not None:
                        continue
            except ContextRuntimeUnavailableError:
                logger.warning(
                    "[context-creation] Context owner remains unavailable; context_id={context_id}",
                    context_id=entry.intent.context_id,
                )
                continue

            request = ContextCreateRequest(
                goal=entry.intent.goal,
                spec=ContextCreateSpec.model_validate(
                    self._input(entry.intent).declarations, from_attributes=True
                ),
            )
            result = await boundary_result_passthrough(
                partial(self._finish, recovered, entry.intent, request)
            )
            if isinstance(result, Failure):
                logger.warning(
                    "[context-creation] preparation remains unavailable; context_id={context_id} failure={failure}",
                    context_id=entry.intent.context_id,
                    failure=result.failure().kind,
                )

    @staticmethod
    def _profile_binding(intent: ContextProvisioningIntent) -> SecretBindingKey:
        return SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.INSTANCE,
            owner_id=str(LOCAL_INSTANCE_ID),
            name=f"context-creation-profile:{intent.context_id}",
        )

    async def _profile(
        self, intent: ContextProvisioningIntent
    ) -> ContextCreationIMProfile | None:
        preparation = intent.creation_preparation
        if preparation is None or preparation.profile is None:
            return None
        binding = self._profile_binding(intent)
        if binding.name != preparation.profile.secret_name:
            raise ValueError("Context profile reference names another creation")
        plaintext = await to_thread.run_sync(
            self.secrets.resolve, binding, preparation.profile.revision
        )
        if plaintext is None:
            raise ValueError("Prepared Context profile is unavailable")
        return ContextCreationIMProfile.model_validate_json(plaintext)

    def _input(self, intent: ContextProvisioningIntent) -> ContextCreationInput:
        preparation = intent.creation_preparation
        if preparation is None:
            raise ValueError("Context has no retained operator preparation")
        text = FilesystemPythonValueRepository(
            context_store_root(self.instance_root, intent.context_id)
        ).read_text(preparation.input)
        return ContextCreationInput.model_validate_json(text)

    @staticmethod
    def _command(intent: ContextProvisioningIntent, label: str) -> CommandId:
        return CommandId(
            derive_intent_digest(
                "context.creation.operator", str(intent.operation_id), label
            )
        )

    async def _created(self, state: ContextState) -> ContextCreated:
        context_id = state.record.context_id
        message_id = state.record.creation_message_id
        if message_id is None:
            raise ValueError("Context creation receipt requires its activation Message")
        positioned = await self.contexts.get_message(context_id, message_id)
        if positioned is None:
            raise ValueError("Context creation activation Message is unavailable")
        channel_id = operator_channel_id(context_id)
        return ContextCreated(
            context_id=context_id,
            channel_id=channel_id,
            message_cursor=encode_message_log_cursor(
                positioned[0], context_id=context_id, channel_id=channel_id
            ),
        )
