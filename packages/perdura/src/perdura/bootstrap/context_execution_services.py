"""Compose Context syscalls from the Host's existing actor and admission authorities."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.security import SecretResolverPort
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_agent_deliveries import ContextAgentDeliveries
from perdura.app.context_agent_lifecycle import ContextAgentLifecycle
from perdura.app.context_agent_messages import ContextAgentMessages
from perdura.app.context_agent_plugins import ContextAgentPlugins
from perdura.app.context_agent_reads import ContextAgentReads
from perdura.app.context_agent_run_control import ContextAgentRunControl
from perdura.app.context_agent_secrets import ContextAgentSecrets
from perdura.app.context_agent_settings import ContextAgentSettings
from perdura.app.context_agent_workspaces import (
    ContextAgentWorkspaces,
    WorkspaceDeletionPort,
)
from perdura.app.context_capabilities import ContextCapabilitiesQuery
from perdura.app.context_command_admission import ContextCommandAdmission
from perdura.app.context_export_reads import ContextExportReads
from perdura.app.context_host_operations import ContextHostOperations
from perdura.app.context_plugin_use_cases import ContextPluginUseCases
from perdura.app.context_provisioning import ContextProvisioningService
from perdura.app.context_reference_delivery import ContextReferenceDelivery
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.context_step_admission import ContextStepAdmission
from perdura.app.personal_instance_administration import (
    InstanceAdministrationRuntime,
    PersonalInstanceAdministration,
)
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_host.context_secrets import (
    ConfiguredContextSecretResolvers,
    SameRunSecretWrites,
)
from perdura.app.secret_operations import SecretOperationPort
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.workspace_folder import WorkspaceFolderPolicy
from perdura.infra.runtime.context_agent_creation import ContextAgentCreation
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.infra.runtime.context_files import LocalContextFileRuntime
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.infra.runtime.context_reference_inputs import ContextReferenceInputs
from perdura.infra.runtime.context_resources import ContextResourceServices
from perdura.infra.runtime.context_run_filesystem import ContextRunFilesystem
from perdura.infra.runtime.context_submission_files import (
    ContextSubmissionFileAccess,
    NativePublicationFileSource,
)
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.context_workspace import CurrentRunFilesystem
from perdura.infra.runtime.email_certificate_authority import EmailCertificateAuthority
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimes
from perdura.infra.runtime.execution.sandbox_launch import RunSandboxProfileResolver
from perdura.infra.runtime.file_watch_authority import FileWatchAuthority
from perdura.infra.runtime.sandbox.held_filesystem_view import NativeFilesystemViews
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.config import ResidencyConfig
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import OccurredAt, RunId


class WorkspaceDeletionSlot:
    """The deletion authority, composed after the Context syscalls that use it.

    Context lifecycle services compose the deletion once owners exist; they
    bind it here before any Run can call a Context operation.
    """

    def __init__(self) -> None:
        self._port: WorkspaceDeletionPort | None = None

    def bind(self, port: WorkspaceDeletionPort) -> None:
        if self._port is not None:
            raise RuntimeError("Workspace deletion is bound once")
        self._port = port

    def __call__(self) -> WorkspaceDeletionPort:
        if self._port is None:
            raise RuntimeError("Workspace deletion is not composed yet")
        return self._port


@dataclass(frozen=True)
class ContextExecutionAuthorities:
    access: LocalContextExecutionAccess
    operator: LocalContextFileRuntime
    reads: LocalOperatorContextReads
    commands: ContextCommandAdmission
    resources: ContextResourceServices
    provisioning: ContextProvisioningService
    exports: ContextExportReads
    operations: ContextHostOperations
    creation: ContextAgentCreation
    submission_files: ContextSubmissionFileAccess
    filesystem_views: NativeFilesystemViews
    file_sources: FileWatchAuthority
    email_certificates: EmailCertificateAuthority
    filesystems: CurrentRunFilesystem
    filesystem: ContextRunFilesystem
    references: ContextReferenceDelivery
    step_admission: ContextStepAdmission
    workspace_deletion: WorkspaceDeletionSlot


def compose_context_execution_authorities(
    *,
    instance_root: Path,
    instance: Callable[[], InstanceState],
    contexts: ContextSupervisor,
    commands: ContextCommandAdmission,
    configurations: ContextRuntimeQueries,
    coordinator: ContextAdmissionCoordinator,
    access: LocalContextExecutionAccess,
    operator: LocalContextFileRuntime,
    reads: LocalOperatorContextReads,
    provisioning: ContextProvisioningService,
    resources: ContextResourceServices,
    exports: ContextExportReads,
    plugins: ContextPluginUseCases,
    instance_plugins: PluginUseCases,
    instance_runtime: InstanceAdministrationRuntime,
    backend_changed: Callable[[], None],
    settings: SettingsUseCases,
    secret_backend: SecretOperationPort,
    dashboard_url: str,
    memory: MemoryRuntimes,
    profile: RunSandboxProfileResolver,
    residency: ResidencyConfig,
    folders: WorkspaceFolderPolicy,
    clock: Callable[[], OccurredAt],
    deadline: Callable[[], LocalDeadline],
    approval_grants: HostApprovalGrants,
) -> ContextExecutionAuthorities:
    filesystems = CurrentRunFilesystem(
        contexts=contexts,
        configurations=configurations,
        coordinator=coordinator,
        directories=contexts.directories,
    )
    filesystem_views = NativeFilesystemViews()
    file_sources = FileWatchAuthority(
        contexts,
        configurations,
        coordinator,
        filesystems,
        contexts.directories,
        instance,
        filesystem_views,
        profile,
        approval_grants,
    )
    files = ContextSubmissionFileAccess(
        access=access,
        coordinator=coordinator,
        source=NativePublicationFileSource(
            access,
            coordinator,
            configurations,
            filesystems,
            filesystem_views,
            clock,
        ),
    )
    agent_lifecycle = ContextAgentLifecycle(
        access=access,
        coordinator=coordinator,
        directory=lambda: instance().contexts,
        clock=clock,
        subscribe=contexts.subscribe,
    )
    workspace_deletion = WorkspaceDeletionSlot()
    creation = ContextAgentCreation(
        access=access,
        configurations=configurations,
        coordinator=coordinator,
        provisioning=provisioning,
        directory=lambda: instance().contexts,
        folders=folders,
        models=lambda: tuple(
            str(model.model_id) for model in instance().settings.models
        ),
    )

    async def execution_secrets(
        state: ContextState, run_id: RunId | None
    ) -> SecretResolverPort:
        configuration = (
            await configurations.read_configuration(state)
            if run_id is None
            else state.run(run_id).configuration
        )
        return ConfiguredContextSecretResolvers(
            configuration,
            secret_backend,
            SameRunSecretWrites(contexts.resident_state, secret_backend),
        )(context_id=state.record.context_id, run_id=run_id)

    operations = ContextHostOperations(
        instance=PersonalInstanceAdministration(
            runtime=instance_runtime,
            settings=settings,
            plugins=instance_plugins,
            directory=lambda: instance().contexts,
            backend_changed=backend_changed,
        ),
        workspaces=ContextAgentWorkspaces(
            access=access,
            coordinator=coordinator,
            directory=lambda: instance().contexts,
            clock=clock,
            senders=agent_lifecycle.sender,
            deletion=workspace_deletion,
        ),
        execution_secrets=execution_secrets,
        messages=ContextAgentMessages(
            access=access,
            coordinator=coordinator,
            files=files,
            resources=resources,
            clock=clock,
            senders=agent_lifecycle.sender,
        ),
        deliveries=ContextAgentDeliveries(
            access=access,
            coordinator=coordinator,
            resources=resources,
        ),
        access=access,
        coordinator=coordinator,
        runs=creation,
        reads=ContextAgentReads(
            access=access,
            messages=contexts,
            coordinator=coordinator,
            directory=lambda: instance().contexts,
        ),
        settings=ContextAgentSettings(
            access=access,
            configurations=configurations,
            coordinator=coordinator,
            instance=instance,
            clock=clock,
        ),
        secrets=ContextAgentSecrets(
            access=access,
            configurations=configurations,
            coordinator=coordinator,
            settings=settings,
            clock=clock,
        ),
        plugins=ContextAgentPlugins(
            access=access,
            coordinator=coordinator,
            plugins=plugins,
            messages=contexts,
        ),
        capabilities=ContextCapabilitiesQuery(
            configurations, dashboard_url=dashboard_url
        ),
        run_control=ContextAgentRunControl(
            access=access,
            coordinator=coordinator,
            clock=clock,
        ),
        lifecycle=agent_lifecycle,
    )
    references = ContextReferenceDelivery(
        exports=exports, inputs=ContextReferenceInputs(instance_root)
    )
    return ContextExecutionAuthorities(
        access=access,
        operator=operator,
        reads=reads,
        commands=commands,
        resources=resources,
        provisioning=provisioning,
        exports=exports,
        operations=operations,
        creation=creation,
        submission_files=files,
        filesystem_views=filesystem_views,
        file_sources=file_sources,
        email_certificates=EmailCertificateAuthority(
            contexts,
            configurations,
            coordinator,
            filesystems,
            contexts.directories,
            profile,
        ),
        filesystems=filesystems,
        filesystem=ContextRunFilesystem(memory, filesystems, coordinator),
        references=references,
        step_admission=ContextStepAdmission(
            contexts=contexts,
            commands=commands,
            coordinator=coordinator,
            configurations=configurations,
            references=references,
            deadline=deadline,
        ),
        workspace_deletion=workspace_deletion,
    )
