"""Create a Context function through recoverable provisioning and value admission."""

from collections.abc import Callable, Collection
from pathlib import Path

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextCreateAdmission,
    ContextCreateReceipt,
    ContextHostOperation,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.permission import PermissionConfiguration
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_provisioning import ContextProvisioningService
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.context_use_cases import workspace_responsible
from perdura.app.work_result_files import AgentSubmissionFiles
from perdura.app.workspace_folder import WorkspaceFolderPolicy
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.infra.runtime.context_resources import ContextResourceServices
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.context.goal import ContextGoalCreator, ContextGoalSignature
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.resource_access import parent_context_control_grant
from perdura.kernel.context.workspace_grants import inherited_workspace_grants
from perdura.kernel.execution.python_value import (
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningIntent,
)
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.idempotency import IdempotencyKey
from pydantic import TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)


class ContextAgentCreation:
    def __init__(
        self,
        *,
        access: LocalContextExecutionAccess,
        configurations: ContextRuntimeQueries,
        coordinator: ContextAdmissionCoordinator,
        provisioning: ContextProvisioningService,
        directory: Callable[[], ContextDirectory],
        resources: ContextResourceServices,
        files: AgentSubmissionFiles,
        instance_root: Path,
        folders: WorkspaceFolderPolicy,
        models: Callable[[], Collection[str]],
    ) -> None:
        self._access = access
        self._configurations = configurations
        self._coordinator = coordinator
        self._provisioning = provisioning
        self._directory = directory
        self._resources = resources
        self._files = files
        self._instance_root = instance_root
        self._folders = folders
        self._models = models

    def admit_options(
        self, requested: ContextCreateAdmission, operation: ContextHostOperation
    ) -> str | None:
        """Admit the folder and model before anything is asked or provisioned.

        The folder is admitted by the one folder rule every creation plane
        uses and recorded resolved; a model must be configured.
        """

        if operation is not ContextHostOperation.OPEN and (
            requested.folder is not None or requested.model_id is not None
        ):
            raise ValueError("Only workspace.open takes a folder or a model")
        if requested.model_id is not None:
            configured = sorted(self._models())
            if requested.model_id not in configured:
                raise ValueError(
                    f"Unknown model {requested.model_id!r}; configured models: "
                    + (", ".join(configured) or "none")
                )
        if requested.folder is None:
            return None
        return str(self._folders.admit(requested.folder))

    async def __call__(
        self,
        caller: ContextCaller,
        requested: ContextCreateAdmission,
        operation: ContextHostOperation,
        *,
        folder: str | None = None,
    ) -> ContextCreateReceipt:
        async with self._coordinator.hold():
            source = await self._access.validate_call(
                caller,
                operation,
                _JSON_OBJECT.validate_python(requested.model_dump(mode="json")),
            )
            context_id = self._directory().mint_context_id(
                derive_intent_digest(
                    operation.value, str(caller.context_id), str(caller.operation_id)
                ),
                (caller.context_id, caller.run_id, caller.operation_id),
            )
            retained = next(
                (
                    entry
                    for entry in self._directory().entries
                    if entry.intent.source_operation_identity
                    == (caller.context_id, caller.run_id, caller.operation_id)
                ),
                None,
            )
            if retained is not None:
                await self._provisioning.create_held(retained.intent)
                return ContextCreateReceipt(
                    context_id=retained.intent.context_id,
                    operation_id=caller.operation_id,
                )
            source_values = FilesystemPythonValueRepository(
                context_store_root(self._instance_root, caller.context_id)
            )
            configuration = await self._configurations.configuration_for_held(source)
            endpoint_id = source.record.responsible_endpoint_id
            if endpoint_id is None:
                raise ValueError("Context creation requires its responsible endpoint")
            descriptor = source.communication.endpoint(endpoint_id).endpoint.descriptor
            if not isinstance(descriptor, ContextEndpointDescriptor):
                raise ValueError(
                    "Parent responsible endpoint is not a Context endpoint"
                )
            if self.admit_options(requested, operation) != folder:
                raise ValueError(
                    "The approved folder changed before the workspace opened"
                )
            if not (
                requested.model_id
                or descriptor.driver.model_id
                or configuration.settings.default_model_id
            ):
                raise ValueError("Context creation requires an effective model")
            await self._configurations.prepare_configuration(configuration)
            if any(
                not path.strip() or not Path(path).is_absolute()
                for path in requested.files
            ):
                raise ValueError("Context inputs require absolute capability paths")
            if len(set(requested.files)) != len(requested.files):
                raise ValueError("Context inputs require unique paths")
            input_content = tuple(
                [await self._files.read_held(caller, path) for path in requested.files]
            )
            values = FilesystemPythonValueRepository(
                context_store_root(self._instance_root, context_id)
            )
            producer = PythonValueProducer(
                kind=PythonValueProducerKind.CONTEXT,
                producer_id=PythonValueProducerId(str(context_id)),
            )
            occurred_at = source.operations.require(caller.operation_id).requested_at
            arguments = values.copy_from(
                source_values,
                requested.arguments_ref,
                producer=producer,
                slot=PythonValueSlot.CONTEXT_ARGUMENTS,
                created_at=occurred_at,
            )
            returns = (
                None
                if requested.return_contract_ref is None
                else values.copy_from(
                    source_values,
                    requested.return_contract_ref,
                    producer=producer,
                    slot=PythonValueSlot.CONTEXT_RETURN_CONTRACT,
                    created_at=occurred_at,
                )
            )
            inputs = tuple(
                self._resources.prepare(
                    context_id,
                    idempotency_key=IdempotencyKey(
                        derive_intent_digest(
                            "agents.create.input", str(caller.operation_id), str(index)
                        )
                    ),
                    data=content.content,
                    media_type=content.media_type,
                )
                for index, content in enumerate(input_content)
            )
            signature = ContextGoalSignature(
                arguments=arguments,
                arguments_excerpt=requested.arguments_excerpt,
                return_contract=returns,
                return_contract_excerpt=requested.return_contract_excerpt
                if returns is not None
                else None,
                inputs=tuple(item.resource_id for item in inputs),
                creator=ContextGoalCreator(
                    context_id=caller.context_id,
                    execution_id=caller.run_id,
                    operation_id=caller.operation_id,
                ),
            )
            # A child Agent starts with its parent's workspace grants as they
            # stand now; a workspace starts with none.
            inherited, inherited_rules = (
                ((), ())
                if operation is ContextHostOperation.OPEN
                else inherited_workspace_grants(source, context_id)
            )
            await self._provisioning.create_held(
                ContextProvisioningIntent(
                    context_id=context_id,
                    parent_context_id=caller.context_id,
                    layer=AgentRole.WORKSPACE
                    if operation is ContextHostOperation.OPEN
                    else AgentRole.CHILD,
                    operation_id=caller.operation_id,
                    source_context_id=caller.context_id,
                    source_run_id=caller.run_id,
                    goal=requested.goal,
                    goal_signature=signature,
                    initial_resources=inputs,
                    initial_responsible=workspace_responsible(
                        descriptor, context_id, model_id=requested.model_id
                    )
                    if operation is ContextHostOperation.OPEN
                    else descriptor.model_copy(update={"context_id": context_id}),
                    parent_endpoint=descriptor,
                    initial_declarations=ContextDeclarations(
                        settings=ExecutionSettings(default_model_id=requested.model_id),
                        resource_grants=(
                            parent_context_control_grant(caller.context_id),
                        ),
                        permissions=PermissionConfiguration(rules=inherited_rules),
                    ),
                    initial_workspace_grants=inherited,
                    workspace_folder=folder,
                )
            )
            return ContextCreateReceipt(
                context_id=context_id, operation_id=caller.operation_id
            )
