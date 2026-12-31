"""Provision an operator Context before activating its first actionable input."""

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from json import dumps
from pathlib import Path
from weakref import WeakValueDictionary

import anyio
from loguru import logger
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.context_creation import (
    ContextCreationIMProfile,
    ContextCreationInput,
    ContextCreationPreparation,
    ContextCreationProfileReference,
)
from perdura.abi.execution.context_operations import ContextCreateOptions
from perdura.abi.execution.deadline import LocalDeadline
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
    boundary_result_passthrough,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_command_admission import ContextCommandAdmission
from perdura.app.context_creation import (
    ContextCreationOrigin,
    context_creation_intent,
)
from perdura.app.context_provisioning import (
    ContextProvisioningService,
    context_provisioning_command_id,
)
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretBindingOwnerKind,
    SecretOperationPort,
)
from perdura.app.secret_reads import off_the_event_loop
from perdura.app.secret_writes import SecretValues, write_secrets
from perdura.app.startup_recovery import StartupRecovery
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
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.history_import_commands import (
    IMPORT_CHANNEL_HISTORY,
    ImportChannelHistory,
    ImportedHistoryMessage,
    import_history_message_ids,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    new_post,
)
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
)
from perdura.kernel.communication.pending_requests import responsible_endpoint
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.creation import (
    ACTIVATE_CONTEXT_CREATION,
    ActivateContextCreation,
)
from perdura.kernel.context.initial_skill import InitialRunSkill
from perdura.kernel.context.now import ContextNow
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
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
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
    SecretRevision,
)
from returns.result import Failure, Result, Success


def creation_profile_binding(intent: ContextProvisioningIntent) -> SecretBindingKey:
    """Address the profile a Context's creation intent retains by revision."""
    return SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.INSTANCE,
        owner_id=str(LOCAL_INSTANCE_ID),
        name=f"context-creation-profile:{intent.context_id}",
    )


def _require_each_skill_once(names: tuple[str, ...]) -> None:
    repeated = sorted(name for name, count in Counter(names).items() if count > 1)
    if repeated:
        raise ValueError(
            f"skill_eager_activation names a Skill more than once: "
            f"{', '.join(repeated)}. Name each Skill once."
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
    _activations: WeakValueDictionary[ContextId, anyio.Lock] = field(
        default_factory=WeakValueDictionary, init=False, compare=False, repr=False
    )

    async def create(
        self,
        call: MutationCallContext,
        request: ContextCreateRequest,
        *,
        im_profile: ContextCreationIMProfile | None = None,
    ) -> Result[ContextCreated, BoundaryError]:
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

            async def attempt(
                values: SecretValues,
            ) -> Result[ContextProvisioningIntent, BoundaryError]:
                named: dict[SecretBindingKey, SecretRevision] = {}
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
                else:
                    _require_each_skill_once(request.spec.skill_eager_activation)
                    admitted = self.folders.admit_requested(request.spec.folder)
                    if isinstance(admitted, Failure):
                        return Failure(admitted.failure())
                    folder = admitted.unwrap()
                    personal_id = directory.personal_context_id
                    if personal_id is None:
                        raise ContextCommandRefused(
                            "Personal Context has not been provisioned"
                        )
                    responsible = await self.reads.read(
                        call.call, personal_id, responsible_endpoint
                    )
                    if request.spec.layer is AgentRole.CHILD:
                        workspace_key = derive_intent_digest(
                            "public.context.worker.workspace", identity
                        )
                        workspace_id = directory.mint_context_id(
                            workspace_key, (None, None, OperationId(workspace_key))
                        )
                        workspace = context_creation_intent(
                            ContextCreateOptions(
                                folder=folder, model_id=request.spec.model_id
                            ),
                            role=AgentRole.WORKSPACE,
                            context_id=workspace_id,
                            parent=responsible,
                            origin=ContextCreationOrigin(
                                operation_id=OperationId(workspace_key),
                                source_request_digest=request_digest,
                            ),
                        )
                        await self.provisioning.create_held(workspace)
                        responsible = workspace.initial_responsible
                        folder = None
                    intent = self._intent(
                        call,
                        request,
                        context_id=context_id,
                        identity=identity,
                        request_digest=request_digest,
                        principal_id=principal_id,
                        parent=responsible,
                        folder=folder,
                    )
                if retained is None and im_profile is not None:
                    command_id = context_provisioning_command_id(intent)
                    binding = creation_profile_binding(intent)
                    (revision,) = values.stored(
                        command_id, (binding, im_profile.model_dump_json())
                    )
                    # The intent committed below names it.
                    named[binding] = revision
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
                values.committed(named)
                return Success(intent)

            created = await write_secrets(self.secrets, self.coordinator.hold, attempt)
            if isinstance(created, Failure):
                return Failure(created.failure())
            return await self._finish(call, created.unwrap(), request)

        return await boundary_result_passthrough(operation)

    def _intent(
        self,
        call: MutationCallContext,
        request: ContextCreateRequest,
        *,
        context_id: ContextId,
        identity: str,
        request_digest: str,
        principal_id: PrincipalId,
        parent: ContextEndpointDescriptor,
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
        model_id = spec.model_id if spec.layer is AgentRole.WORKSPACE else None
        return context_creation_intent(
            ContextCreateOptions(
                instructions=request.instructions,
                folder=folder,
                model_id=model_id,
            ),
            role=spec.layer,
            context_id=context_id,
            parent=parent,
            origin=ContextCreationOrigin(
                operation_id=OperationId(identity),
                source_request_digest=request_digest,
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
            ),
            title=spec.name,
            settings=ExecutionSettings(
                default_model_id=model_id,
                user_timezone=spec.user_timezone,
                sandbox=spec.sandbox,
                approval=spec.approval,
                interaction_mode=spec.interaction_mode,
            ),
        )

    async def _finish(
        self,
        call: MutationCallContext,
        intent: ContextProvisioningIntent,
        request: ContextCreateRequest,
    ) -> Result[ContextCreated, BoundaryError]:
        # A retry of the original request can arrive during startup recovery.
        # Only this creation waits, never the Instance admission it will need.
        async with self._activations.setdefault(intent.context_id, anyio.Lock()):
            return await self._finish_serialized(call, intent, request)

    async def _finish_serialized(
        self,
        call: MutationCallContext,
        intent: ContextProvisioningIntent,
        request: ContextCreateRequest,
    ) -> Result[ContextCreated, BoundaryError]:
        async with self.coordinator.hold():
            state = await self.reads.now(call.call, intent.context_id)
            if state.record.creation_message_id is not None:
                return Success(await self._created(state))
        preparation = intent.creation_preparation
        if preparation is None:
            raise ValueError("Public Context has no retained creation preparation")
        profile = await self._profile(intent)
        if profile is not None:
            async with self.coordinator.hold():
                await self.configurations.require_context_access_held(intent.context_id)
        prepared = await self.bootstrap.prepare(
            call, request, intent.context_id, im_profile=profile
        )
        if isinstance(prepared, Failure):
            return Failure(prepared.failure())
        async with self.coordinator.hold():
            state = await self.reads.now(call.call, intent.context_id)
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
                        data=new_post(
                            derive_message_id(command_id, 0),
                            channel_id=channel_id,
                            sender=dashboard_endpoint_id(intent.context_id),
                            says=item.content,
                            at=occurred_at,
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
                await self._created(await self.contexts.now(intent.context_id))
            )

    async def reconcile(self, startup: StartupRecovery | None = None) -> None:
        """Resume retained preparations, each under its own activation gate."""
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
                    await self.provisioning.create_held(entry.intent)
                    # Whether creation completed is committed metadata: start
                    # opens no Context to answer it.
                    created = await self.contexts.now(entry.intent.context_id)
                    if created.record.creation_message_id is not None:
                        continue
            except ContextRuntimeUnavailableError:
                logger.warning(
                    "[context-creation] Context owner remains unavailable; context_id={context_id}",
                    context_id=entry.intent.context_id,
                )
                continue

            request = ContextCreateRequest(
                instructions=entry.intent.instructions,
                spec=ContextCreateSpec.model_validate(
                    self._input(entry.intent).declarations, from_attributes=True
                ),
            )
            finish = partial(self._recover, recovered, entry.intent, request)
            if startup is None:
                await finish()
            else:
                await startup.start(str(entry.intent.context_id), finish)

    async def _recover(
        self,
        call: MutationCallContext,
        intent: ContextProvisioningIntent,
        request: ContextCreateRequest,
    ) -> None:
        result = await boundary_result_passthrough(
            partial(self._finish, call, intent, request)
        )
        if isinstance(result, Failure):
            logger.warning(
                "[context-creation] preparation remains unavailable; context_id={context_id} failure={failure}",
                context_id=intent.context_id,
                failure=result.failure().kind,
            )

    async def _profile(
        self, intent: ContextProvisioningIntent
    ) -> ContextCreationIMProfile | None:
        preparation = intent.creation_preparation
        if preparation is None or preparation.profile is None:
            return None
        binding = creation_profile_binding(intent)
        if binding.name != preparation.profile.secret_name:
            raise ValueError("Context profile reference names another creation")
        plaintext = await off_the_event_loop(
            partial(self.secrets.resolve, binding, preparation.profile.revision)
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

    async def _created(self, state: ContextNow) -> ContextCreated:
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
