"""Native Run aggregation over canonical Context command definitions and reducers.

This fixture isolates storage and external providers; it does not substitute a Host.
"""

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.syscall import (
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    FilesystemRefusalAliases,
    PermissionDisclosureContext,
    PermissionRequirement,
)
from perdura.abi.plugin.runtime_settings import ToolRuntimeConfigServicePort
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.execution.operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.handle_authorities import ResourceAuthorityIndex
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)

from helpers.native_run_communication import FamilyContext
from helpers.run_canonical_code import canonical_source_executor


class _NoPluginConfiguration:
    """A Context configuration that states nothing for a plugin."""

    def read_plugin_config_payload(self, name: str | None = None) -> dict[str, object]:
        del name
        return {}

    def read_secret_values(self) -> dict[str, str]:
        return {}

    def read_plugin_config_value_sources(self) -> tuple[()]:
        return ()


@dataclass
class NativeProviderContext:
    run_owned_operations: RunOwnedOperationExecutor
    pending_signals = frozenset()
    workdir = None
    shared_dir = None

    @property
    def request(self):
        executor = self.run_owned_operations
        return executor.snapshot().operations.require(executor.operation_id).request

    @property
    def context_id(self):
        return self.run_owned_operations.context_id

    @property
    def run_id(self):
        return self.run_owned_operations.run_id

    @property
    def operation_id(self):
        return self.run_owned_operations.operation_id

    @property
    def step_id(self):
        return self.run_owned_operations.step_id

    @property
    def configuration(self):
        return run_by_id(
            self.run_owned_operations.snapshot(), self.run_id
        ).configuration

    @property
    def context_lineage(self):
        return tuple(item.context_id for item in self.configuration.lineage)

    @property
    def workspace_context_id(self):
        return self.configuration.workspace_id

    @property
    def settings(self):
        return self.configuration.settings

    @property
    def live_permissions(self):
        return self.run_owned_operations.services.live_permissions

    @property
    def deadline(self):
        return self.run_owned_operations.deadline_factory()

    @property
    def instance_id(self):
        return LOCAL_INSTANCE_ID

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str = "Permission required for this effect",
        ownership: tuple[PermissionRequirement, ...] = (),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display=None,
    ) -> None:
        await self.run_owned_operations.require_permissions(
            requirements,
            reason=reason,
            ownership=ownership,
            disclosure=disclosure,
            refusal_aliases=refusal_aliases,
        )

    async def resolve_runtime_config(
        self, plugin_name: str
    ) -> ToolRuntimeConfigServicePort:
        # No plugin is configured, so an IM connection states no setup person.
        del plugin_name
        return _NoPluginConfiguration()


class ContextSnapshots(Protocol):
    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState: ...


class _OperationLogSubscription:
    """One waiter for the next Context advance. Closing unblocks it."""

    def __init__(self, family):
        self._family = family
        self._seen = family.advances.generation
        self._closed = False

    async def receive(self) -> LogPosition:
        if self._closed:
            raise RuntimeError("The operation log subscription is closed")
        self._seen = await self._family.advances.wait(self._seen)
        if self._closed:
            raise RuntimeError("The operation log subscription is closed")
        return LogPosition(len(self._family.messages))

    async def aclose(self) -> None:
        self._closed = True
        self._family.advances.notify()


class NativeRunOperationBoundary:
    def __init__(self, root: Path):
        template, source = canonical_source_executor(root, ("pass",))
        self.template = template
        self.coordinator = template.coordinator
        self.family = FamilyContext(source.state)
        # Another Context the executor reads, such as a created child.
        self.peers: ContextSnapshots | None = None
        self.family.state = source.state.model_copy(
            update={
                "record": source.state.record.model_copy(
                    update={"opened_message_id": MessageId("opened")}
                )
            }
        )
        record = self.family.state.record
        self.family.state = self.family.state.with_execution(
            run_by_id(self.family.state, template.run_id).model_copy(
                update={
                    "configuration": resolve_context(ContextLineage(nodes=(record,)))
                }
            )
        )
        self.template = replace(
            template,
            services=replace(
                template.services,
                live_permissions=ContextLivePermissions(
                    template.context_id, self.family
                ),
            ),
        )
        self.batches = []

    def bind_installed_runtime(
        self,
        registry: PluginRegistry,
        drivers: RuntimeDriverRegistry,
        dispatcher: VFSDispatcher,
    ) -> None:
        boundary = self
        run = run_by_id(self.state, self.template.run_id)
        admitted = run.configuration

        @dataclass(frozen=True)
        class InstalledView:
            registry: PluginRegistry
            driver_registry: RuntimeDriverRegistry
            dispatcher: VFSDispatcher

            @property
            def resource_authority_index(self) -> ResourceAuthorityIndex:
                raise AssertionError("Operation reads do not resolve Resources")

            def package(self, binding: PluginBinding) -> PluginModulePackage:
                package = self.registry.plugin_package(binding.name, binding.version)
                if package is None or package.content_digest != binding.content_digest:
                    raise PermissionError(
                        "Runtime package differs from its admitted binding"
                    )
                return package.module

        view = InstalledView(registry, drivers, dispatcher)

        class SelectedRuntime:
            def runtime_for(self, configuration: ResolvedContext) -> InstalledView:
                current = run_by_id(boundary.state, run.invocation.run_id)
                if (
                    configuration != admitted
                    or current.configuration != admitted
                    or current.invocation != run.invocation
                    or current.invocation.context_id != boundary.template.context_id
                ):
                    raise PermissionError(
                        "Runtime registry belongs to another source Run"
                    )
                return view

            def materialized_runtime(
                self, configuration: ResolvedContext
            ) -> InstalledView | None:
                return self.runtime_for(configuration)

            async def ensure(self, configuration: ResolvedContext) -> None:
                self.runtime_for(configuration)

            async def release_run(self, configuration, context_id, run_id) -> None:
                self.runtime_for(configuration)
                if (context_id, run_id) != (
                    run.invocation.context_id,
                    run.invocation.run_id,
                ):
                    raise PermissionError("Cannot release another source Run")
                await drivers.release_run(context_id, run_id)

            async def release_views(self, context_id) -> None:
                if context_id != run.invocation.context_id:
                    raise PermissionError("Cannot release another Context registry")
                await drivers.release_context(context_id)

        class Snapshots:
            async def current(self, context_id):
                return (await self.snapshot(context_id)).current_view()

            async def snapshot(self, context_id):
                return boundary.resident_state(context_id)

            def resident_state(self, context_id):
                return boundary.resident_state(context_id)

        queries = ContextRuntimeQueries(
            Snapshots(),
            coordinator=self.coordinator,
            defaults=admitted.settings,
            materializer=SelectedRuntime(),
        )
        self.template = replace(
            self.template,
            services=replace(self.template.services, configurations=queries),
        )

    @property
    def state(self):
        return self.family.state

    @state.setter
    def state(self, state):
        self.family.state = state
        self.family.advances.notify()

    @property
    def commands(self):
        return self.family.commands

    def resident_state(self, context_id: ContextId):
        if context_id != self.state.record.context_id:
            raise ValueError("Unknown Context")
        return self.state

    async def snapshot(self, target: ContextCaller | ContextId):
        # One fake plays both the admission port (by caller) and the Context
        # reads (by identity).
        self.coordinator.require_held()
        context_id = target.context_id if isinstance(target, ContextCaller) else target
        if context_id != self.state.record.context_id and self.peers is not None:
            return await self.peers.snapshot(context_id)
        return self.resident_state(context_id)

    async def current(self, context_id: ContextId) -> ContextState:
        if context_id != self.state.record.context_id and self.peers is not None:
            return await self.peers.current(context_id)
        return self.resident_state(context_id)

    async def preparation_state(self, caller: ContextCaller) -> ContextState:
        return await self.snapshot(caller)

    async def submit(self, caller: ContextCaller, command: Command) -> AppendReceipt:
        self.coordinator.require_held()
        before = len(self.family.messages)
        receipt = await self.family.submit(command)
        self.batches.append(tuple(self.family.messages[before:]))
        return receipt

    async def submit_held(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        self.coordinator.require_held()
        return await self.family.submit(command)

    async def get_message(self, context_id: ContextId, message_id: MessageId):
        return await self.family.get_message(context_id, message_id)

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription:
        # A native operation rechecks the current Context, then waits when a
        # leaving is still unanswered. The subscription is that wait.
        if context_id != self.state.record.context_id:
            if self.peers is not None:
                return self.peers.subscribe(context_id)
            raise ValueError("Unknown Context")
        return _OperationLogSubscription(self.family)

    def executor(self, name: str, arguments: JsonObject, *, operation_id: OperationId):
        source = NativeOperationRecord(
            host_handle_source_operation_id=None,
            context_id=self.template.context_id,
            run_id=self.template.run_id,
            operation_id=operation_id,
            origin=StepOperationOrigin(step_id=self.template.step_id),
            request=SyscallRequest(
                name=SyscallName(name),
                result_authority=MessageAuthority.RUNTIME,
                arguments=arguments,
            ),
            request_message_id=MessageId(f"{operation_id}:requested"),
            requested_at=OccurredAt(1),
            phase=OperationPhase.EXECUTING,
            deadline_at=None,
        )
        self.state = self.state.model_copy(
            update={
                "operations": self.state.operations.model_copy(
                    update={
                        "operations": (
                            *(
                                item
                                for item in self.state.operations.operations
                                if item.operation_id != operation_id
                            ),
                            source,
                        )
                    }
                )
            }
        )
        return replace(
            self.template,
            contexts=self,
            access=self,
            commands=self,
            operation_id=operation_id,
            operation_origin=source.origin,
            clock=lambda: OccurredAt(10),
        )
