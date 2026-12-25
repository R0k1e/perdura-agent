"""Internal configuration queries over the exact Context owner selected by ingress."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from loguru import logger
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.sandbox_policy import HostSecurity
from perdura.abi.plugin.host_ports import PluginKernelOpRegistrar
from perdura.abi.plugin.ownership import ContributionOwnerChain, PluginBinding
from perdura.app.context_actor_access import ContextAccessDenied, ContextLineageNotOpen
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.native_delivery_reference import NativeDeliveryReference
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.agent.plugin_driver_registry import PluginDriverRegistry
from perdura.kernel.context.admission import resolve_run_configuration
from perdura.kernel.context.code_run_state import InferenceExecution
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.open_lineage import (
    ContextLifecycleRefused,
    require_open_lineage,
)
from perdura.kernel.context.request_flags import configurations_read_for_flags
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.unread_configuration import (
    StoredRunConfigurationInvalid,
    UnreadRunConfiguration,
    configuration_digest,
)
from perdura.kernel.delivery.models import DeliveryPhase, DeliveryRecord
from perdura.kernel.instance.settings_models import ResolvedSettings
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunRecord
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    MessageId,
    OperationId,
    RunId,
)

if TYPE_CHECKING:
    from perdura.app.plugin_host.registry import PluginRegistry
    from perdura.kernel.execution.handle_recovery import ResourceAuthorityIndex
    from perdura.kernel.vfs.port import IVFSDispatcher


class PermissionRevision:
    """What the permission decision for one Context read, compared for equality.

    Every record edit that can change a decision (a rule, a grant, a goal epoch,
    a lifecycle step, a secret binding) advances its record revision, and an
    Instance setting edit replaces the settings value, so two equal revisions
    were decided from the same inputs.
    """

    __slots__ = ("scopes", "security")

    def __init__(
        self, scopes: tuple[tuple[ContextId, int, int], ...], security: object
    ) -> None:
        self.scopes = scopes
        self.security = security

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, PermissionRevision)
            and self.scopes == other.scopes
            and (self.security is other.security or self.security == other.security)
        )

    def __hash__(self) -> int:
        return hash(self.scopes)


def _same_configuration_scope(before: ContextRecord, after: ContextRecord) -> bool:
    return (
        before.context_id == after.context_id
        and before.parent_context_id == after.parent_context_id
        and before.declarations == after.declarations
    )


class ContextSnapshotPort(Protocol):
    async def snapshot(self, context_id: ContextId) -> ContextState: ...


class ContextCurrentPort(Protocol):
    async def current(self, context_id: ContextId) -> ContextState:
        """Current state, without loading history the owner has not loaded."""
        ...


class ContextRuntimeSnapshotPort(ContextSnapshotPort, ContextCurrentPort, Protocol):
    def resident_state(self, context_id: ContextId) -> ContextState: ...


class ContextExecutionDrivers(PluginDriverRegistry, Protocol):
    def resolve_runtime_execution_registrar(
        self, operation_name: str, *, chain: ContributionOwnerChain
    ) -> PluginKernelOpRegistrar | None: ...

    async def open_context(self, context_id: ContextId) -> None: ...
    async def release_context(self, context_id: ContextId) -> None: ...
    async def release_run(self, context_id: ContextId, run_id: RunId) -> None: ...
    async def release_process(self, context_id: ContextId) -> None: ...


class ContextRuntimeView(Protocol):
    @property
    def resource_authority_index(self) -> ResourceAuthorityIndex: ...

    def package_root(self, binding: PluginBinding) -> Path: ...

    @property
    def registry(self) -> PluginRegistry: ...

    @property
    def driver_registry(self) -> ContextExecutionDrivers: ...

    @property
    def dispatcher(self) -> IVFSDispatcher: ...


class ContextRuntimeMaterializer(Protocol):
    async def ensure(self, configuration: ResolvedContext) -> None: ...
    def runtime_for(self, configuration: ResolvedContext) -> ContextRuntimeView: ...
    async def release_run(
        self, configuration: ResolvedContext, context_id: ContextId, run_id: RunId
    ) -> None: ...
    async def release_views(self, context_id: ContextId) -> None: ...


@runtime_checkable
class MaterializedPluginRuntime(Protocol):
    """A materializer that can read a view it already holds."""

    def materialized_runtime(
        self, configuration: ResolvedContext
    ) -> ContextRuntimeView | None: ...


@runtime_checkable
class MaterializedContextRuntimes(Protocol):
    """A materializer that can list the views one Context already holds."""

    def materialized_runtimes(
        self, context_id: ContextId
    ) -> tuple[ContextRuntimeView, ...]: ...


class ContextRuntimeQueries:
    def __init__(
        self,
        port: ContextRuntimeSnapshotPort,
        *,
        coordinator: ContextAdmissionCoordinator,
        defaults: ExecutionSettings
        | ResolvedSettings
        | Callable[[], ExecutionSettings | ResolvedSettings],
        materializer: ContextRuntimeMaterializer,
        security: HostSecurity | Callable[[], HostSecurity] | None = None,
        security_stamp: Callable[[], object] | None = None,
        read_run: Callable[[ContextId, RunId], Awaitable[RunRecord]] | None = None,
        read_inference_configuration: Callable[
            [ContextId, OperationId], Awaitable[ResolvedContext]
        ]
        | None = None,
        settled_run: Callable[[RunRecord], ResolvedContext] | None = None,
    ) -> None:
        self._port = port
        self._read_run = read_run
        self._read_inference_configuration = read_inference_configuration
        self._settled_run = settled_run
        self._security_stamp = security_stamp
        if security is None:
            self._security: Callable[[], HostSecurity] = HostSecurity
        elif isinstance(security, HostSecurity):
            self._security = lambda security=security: security
        else:
            self._security = security
        self._coordinator = coordinator
        self._defaults: Callable[[], ExecutionSettings | ResolvedSettings]
        if isinstance(defaults, (ExecutionSettings, ResolvedSettings)):
            self._defaults = lambda defaults=defaults: defaults
        else:
            self._defaults = defaults
        self._materializer = materializer

    @property
    def security(self) -> HostSecurity:
        """The Host's sandbox, approval policy and network switch."""
        return self._security()

    def permission_revision(self, context_id: ContextId) -> PermissionRevision:
        """Read the revision of the resident ancestry without taking any hold.

        A synchronous read of already-open records: it cannot wait, so a caller
        compares it right before a byte mutation. An unavailable Context raises
        ``ContextRuntimeUnavailableError``.
        """
        scopes: list[tuple[ContextId, int, int]] = []
        current: ContextId | None = context_id
        while current is not None:
            record = self._port.resident_state(current).record
            scopes.append((current, record.revision, record.permission_goal_epoch))
            current = record.parent_context_id
        stamp = self._security_stamp
        return PermissionRevision(
            tuple(scopes), self._security() if stamp is None else stamp()
        )

    def _default_settings(self) -> ExecutionSettings | ResolvedSettings:
        return self._defaults()

    async def admission_settled(self) -> None:
        """Wait for the admission in progress, such as a Context opening."""
        await self._coordinator.settled()

    async def prepare_configuration(self, configuration: ResolvedContext) -> None:
        """Prepare an already-authorized candidate through the sole materializer."""
        await self._materializer.ensure(configuration)

    def runtime_for(self, configuration: ResolvedContext) -> ContextRuntimeView:
        return self._materializer.runtime_for(configuration)

    def materialized_runtime(
        self, configuration: ResolvedContext
    ) -> ContextRuntimeView | None:
        """Read a view the materializer already holds, without creating one."""
        materializer = self._materializer
        if isinstance(materializer, MaterializedPluginRuntime):
            return materializer.materialized_runtime(configuration)
        return None

    def materialized_runtimes(
        self, context_id: ContextId
    ) -> tuple[ContextRuntimeView, ...]:
        """Every view the materializer already holds for the Context."""
        materializer = self._materializer
        if isinstance(materializer, MaterializedContextRuntimes):
            return materializer.materialized_runtimes(context_id)
        return ()

    async def release_views(self, context_id: ContextId) -> None:
        """Release every materialized Plugin view the Context holds."""
        await self._materializer.release_views(context_id)

    async def release_run(self, run: RunRecord) -> None:
        if isinstance(run.configuration, UnreadRunConfiguration):
            # Nothing in this process ran it or used its Plugins, so none of
            # them holds anything for it.
            return
        await self._materializer.release_run(
            run.configuration, run.invocation.context_id, run.invocation.run_id
        )

    def resident_configuration(self, context_id: ContextId) -> ResolvedContext:
        """Resolve already-open canonical records during a synchronous decision."""
        nodes = []
        seen: set[ContextId] = set()
        current: ContextId | None = context_id
        while current is not None:
            if current in seen:
                raise ValueError("Context configuration lineage contains a cycle")
            seen.add(current)
            state = self._port.resident_state(current)
            if state.record.context_id != current:
                raise ValueError("Resident configuration returned another Context")
            nodes.append(state.record)
            current = state.record.parent_context_id
        return resolve_context(
            self._lineage_from(tuple(reversed(nodes))),
            defaults=self._default_settings(),
        )

    async def prepared_resident(self, context_id: ContextId) -> ResolvedContext:
        """The newest configuration of an open Context, with its view built.

        A stored secret or a changed setting selects another view at once, and
        nothing builds it before somebody asks. A caller of `runtime_for` that
        did not get its configuration from a building read takes it from here
        and looks the view up before it waits again.
        """

        configuration = self.resident_configuration(context_id)
        await self._materializer.ensure(configuration)
        return configuration

    async def prepared_lineage(self, lineage: ContextLineage) -> ResolvedContext:
        """`resolve_lineage`, with the view it selects built."""

        configuration = self.resolve_lineage(lineage)
        await self._materializer.ensure(configuration)
        return configuration

    async def plugin_configuration(
        self, context_id: ContextId, run_id: RunId | InferenceAddress | None
    ) -> ResolvedContext:
        if self._coordinator.held_by_current_task():
            return await self.configuration_for_held(
                await self._current(context_id), run_id
            )
        async with self._coordinator.hold():
            return await self.configuration_for_held(
                await self._current(context_id), run_id
            )

    @asynccontextmanager
    async def current_delivery(
        self, reference: NativeDeliveryReference
    ) -> AsyncIterator[tuple[DeliveryRecord, ContextLineage]]:
        """Hold the exact queued attempt and current declarations for admission."""
        if self._coordinator.held_by_current_task():
            yield await self._current_delivery_held(reference)
            return
        async with self._coordinator.hold():
            yield await self._current_delivery_held(reference)

    async def _current_delivery_held(
        self, reference: NativeDeliveryReference
    ) -> tuple[DeliveryRecord, ContextLineage]:
        self._coordinator.require_held()
        state = await self._current(reference.context_id)
        record = state.delivery.get(reference.delivery_id)
        if (
            record is None
            or record.phase is not DeliveryPhase.ATTEMPTING
            or record.active_attempt != reference.attempt
            or record.message_id != reference.message_id
            or record.endpoint_id != reference.endpoint_id
            or record.provider_target != reference.provider_target
        ):
            raise ContextAccessDenied(
                "Native delivery admission requires its exact active attempt"
            )
        lineage = await self._lineage(state)
        require_open_lineage(lineage.nodes)
        return record, lineage

    @asynccontextmanager
    async def current_lineage(
        self, context_id: ContextId
    ) -> AsyncIterator[ContextLineage]:
        """Hold current Context ancestry for an already identified Host effect."""
        if self._coordinator.held_by_current_task():
            yield await self._current_lineage_held(context_id)
            return
        async with self._coordinator.hold():
            yield await self._current_lineage_held(context_id)

    async def _current_lineage_held(self, context_id: ContextId) -> ContextLineage:
        self._coordinator.require_held()
        state = await self._current(context_id)
        lineage = await self.lineage_for_held(state)
        require_open_lineage(lineage.nodes)
        return lineage

    async def runtime_file_policy(self, state: ContextState) -> CurrentFilePolicy:
        """Freeze current full ancestry for the native File execution artifact."""
        if self._coordinator.held_by_current_task():
            return await self._runtime_file_policy_held(state)
        async with self._coordinator.hold():
            return await self._runtime_file_policy_held(state)

    async def _runtime_file_policy_held(self, state: ContextState) -> CurrentFilePolicy:
        self._coordinator.require_held()
        current = await self._current(state.record.context_id)
        policy = await self._file_policy(current)
        if (
            not _same_configuration_scope(current.record, state.record)
            or current.record.permission_goal_epoch
            != state.record.permission_goal_epoch
        ):
            raise ContextCommandRefused(
                "Context authority changed while freezing File permissions"
            )
        return policy

    async def runtime_file_authority(
        self, context_id: ContextId
    ) -> tuple[ContextState, CurrentFilePolicy]:
        """Read execution state and File authority under one admission hold."""
        if self._coordinator.held_by_current_task():
            return await self._runtime_file_authority_held(context_id)
        async with self._coordinator.hold():
            return await self._runtime_file_authority_held(context_id)

    async def _runtime_file_authority_held(
        self, context_id: ContextId
    ) -> tuple[ContextState, CurrentFilePolicy]:
        self._coordinator.require_held()
        state = await self._snapshot(context_id)
        return state, await self._file_policy(state)

    async def _file_policy(self, state: ContextState) -> CurrentFilePolicy:
        """File authority is the lineage's declarations: current state only."""
        lineage = await self._lineage(state)
        require_open_lineage(lineage.nodes)
        return CurrentFilePolicy(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=state.record.context_id,
            goal_epoch=state.record.permission_goal_epoch,
            lineage=lineage,
            home=Path.home(),
        )

    async def require_context_access(self, context_id: ContextId) -> None:
        if self._coordinator.held_by_current_task():
            await self.require_context_access_held(context_id)
            return
        async with self._coordinator.hold():
            await self.require_context_access_held(context_id)

    async def require_context_access_held(self, context_id: ContextId) -> None:
        """Check current lineage while the caller holds this graph's coordinator."""
        lineage = await self._lineage(await self._current(context_id))
        try:
            require_open_lineage(lineage.nodes)
        except ContextLifecycleRefused as refusal:
            raise ContextLineageNotOpen(refusal) from refusal

    async def configuration_for(
        self, state: ContextState, run_id: RunId | InferenceAddress | None = None
    ) -> ResolvedContext:
        async with self._coordinator.hold():
            return await self.configuration_for_held(state, run_id)

    async def lineage_for_held(self, state: ContextState) -> ContextLineage:
        """Return actual parent records after checking the supplied leaf snapshot."""
        self._coordinator.require_held()
        current = await self._current(state.record.context_id)
        # Run and Operation facts advance the global log without changing the
        # Context declarations. Configuration freshness follows the record.
        if not _same_configuration_scope(current.record, state.record):
            raise ContextCommandRefused("Context changed while reading configuration")
        return await self._lineage(current)

    def resolve_lineage(self, lineage: ContextLineage) -> ResolvedContext:
        return resolve_context(lineage, defaults=self._default_settings())

    async def configuration_for_held(
        self, state: ContextState, run_id: RunId | InferenceAddress | None = None
    ) -> ResolvedContext:
        """Read coherently while the caller holds this graph's admission coordinator."""
        configuration = await self.read_configuration_held(state, run_id)
        await self._materializer.ensure(configuration)
        return configuration

    async def configuration_for_admission_held(
        self,
        state: ContextState,
        *,
        recovery_of: RunId | None = None,
        input_message_id: MessageId | None = None,
    ) -> ResolvedContext:
        """Freeze one execution's operator flags separately from Context settings."""
        lineage = await self.lineage_for_held(state)
        for run_id in configurations_read_for_flags(
            state, input_message_id, recovery_of=recovery_of
        ):
            state = await self.with_flags_of(state, run_id)
        configuration = resolve_run_configuration(
            state,
            lineage,
            defaults=self._default_settings(),
            recovery_of=recovery_of,
            input_message_id=input_message_id,
        )
        await self._materializer.ensure(configuration)
        return configuration

    async def read_configuration(
        self, state: ContextState, run_id: RunId | InferenceAddress | None = None
    ) -> ResolvedContext:
        async with self._coordinator.hold():
            return await self.read_configuration_held(state, run_id)

    async def read_configuration_held(
        self, state: ContextState, run_id: RunId | InferenceAddress | None = None
    ) -> ResolvedContext:
        """Resolve canonical declarations without acquiring Plugin resources."""
        self._coordinator.require_held()
        current = await self._current(state.record.context_id)
        if run_id is None:
            if not _same_configuration_scope(current.record, state.record):
                raise ContextCommandRefused(
                    "Context changed while reading configuration"
                )
            configuration = resolve_context(
                await self._lineage(current), defaults=self._default_settings()
            )
        else:
            admission = current.code_runs.inference_for_public_id(run_id)
            if admission is not None:
                return await self.inference_configuration(
                    current, admission.origin.operation_id
                )
            run = next(
                (
                    item
                    for item in legacy_runs.retained_runs(current)
                    if item.invocation.run_id == RunId(str(run_id))
                ),
                None,
            )
            if run is None:
                raise LookupError("Execution does not belong to the requested Context")
            configuration = await self.run_configuration(run)
        return configuration

    async def run_configuration(self, run: RunRecord) -> ResolvedContext:
        """The configuration one Run's own facts are read with.

        It is read now if the Run's Context left it stored.
        """

        return self._in_effect(await self.run_with_configuration(run))

    async def inference_configuration(
        self, state: ContextState, inference_id: OperationId
    ) -> ResolvedContext:
        """Read a native Inference's exact recorded configuration without acquiring resources."""
        admission = state.code_runs.inference_admission(inference_id)
        if admission is None:
            raise LookupError("Inference does not belong to this Context")
        try:
            configuration = state.inference_configuration(
                admission.configuration_ref.sha256
            )
        except StoredRunConfigurationInvalid:
            if self._read_inference_configuration is None:
                raise
            configuration = await self._read_inference_configuration(
                state.record.context_id, inference_id
            )
        if configuration_digest(configuration) != admission.configuration_ref.sha256:
            raise StoredRunConfigurationInvalid(admission.configuration_ref.sha256)
        return configuration

    async def inference_execution(
        self, state: ContextState, inference_id: OperationId
    ) -> InferenceExecution:
        """Read the frozen authority of one committed native Inference."""
        admission = state.code_runs.inference_admission(inference_id)
        if admission is None:
            raise LookupError("Inference does not belong to this Context")
        configuration = await self.inference_configuration(state, inference_id)
        await self._materializer.ensure(configuration)
        return InferenceExecution(admission=admission, configuration=configuration)

    def resident_run_configuration(self, run: RunRecord) -> ResolvedContext:
        """`run_configuration` for a synchronous decision, after a read prepared it.

        The state the decision is made on may be older than that read, so the
        Run is taken from its Context's owner.
        """

        if isinstance(run.configuration, UnreadRunConfiguration):
            run = run_by_id(
                self._port.resident_state(run.invocation.context_id),
                run.invocation.run_id,
            )
        return self._in_effect(run)

    def _in_effect(self, run: RunRecord) -> ResolvedContext:
        """An unfinished Run executes exactly what it saved. A settled one is only
        read, with the Builtins the running Host ships.
        """

        if self._settled_run is None or run.phase not in SETTLED_RUN_PHASES:
            return run.configuration
        return self._settled_run(run)

    async def run_with_configuration(self, run: RunRecord) -> RunRecord:
        """The Run with the configuration it was admitted with.

        A Context opens without the configurations of its ended Runs; this
        reads the one of this Run if it is still only stored. To use its
        Plugins, ask `run_configuration`.
        """

        if self._read_run is None or not isinstance(
            run.configuration, UnreadRunConfiguration
        ):
            return run
        return await self._read_run(run.invocation.context_id, run.invocation.run_id)

    async def with_request_configuration(
        self, state: ContextState, run_id: RunId | None
    ) -> ContextState:
        """The state with what states the flags of a retired Run's request.

        Only a Run admitted before Runs recorded their flags needs a read. One
        whose record is lost raises `StoredRunConfigurationInvalid`.
        """

        if run_id is None or (
            state.code_runs.admission_for_legacy_run(run_id) is not None
            or run_by_id(state, run_id).request_flags is not None
        ):
            return state
        read = await self.run_with_configuration(run_by_id(state, run_id))
        return state.with_read_configuration(read.configuration)

    async def with_flags_of(
        self, state: ContextState, run_id: RunId | None
    ) -> ContextState:
        """The state with what states the flags of one Run, also an ended one.

        Only a Run admitted before Runs recorded their flags needs a read. When
        its configuration is lost the state says so, and `run_flags` answers.
        """

        if run_id is None or (
            state.code_runs.admission_for_legacy_run(run_id) is not None
            or run_by_id(state, run_id).request_flags is not None
        ):
            return state
        run = run_by_id(state, run_id)
        try:
            read = await self.run_with_configuration(run)
        except StoredRunConfigurationInvalid:
            logger.exception("A Run lost its flags; run_id={}", run_id)
            return state.with_lost_configuration(
                configuration_digest(run.configuration)
            )
        return state.with_read_configuration(read.configuration)

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        if self._coordinator.held_by_current_task():
            return await self._lineage_held(context_id)
        async with self._coordinator.hold():
            return await self._lineage_held(context_id)

    async def _lineage_held(self, context_id: ContextId) -> ContextLineage:
        self._coordinator.require_held()
        return await self._lineage(await self._current(context_id))

    async def _snapshot(self, context_id: ContextId) -> ContextState:
        state = await self._port.snapshot(context_id)
        if state.record.context_id != context_id:
            raise ValueError("Configuration snapshot returned another Context")
        return state

    async def current(self, context_id: ContextId) -> ContextState:
        """The Context's committed current state, without configuration work."""
        return await self._current(context_id)

    async def _current(self, context_id: ContextId) -> ContextState:
        """Declarations, lineage and current records: no history is loaded."""
        state = await self._port.current(context_id)
        if state.record.context_id != context_id:
            raise ValueError("Configuration snapshot returned another Context")
        return state

    async def _lineage(self, leaf: ContextState) -> ContextLineage:
        nodes = [leaf.record]
        seen = {leaf.record.context_id}
        parent = leaf.record.parent_context_id
        while parent is not None:
            if parent in seen:
                raise ValueError("Context configuration lineage contains a cycle")
            seen.add(parent)
            state = await self._current(parent)
            nodes.append(state.record)
            parent = state.record.parent_context_id
        return self._lineage_from(tuple(reversed(nodes)))

    def _lineage_from(self, nodes: tuple[ContextRecord, ...]) -> ContextLineage:
        security = self.security
        return ContextLineage(
            nodes=nodes,
            sandbox=security.sandbox,
            approval=security.approval,
            network=security.network,
            always_allow=security.always_allow,
            instance_private_root=security.instance_private_root,
            protected_read_roots=security.protected_read_roots,
        )
