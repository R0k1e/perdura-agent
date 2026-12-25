"""Internal configuration queries over the exact Context owner selected by ingress."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, HostSecurity
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.host_ports import PluginKernelOpRegistrar
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.ownership import ContributionOwnerChain, PluginBinding
from perdura.app.context_actor_access import ContextAccessDenied, ContextLineageNotOpen
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.provider_request import SendAttempt
from perdura.kernel.agent.plugin_driver_registry import PluginDriverRegistry
from perdura.kernel.context.admission_commands import resolve_inference_configuration
from perdura.kernel.context.code_run_state import InferenceAdmission, InferenceExecution
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.configuration_rows import kept_configuration
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.flag_rows import Arriving
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.open_lineage import (
    ContextLifecycleRefused,
    require_open_lineage,
)
from perdura.kernel.context.reads import ContextReads, ContextRows
from perdura.kernel.context.resolution import (
    BuiltContext,
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.rows import INFERENCE, OPERATION, addressed_inference
from perdura.kernel.delivery.sends import send_of
from perdura.kernel.execution.next_work_rows import read_what_answers
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import ResolvedSettings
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
    a lifecycle step, a secret binding) advances its record revision, workspace
    grants are read from the leaf's current row, and an Instance setting edit
    replaces the settings value, so two equal revisions were decided from the
    same inputs.
    """

    __slots__ = ("scopes", "security", "workspace_grants")

    def __init__(
        self,
        scopes: tuple[tuple[ContextId, int, int], ...],
        security: object,
        workspace_grants: tuple[AlwaysAllowEntry, ...] = (),
    ) -> None:
        self.scopes = scopes
        self.workspace_grants = workspace_grants
        self.security = security

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, PermissionRevision)
            and self.scopes == other.scopes
            and self.workspace_grants == other.workspace_grants
            and (self.security is other.security or self.security == other.security)
        )

    def __hash__(self) -> int:
        return hash((self.scopes, self.workspace_grants))


def _same_configuration_scope(before: ContextRecord, after: ContextRecord) -> bool:
    return (
        before.context_id == after.context_id
        and before.parent_context_id == after.parent_context_id
        and before.declarations == after.declarations
    )


class ContextQuestions(ContextReads, Protocol):
    """Whoever answers from the committed rows of every Context."""

    async def now(self, context_id: ContextId) -> ContextNow: ...

    def now_at_once(self, context_id: ContextId) -> ContextNow:
        """The same answer for a decision that must not let anything happen between."""
        ...


class ContextExecutionDrivers(PluginDriverRegistry, Protocol):
    def resolve_runtime_execution_registrar(
        self, operation_name: str, *, chain: ContributionOwnerChain
    ) -> PluginKernelOpRegistrar | None: ...

    def holds_sessions(self, context_id: ContextId) -> bool: ...
    async def open_context(self, context_id: ContextId) -> None: ...
    async def release_context(self, context_id: ContextId) -> None: ...
    async def release_run(self, context_id: ContextId, run_id: RunId) -> None: ...
    async def release_process(self, context_id: ContextId) -> None: ...


class ContextRuntimeView(Protocol):
    @property
    def resource_authority_index(self) -> ResourceAuthorityIndex: ...

    def package(self, binding: PluginBinding) -> PluginModulePackage: ...

    @property
    def registry(self) -> PluginRegistry: ...

    @property
    def driver_registry(self) -> ContextExecutionDrivers: ...

    @property
    def dispatcher(self) -> IVFSDispatcher: ...


class ContextRuntimeMaterializer(Protocol):
    async def ensure(self, configuration: ResolvedContext) -> None: ...
    def runtime_for(self, configuration: BuiltContext) -> ContextRuntimeView: ...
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
        contexts: ContextQuestions,
        *,
        coordinator: ContextAdmissionCoordinator,
        defaults: ExecutionSettings
        | ResolvedSettings
        | Callable[[], ExecutionSettings | ResolvedSettings],
        materializer: ContextRuntimeMaterializer,
        security: HostSecurity | Callable[[], HostSecurity] | None = None,
        security_stamp: Callable[[], object] | None = None,
    ) -> None:
        self._contexts = contexts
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
        """Read the revision of the ancestry without taking any hold.

        It reads at once, so a caller compares it right before a byte mutation.
        An unavailable Context raises ``ContextRuntimeUnavailableError``.
        """
        scopes: list[tuple[ContextId, int, int]] = []
        leaf_grants: tuple[AlwaysAllowEntry, ...] = ()
        current: ContextId | None = context_id
        while current is not None:
            now = self._contexts.now_at_once(current)
            if current == context_id:
                leaf_grants = now.workspace_grants
            record = now.record
            scopes.append((current, record.revision, record.permission_goal_epoch))
            current = record.parent_context_id
        stamp = self._security_stamp
        return PermissionRevision(
            tuple(scopes),
            self._security() if stamp is None else stamp(),
            leaf_grants,
        )

    def _default_settings(self) -> ExecutionSettings | ResolvedSettings:
        return self._defaults()

    async def admission_settled(self) -> None:
        """Wait for the admission in progress, such as a Context opening."""
        await self._coordinator.settled()

    async def prepare_configuration(
        self, configuration: ResolvedContext
    ) -> BuiltContext:
        """Prepare an already-authorized candidate through the sole materializer."""
        await self._materializer.ensure(configuration)
        return BuiltContext(configuration)

    def runtime_for(self, configuration: BuiltContext) -> ContextRuntimeView:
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

    def resident_configuration(self, context_id: ContextId) -> ResolvedContext:
        """Resolve the committed declarations during a synchronous decision."""
        nodes: list[ContextRecord] = []
        leaf_grants: tuple[AlwaysAllowEntry, ...] = ()
        current: ContextId | None = context_id
        while current is not None:
            if any(node.context_id == current for node in nodes):
                raise ValueError("Context configuration lineage contains a cycle")
            now = self._contexts.now_at_once(current)
            if not nodes:
                leaf_grants = now.workspace_grants
            record = now.record
            nodes.append(record)
            current = record.parent_context_id
        return self.resolve_lineage(
            self._lineage_from(tuple(reversed(nodes)), leaf_grants)
        )

    async def prepared_resident(self, context_id: ContextId) -> BuiltContext:
        """The newest configuration of an open Context, with its view built.

        A stored secret or a changed setting selects another view at once, and
        nothing builds it before somebody asks. A caller of `runtime_for` that
        did not get its configuration from a building read takes it from here
        and looks the view up before it waits again.
        """

        configuration = self.resident_configuration(context_id)
        return await self.prepare_configuration(configuration)

    async def prepared_lineage(self, lineage: ContextLineage) -> BuiltContext:
        """`resolve_lineage`, with the view it selects built."""

        configuration = self.resolve_lineage(lineage)
        return await self.prepare_configuration(configuration)

    async def plugin_configuration(
        self, context_id: ContextId, run_id: RunId | InferenceAddress | None
    ) -> BuiltContext:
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
        self, reference: SendAttempt
    ) -> AsyncIterator[ContextLineage]:
        """Hold the exact queued attempt and current declarations for admission."""
        if self._coordinator.held_by_current_task():
            yield await self._current_delivery_held(reference)
            return
        async with self._coordinator.hold():
            yield await self._current_delivery_held(reference)

    async def _current_delivery_held(self, reference: SendAttempt) -> ContextLineage:
        self._coordinator.require_held()
        state, operation = await self._contexts.read(
            reference.context_id,
            lambda rows: (
                context_now(rows),
                rows.get(OPERATION, str(reference.operation_id)),
            ),
        )
        send = send_of(operation)
        if (
            send is None
            or send.operation.phase is not OperationPhase.EXECUTING
            or send.delivery.attempts != reference.attempt
            or send.message_id != reference.message_id
            or send.delivery.endpoint_id != reference.endpoint_id
            or send.delivery.provider_target != reference.provider_target
        ):
            raise ContextAccessDenied(
                "Native delivery admission requires its exact active attempt"
            )
        lineage = await self._lineage(state)
        require_open_lineage(lineage.nodes)
        return lineage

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

    async def runtime_file_policy(self, state: ContextNow) -> CurrentFilePolicy:
        """Freeze current full ancestry for the native File execution artifact."""
        if self._coordinator.held_by_current_task():
            return await self._runtime_file_policy_held(state)
        async with self._coordinator.hold():
            return await self._runtime_file_policy_held(state)

    async def _runtime_file_policy_held(self, state: ContextNow) -> CurrentFilePolicy:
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
    ) -> tuple[ContextNow, CurrentFilePolicy]:
        """Read who the Context is and its File authority under one admission hold."""
        if self._coordinator.held_by_current_task():
            return await self._runtime_file_authority_held(context_id)
        async with self._coordinator.hold():
            return await self._runtime_file_authority_held(context_id)

    async def _runtime_file_authority_held(
        self, context_id: ContextId
    ) -> tuple[ContextNow, CurrentFilePolicy]:
        self._coordinator.require_held()
        state = await self._current(context_id)
        return state, await self._file_policy(state)

    async def _file_policy(self, state: ContextNow) -> CurrentFilePolicy:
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
        self, state: ContextNow, run_id: RunId | InferenceAddress | None = None
    ) -> BuiltContext:
        async with self._coordinator.hold():
            return await self.configuration_for_held(state, run_id)

    async def lineage_for_held(self, state: ContextNow) -> ContextLineage:
        """Return actual parent records after checking the supplied leaf snapshot."""
        self._coordinator.require_held()
        current = await self._current(state.record.context_id)
        # Run and Operation facts advance the global log without changing the
        # Context declarations. Configuration freshness follows the record.
        if not _same_configuration_scope(current.record, state.record):
            raise ContextCommandRefused("Context changed while reading configuration")
        return await self._lineage(current)

    def resolve_lineage(self, lineage: ContextLineage) -> ResolvedContext:
        """The configuration of a lineage without the flags of one request."""
        return resolve_context(lineage, defaults=self._default_settings())

    async def configuration_for_held(
        self, state: ContextNow, run_id: RunId | InferenceAddress | None = None
    ) -> BuiltContext:
        """Read coherently while the caller holds this graph's admission coordinator."""
        configuration = await self.read_configuration_held(state, run_id)
        return await self.prepare_configuration(configuration)

    async def require_workable_held(
        self, context_id: ContextId, arriving: Arriving
    ) -> bool:
        """Read what the Inference that answers this input will read.

        False when none will. A damaged row among it raises
        ``ContextRuntimeUnavailableError``.
        """

        lineage = await self.lineage_for_held(await self._current(context_id))
        return await self._contexts.read(
            context_id,
            lambda rows: read_what_answers(
                rows, arriving, lineage, defaults=self._default_settings()
            ),
        )

    async def configuration_for_admission_held(
        self,
        state: ContextNow,
        *,
        input_message_id: MessageId | None = None,
    ) -> BuiltContext:
        """Freeze one execution's operator flags separately from Context settings."""
        lineage = await self.lineage_for_held(state)
        configuration = await self._contexts.read(
            state.record.context_id,
            lambda rows: resolve_inference_configuration(
                rows,
                lineage,
                defaults=self._default_settings(),
                input_message_id=input_message_id,
            ),
        )
        return await self.prepare_configuration(configuration)

    async def read_configuration(
        self, state: ContextNow, run_id: RunId | InferenceAddress | None = None
    ) -> ResolvedContext:
        async with self._coordinator.hold():
            return await self.read_configuration_held(state, run_id)

    async def read_configuration_held(
        self, state: ContextNow, run_id: RunId | InferenceAddress | None = None
    ) -> ResolvedContext:
        """Resolve canonical declarations without acquiring Plugin resources."""
        self._coordinator.require_held()
        current = await self._current(state.record.context_id)
        if run_id is None:
            if not _same_configuration_scope(current.record, state.record):
                raise ContextCommandRefused(
                    "Context changed while reading configuration"
                )
            return self.resolve_lineage(await self._lineage(current))

        def admitted(rows: ContextRows) -> ResolvedContext:
            admission = addressed_inference(rows, run_id)
            if admission is None:
                raise LookupError("Execution does not belong to the requested Context")
            return kept_configuration(rows, admission.configuration_ref)

        return await self._contexts.read(state.record.context_id, admitted)

    async def inference_execution(
        self, context_id: ContextId, inference_id: OperationId
    ) -> InferenceExecution:
        """Read the frozen authority of one committed Inference."""

        def admitted(rows: ContextRows) -> tuple[InferenceAdmission, ResolvedContext]:
            admission = rows.get(INFERENCE, str(inference_id))
            if admission is None:
                raise LookupError("Inference does not belong to this Context")
            return admission, kept_configuration(rows, admission.configuration_ref)

        admission, configuration = await self._contexts.read(context_id, admitted)
        return InferenceExecution(
            admission=admission,
            configuration=await self.prepare_configuration(configuration),
        )

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        if self._coordinator.held_by_current_task():
            return await self._lineage_held(context_id)
        async with self._coordinator.hold():
            return await self._lineage_held(context_id)

    async def _lineage_held(self, context_id: ContextId) -> ContextLineage:
        self._coordinator.require_held()
        return await self._lineage(await self._current(context_id))

    async def now(self, context_id: ContextId) -> ContextNow:
        """Who the Context is now, without configuration work."""
        return await self._current(context_id)

    async def _current(self, context_id: ContextId) -> ContextNow:
        return await self._contexts.now(context_id)

    async def _lineage(self, leaf: ContextNow) -> ContextLineage:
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
        return self._lineage_from(tuple(reversed(nodes)), leaf.workspace_grants)

    def _lineage_from(
        self,
        nodes: tuple[ContextRecord, ...],
        workspace_grants: tuple[AlwaysAllowEntry, ...],
    ) -> ContextLineage:
        security = self.security
        return ContextLineage(
            nodes=nodes,
            sandbox=security.sandbox,
            approval=security.approval,
            network=security.network,
            always_allow=security.always_allow,
            workspace_grants=workspace_grants,
            instance_private_root=security.instance_private_root,
            protected_read_roots=security.protected_read_roots,
        )
