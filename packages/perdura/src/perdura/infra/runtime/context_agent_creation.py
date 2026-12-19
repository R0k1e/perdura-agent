"""The Agent entries of Context creation: `workspace.open` and `agents.create`."""

from collections.abc import Callable, Collection

from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextCreateOptions,
    ContextCreateReceipt,
    ContextHostOperation,
)
from perdura.abi.json import JsonObject
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_creation import (
    ContextCreationOrigin,
    context_creation_intent,
)
from perdura.app.context_provisioning import ContextProvisioningService
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.workspace_folder import WorkspaceFolderPolicy
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.context.workspace_grants import inherited_workspace_grants
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.idempotency import derive_intent_digest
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
        folders: WorkspaceFolderPolicy,
        models: Callable[[], Collection[str]],
    ) -> None:
        self._access = access
        self._configurations = configurations
        self._coordinator = coordinator
        self._provisioning = provisioning
        self._directory = directory
        self._folders = folders
        self._models = models

    def admit_options(
        self, requested: ContextCreateOptions, operation: ContextHostOperation
    ) -> str | None:
        """Admit the folder and model before anything is asked or provisioned.

        The folder is admitted by the one folder rule every creation plane
        uses and recorded resolved; a model must be configured.
        """

        if not requested.instructions.strip():
            raise ValueError("An Agent is created with its instructions")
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
        requested: ContextCreateOptions,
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
            await self._provisioning.create_held(
                context_creation_intent(
                    requested.model_copy(update={"folder": folder}),
                    role=AgentRole.WORKSPACE
                    if operation is ContextHostOperation.OPEN
                    else AgentRole.CHILD,
                    context_id=context_id,
                    parent=descriptor,
                    origin=ContextCreationOrigin(
                        operation_id=caller.operation_id,
                        source_context_id=caller.context_id,
                        source_run_id=caller.run_id,
                    ),
                    # A child Agent starts with its parent's workspace grants
                    # as they stand now, read under the creation hold.
                    inherited=((), ())
                    if operation is ContextHostOperation.OPEN
                    else inherited_workspace_grants(source, context_id),
                )
            )
            return ContextCreateReceipt(
                context_id=context_id, operation_id=caller.operation_id
            )
