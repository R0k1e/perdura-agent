"""Instance actor, log and capability resource lifetime."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from time import time
from typing import Protocol

import anyio
from anyio import to_thread
from anyio.abc import TaskStatus
from loguru import logger
from perdura.abi.execution.context import (
    ExecutionSettings,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.process_environment import HostExecutionSnapshot
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, HostSecurity
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_history import MessageHistoryPage
from perdura.app.config.host_environment_defaults import (
    discover_host_environment_defaults,
)
from perdura.app.plugin.activation import PluginRuntimeLifecycle
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.infra.persistence.instance.generation_gate import (
    InstanceStoreInspection,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_private_root,
    instance_resources_root,
)
from perdura.infra.persistence.instance.store_readiness import (
    hold_validated_instance_store,
)
from perdura.infra.persistence.message_log.projection import StoredProjection
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.actor_state_recovery import (
    recover_instance_state,
)
from perdura.infra.runtime.instance_lock import (
    InstanceLockHolder,
)
from perdura.infra.runtime.instance_root_lease import InstanceRootLease
from perdura.infra.runtime.sandbox.access_profile import confined_protected_roots
from perdura.infra.runtime.sandbox.filesystem_facts import FilesystemFacts
from perdura.infra.setup.service import SetupService
from perdura.kernel.actor.domain_command import LogAdvanceObserver
from perdura.kernel.actor.instance import InstanceActor
from perdura.kernel.actor.ref import ActorRef
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.instance.definitions import (
    build_instance_command_definitions,
    build_instance_message_definitions,
)
from perdura.kernel.instance.settings import instance_execution_settings
from perdura.kernel.instance.settings_models import InstanceSettingField
from perdura.kernel.instance.setup import CHANGE_SETUP_PHASE_NAME, ChangeSetupPhase
from perdura.kernel.instance.webhook_delivery_state import WebhookTargetOutcomeStatus
from perdura.kernel.instance.webhooks import (
    MARK_WEBHOOK_DELIVERY_ROUTED,
    InstanceWebhookState,
    MarkWebhookDeliveryRouted,
)
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_publication import (
    StartupMessageDefinitionLoader,
)
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.resource.models import (
    ResourceScope,
    ResourceState,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
)
from perdura.primitive.object_identity import ObjectKind, new_object_id
from perdura.primitive.setup_phase import SetupPhase


@dataclass(frozen=True)
class InstanceRuntimeCapabilities:
    """Instance administration capabilities sharing the Instance actor lifetime."""

    setup: SetupService
    settings: SettingsUseCases
    plugins: PluginUseCases
    plugin_runtime_lifecycle: PluginRuntimeLifecycle


@dataclass(frozen=True)
class _GuardedInstanceCommands:
    target: ActorRef[Command, AppendReceipt]
    lease: InstanceRootLease

    async def ask(
        self,
        input_value: Command,
        *,
        deadline: LocalDeadline,
        operation_deadline: LocalDeadline | None = None,
    ) -> AppendReceipt:
        self.lease.require()
        return await self.target.ask(
            input_value, deadline=deadline, operation_deadline=operation_deadline
        )


class InstanceRuntimeCapabilityFactory[
    CapabilitiesT: InstanceRuntimeCapabilities = InstanceRuntimeCapabilities
](Protocol):
    """Open the exact live capabilities after InstanceLifecycle exists."""

    def __call__(
        self,
        runtime: InstanceLifecycle,
    ) -> AbstractAsyncContextManager[CapabilitiesT]: ...


@dataclass(frozen=True)
class OpenedInstance[
    CapabilitiesT: InstanceRuntimeCapabilities = InstanceRuntimeCapabilities
]:
    lifecycle: InstanceLifecycle
    capabilities: CapabilitiesT


@asynccontextmanager
async def _hold_instance_capabilities[CapabilitiesT: InstanceRuntimeCapabilities](
    lifecycle: InstanceLifecycle,
    factory: InstanceRuntimeCapabilityFactory[CapabilitiesT],
) -> AsyncIterator[CapabilitiesT]:
    stop = anyio.Event()

    async def invalidate() -> None:
        await lifecycle.root_lease.invalidated.wait()
        stop.set()

    async def own(*, task_status: TaskStatus[CapabilitiesT]) -> None:
        published = False
        try:
            async with factory(lifecycle) as capabilities:
                async with anyio.create_task_group() as watchers:
                    watchers.start_soon(invalidate)
                    task_status.started(capabilities)
                    published = True
                    try:
                        await stop.wait()
                    finally:
                        watchers.cancel_scope.cancel()
        except Exception:
            if not published or lifecycle.root_lease.available():
                raise
            logger.exception("[instance_root] invalidated runtime release failed")
        finally:
            lifecycle.root_lease.released.set()

    async with anyio.create_task_group() as owners:
        capabilities = await owners.start(own)
        try:
            yield capabilities
        finally:
            stop.set()
            with anyio.CancelScope(shield=True):
                await lifecycle.root_lease.released.wait()


class _InstanceResourceAccess:
    def __init__(self, lifecycle: InstanceLifecycle) -> None:
        self._lifecycle = lifecycle

    def snapshot(self) -> ResourceState:
        return self._lifecycle.state.resources

    def writable(self) -> bool:
        return True

    async def submit(self, command: Command) -> AppendReceipt:
        return await self._lifecycle.submit_instance(command)


class InstanceLifecycle:
    """Own only Instance administration and its canonical command authority."""

    def __init__(
        self,
        *,
        actor: InstanceActor,
        message_log: SQLiteMessageLog,
        inspection: InstanceStoreInspection,
        instance_root: Path,
        runtime_operation_timeout_seconds: float,
        sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE,
        approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
        network: bool = True,
        host_environment: HostExecutionSnapshot | None = None,
        root_lease: InstanceRootLease | None = None,
    ) -> None:
        self._actor = actor
        self._message_log = message_log
        self._inspection = inspection
        self._instance_root = instance_root.resolve()
        self._runtime_operation_timeout_seconds = runtime_operation_timeout_seconds
        self._sandbox = sandbox
        self._approval = approval
        self._network = network
        self._host_environment = host_environment
        self.root_lease = root_lease or InstanceRootLease(self._instance_root)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.root_lease.require()
        return await self._actor.ref.ask(command, deadline=self.new_deadline())

    @property
    def state(self) -> InstanceState:
        self.root_lease.require()
        return self._actor.state

    @property
    def control_plane_fault(self) -> BaseException | None:
        """The unrecoverable error that faulted the instance control plane.

        ``None`` while healthy. Diagnostic-only: a plain read of ``state``
        cannot distinguish a faulted InstanceActor from a healthy one with no
        committed state yet, so a health source that must tell them apart
        reads this instead.
        """

        return self.root_lease.failure or self._actor.fault_cause

    @property
    def command_ref(self) -> ActorRef[Command, AppendReceipt]:
        return _GuardedInstanceCommands(self._actor.ref, self.root_lease)

    @property
    def inspection(self) -> InstanceStoreInspection:
        return self._inspection

    def command_time(self) -> OccurredAt:
        """Allocate the explicit timestamp carried by one boundary Command."""

        return OccurredAt(time())

    async def read_run_projection(
        self, context_id: ContextId, run_id: RunId
    ) -> StoredProjection | None:
        self.root_lease.require()
        return await self._message_log.read_run_projection(context_id, run_id)

    async def write_run_projection(
        self, entry: StoredProjection, run_ids: tuple[RunId, ...]
    ) -> None:
        self.root_lease.require()
        await self._message_log.write_run_projection(entry, run_ids)

    async def read_instance_command_receipt(
        self,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None:
        """Read the Instance Actor's commit evidence for one Command."""

        self.root_lease.require()
        return await self._message_log.read_command_receipt(command_id)

    async def read_instance_message(self, message_id: MessageId) -> Message | None:
        """Read one committed Instance Message by its identity."""

        self.root_lease.require()
        positioned = await self._message_log.get(message_id)
        return None if positioned is None else positioned[2]

    async def read_instance_history(
        self, *, after: LogPosition, limit: int
    ) -> MessageHistoryPage:
        self.root_lease.require()
        return await self._message_log.read_history(after=after, limit=limit)

    def default_model_id(self) -> str:
        """Read the sole instance-level default model selection authority."""

        return self.state.settings.default_model_id

    @property
    def configured_sandbox(self) -> SandboxMode:
        """The config.yml sandbox default, used when the instance has not stated one."""

        return self._sandbox

    @property
    def configured_approval(self) -> ApprovalPolicy:
        """The config.yml approval default, used when the instance has not stated one."""

        return self._approval

    @property
    def configured_network(self) -> bool:
        """The config.yml network default, used when the instance has not stated one."""

        return self._network

    def host_security(self) -> HostSecurity:
        """The effective sandbox pair, grants and private root for this Host."""

        settings = self.state.settings
        explicit = set(settings.explicit_fields)
        return HostSecurity(
            sandbox=(
                settings.sandbox
                if InstanceSettingField.SANDBOX in explicit
                else self._sandbox
            ),
            approval=(
                settings.approval
                if InstanceSettingField.APPROVAL in explicit
                else self._approval
            ),
            network=(
                settings.network
                if InstanceSettingField.NETWORK in explicit
                else self._network
            ),
            always_allow=settings.always_allow,
            instance_private_root=str(instance_private_root(self._instance_root)),
            protected_read_roots=confined_protected_roots(
                self._host_environment,
                FilesystemFacts(),
                instance_private_root=str(instance_private_root(self._instance_root)),
            ),
            migration_notice=settings.security_migration_notice,
        )

    def instance_execution_settings(self) -> ExecutionSettings:
        """Project the current Instance execution authority for one consumer."""

        return instance_execution_settings(
            self.state.settings,
            code_program_timeout_seconds=self._runtime_operation_timeout_seconds,
            sandbox=self._sandbox,
            approval=self._approval,
            network=self._network,
        )

    @property
    def webhook_state(self) -> InstanceWebhookState:
        """Expose the canonical Instance webhook target projection to observers."""

        return self.state.webhooks

    def new_deadline(self) -> LocalDeadline:
        return create_local_deadline(self._runtime_operation_timeout_seconds)

    async def mark_webhook_delivery_routed(
        self,
        *,
        received_message_id: MessageId,
        effect_count: int,
        occurred_at: OccurredAt,
    ) -> None:
        # `effect_count` as passed in is the caller's own local dispatch count
        # (`CommittedWebhookIngressSaga.execute`, computed against live,
        # mutable endpoint configuration at call time) -- not something the
        # derived `command_id` below (keyed only on `received_message_id`)
        # covers. It is ignored here in favor of a value that is a function of
        # what `received_message_id` already names: the target outcomes this
        # same delivery has durably committed so far.
        del effect_count
        record = next(
            (
                item
                for item in self.state.webhooks.deliveries
                if item.received_message_id == received_message_id
            ),
            None,
        )
        if record is None:
            raise ValueError(
                "InstanceLifecycle.mark_webhook_delivery_routed: webhook routing "
                f"requires an existing delivery; "
                f"received_message_id={received_message_id!r}"
            )
        derived_effect_count = sum(
            1
            for outcome in record.target_outcomes
            if outcome.status is WebhookTargetOutcomeStatus.SUCCEEDED
        )
        command_id = derive_downstream_command_id(
            received_message_id,
            MARK_WEBHOOK_DELIVERY_ROUTED,
        )
        await self._actor.ref.ask(
            Command(
                command_id=command_id,
                name=MARK_WEBHOOK_DELIVERY_ROUTED,
                data=MarkWebhookDeliveryRouted(
                    received_message_id=received_message_id,
                    effect_count=derived_effect_count,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=occurred_at,
                ),
            ),
            deadline=create_local_deadline(self._runtime_operation_timeout_seconds),
        )

    def instance_resource_service(self) -> ResourceApplicationService:
        return ResourceApplicationService(
            scope=ResourceScope.INSTANCE,
            store=ContentAddressedResourceStore(
                instance_resources_root(self._instance_root)
            ),
            access=_InstanceResourceAccess(self),
        )


def new_change_setup_phase_command(
    phase: SetupPhase,
    *,
    expected_instance_position: LogPosition | None = None,
) -> Command:
    """Allocate one complete setup transition request at the composition boundary."""

    operation_id = new_object_id(ObjectKind.OPERATION)
    command_id = CommandId(f"setup:{operation_id}")
    return Command(
        command_id=command_id,
        name=CHANGE_SETUP_PHASE_NAME,
        data=ChangeSetupPhase(
            phase=phase,
            expected_instance_position=expected_instance_position,
            message_id=MessageId(f"{command_id}:0"),
            occurred_at=OccurredAt(time()),
            caused_by=None,
        ),
    )


@asynccontextmanager
async def _open_validated_instance_lifecycle[
    CapabilitiesT: InstanceRuntimeCapabilities
](
    *,
    instance_root: Path,
    inspection: InstanceStoreInspection,
    instance_publication_loader: StartupMessageDefinitionLoader,
    observer: LogAdvanceObserver,
    mailbox_capacity: int,
    runtime_operation_timeout_seconds: float,
    capability_factory: InstanceRuntimeCapabilityFactory[CapabilitiesT],
    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE,
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
    network: bool = True,
    host_environment: HostExecutionSnapshot | None = None,
    root_lease: InstanceRootLease | None = None,
    on_control_plane_fault: Callable[[BaseException], None] | None = None,
) -> AsyncIterator[OpenedInstance[CapabilitiesT]]:
    """Hold the sole Instance log and actor; Context residency is owned by capabilities."""
    if inspection.instance_root != instance_root:
        raise ValueError("Instance inspection does not match the requested root")
    store = ContentAddressedResourceStore(instance_resources_root(instance_root))
    definitions, installer = compose_effective_message_definition_registry(
        build_instance_message_definitions()
    )
    message_log = await SQLiteMessageLog.open(
        inspection.instance_log_path,
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId(str(LOCAL_INSTANCE_ID)),
    )
    actor_attempted = False
    try:
        recovered = await recover_instance_state(
            message_log, host_defaults=discover_host_environment_defaults()
        )
        await to_thread.run_sync(
            store.reconcile_unpublished, recovered.state.resources.records
        )
        artifacts = await instance_publication_loader.load_current(recovered.state)
        installer.install_current(
            definitions=artifacts.definitions, presentations=artifacts.presentations
        )
        commands = build_instance_command_definitions(
            message_definitions=definitions,
            resource_integrity_validator=lambda record, state: store.verify(record),
        )
        actor_attempted = True
        async with InstanceActor.running(
            message_log=message_log,
            commands=commands,
            message_definitions=definitions,
            publication_loader=instance_publication_loader,
            publication_installer=installer,
            initial_state=recovered.state,
            observer=observer,
            mailbox_capacity=mailbox_capacity,
            on_fault=on_control_plane_fault,
        ) as actor:
            lifecycle = InstanceLifecycle(
                actor=actor,
                message_log=message_log,
                inspection=inspection,
                instance_root=instance_root,
                runtime_operation_timeout_seconds=runtime_operation_timeout_seconds,
                sandbox=sandbox,
                approval=approval,
                network=network,
                host_environment=host_environment,
                root_lease=root_lease,
            )
            async with _hold_instance_capabilities(
                lifecycle, capability_factory
            ) as capabilities:
                try:
                    yield OpenedInstance(lifecycle=lifecycle, capabilities=capabilities)
                finally:
                    await actor.quiesce()
                    if root_lease is None:
                        lifecycle.root_lease.close()
    finally:
        if not actor_attempted:
            await message_log.close()


@asynccontextmanager
async def open_instance_lifecycle[CapabilitiesT: InstanceRuntimeCapabilities](
    *,
    instance_root: Path,
    holder: InstanceLockHolder,
    instance_publication_loader: StartupMessageDefinitionLoader,
    observer: LogAdvanceObserver,
    mailbox_capacity: int,
    runtime_operation_timeout_seconds: float,
    capability_factory: InstanceRuntimeCapabilityFactory[CapabilitiesT],
    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE,
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
    network: bool = True,
    host_environment: HostExecutionSnapshot | None = None,
) -> AsyncIterator[OpenedInstance[CapabilitiesT]]:
    async with hold_validated_instance_store(
        instance_root=instance_root, holder=holder
    ) as inspection:
        async with _open_validated_instance_lifecycle(
            instance_root=instance_root,
            inspection=inspection,
            instance_publication_loader=instance_publication_loader,
            observer=observer,
            mailbox_capacity=mailbox_capacity,
            runtime_operation_timeout_seconds=runtime_operation_timeout_seconds,
            capability_factory=capability_factory,
            sandbox=sandbox,
            approval=approval,
            network=network,
            host_environment=host_environment,
        ) as opened:
            yield opened
