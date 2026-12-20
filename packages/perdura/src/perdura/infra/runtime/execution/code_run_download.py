"""Admit a download from an exact CodeRun and retain its durable owner."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context import (
    FilesystemCreationPort,
    FilesystemSourcePort,
    FilesystemTargetPort,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationPhase,
    OperationRecord,
)
from perdura.abi.execution.verified_route import (
    AdmissionLease,
    FilesystemAdmission,
    VerifiedRoute,
)
from perdura.abi.execution.web_transfer_admission import (
    WebTransferAdmission,
    WebTransferGrant,
    WebTransferKind,
    WebTransferOperationPort,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.abi.plugin.host_egress import http_destination
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemRefusalAliases,
    NetworkNamespace,
    PermissionDeniedError,
    PermissionDisclosureContext,
    PermissionLevel,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.abi.plugin.secret_binding_permission import owned_secret_requirements
from perdura.abi.plugin.secret_boundary import (
    ResolvedSecretArguments,
    declared_secret_leaves,
    fill_secret_leaves,
    leaves_secret_names,
)
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.abi.plugin.security import (
    SecretBindingMetadata,
    SecretNotBoundError,
    referenced_secret_names,
)
from perdura.abi.tool.handle_ready import (
    HandleCompletion,
    HandleOperationSubmission,
    WebDownloadIdentity,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_command_admission import ContextCommandAdmission
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.secret_materialization import (
    current_secret_binding,
    materialize_current_secrets,
    select_secret_materialization,
)
from perdura.app.secret_operations import SecretOperationPort
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.egress_grant import grant_egress
from perdura.infra.runtime.execution.host_execution_file_admission import (
    filesystem_refusal_error,
)
from perdura.infra.runtime.execution.web_transfer_operation import (
    WebTransferOperation,
    web_transfer_requirements,
)
from perdura.infra.runtime.filesystem_grant import (
    filesystem_refusal_aliases,
    grant_filesystem_route,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import require_published_storage
from perdura.infra.runtime.sandbox.process import SandboxProcess
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.open_lineage import require_open_lineage
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.handle_terminal_command import (
    handle_completion_command,
    handle_public_identity,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.runtime_projection import (
    with_run_security,
)
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_REQUEST,
    handle_command_id,
    handle_started_command,
    record_handle_request,
)
from perdura.primitive.identities import ContextId, OccurredAt, OperationId
from perdura.primitive.secret_input import SecretInput
from returns.result import Failure


@dataclass(frozen=True)
class CodeRunDownload:
    context_id: ContextId
    operation_id: OperationId
    origin: CodeRunOperationOrigin
    filesystem: ContextFilesystemProjection
    process: SandboxProcess
    contexts: ContextSupervisor
    configurations: ContextRuntimeQueries
    coordinator: ContextAdmissionCoordinator
    commands: ContextCommandAdmission
    instance_state: Callable[[], InstanceState]
    secret_backend: SecretOperationPort
    clock: Callable[[], OccurredAt]
    deadline: Callable[[], LocalDeadline]
    security: RequestFlags

    async def _file_policy(self, state: ContextState) -> CurrentFilePolicy:
        return with_run_security(
            await self.configurations.runtime_file_policy(state), self.security
        )

    def prepare_filesystem_target(
        self,
        path: str,
        *,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
        follow_final_symlink: bool = True,
    ) -> FilesystemTargetPort:
        view, profile = self.process.publication_view()
        require_published_storage(profile, path, (path,), is_write=True)
        return view.prepare_target(
            path, extent, follow_final_symlink=follow_final_symlink
        )

    def prepare_filesystem_creation(self, path: str) -> FilesystemCreationPort:
        view, profile = self.process.publication_view()
        require_published_storage(profile, path, (path,), is_write=True)
        return view.prepare_creation(path)

    async def admit_filesystem(
        self,
        target: FilesystemSourcePort,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> FilesystemAdmission:
        async with self.admit_filesystem_route(
            target, required_access=required_access, extent=extent
        ) as route:
            return FilesystemAdmission(
                route.requirement,
                filesystem_refusal_aliases(route.observation, extent=extent),
                route.observation,
            )

    @asynccontextmanager
    async def admit_filesystem_route(
        self,
        target: FilesystemSourcePort,
        *,
        required_access: FileAccess,
        extent: FilesystemObjectExtent = FilesystemObjectExtent.EXACT,
    ) -> AsyncIterator[VerifiedRoute]:
        async with self.coordinator.hold():
            state = await self.contexts.snapshot(self.context_id)
            self._live_source(state)
            policy = await self._file_policy(state)
            view, _ = self.process.publication_view()
            granted = grant_filesystem_route(
                policy,
                target,
                required_access=required_access,
                extent=extent,
                ownership=view.ownership,
                revision=self._revision(),
            )
            if isinstance(granted, Failure):
                raise filesystem_refusal_error(granted.failure())
            grant = granted.unwrap()
            try:
                yield grant.route
            finally:
                grant.lease.end()

    def _source(self, state: ContextState) -> OperationRecord:
        source = state.operations.require(self.operation_id)
        if (
            source.context_id != self.context_id
            or source.origin != self.origin
            or source.request.name != "web.download"
        ):
            raise PermissionError("Download requires its exact CodeRun source")
        return source

    def _live_source(self, state: ContextState) -> OperationRecord:
        source = self._source(state)
        claim = state.code_runs.running_claim(self.origin.claim_message_id)
        if (
            state.record.lifecycle is not ContextLifecycle.OPEN
            or state.record.paused
            or claim is None
            or claim.claim_id != self.origin.claim_message_id
            or claim.goal_revision != state.code_runs.goal_revision.value
            or source.phase is not OperationPhase.EXECUTING
        ):
            raise PermissionUnavailableError(
                (), reason=PermissionUnavailableReason.SOURCE_NOT_LIVE
            )
        return source

    @staticmethod
    def _url(source: OperationRecord) -> str:
        arguments = source.request.arguments
        raw = arguments.get("url") if isinstance(arguments, dict) else None
        if not isinstance(raw, str):
            raise PermissionError("Download requires its exact source URL")
        return raw

    def _ownership(
        self, admission: WebTransferAdmission, source: OperationRecord
    ) -> tuple[PermissionRequirement, ...]:
        destination = http_destination(self._url(source))
        return (
            *self.filesystem.ownership(
                admission.directory.object.instance_id, resolve=Path.resolve
            ),
            *(
                (admission.endpoint,)
                if destination.names_task_network_environment
                else ()
            ),
            *owned_secret_requirements(
                web_transfer_requirements(admission), context_id=self.context_id
            ),
        )

    async def _authorize_held(
        self,
        state: ContextState,
        admission: WebTransferAdmission,
        source: OperationRecord,
    ) -> None:
        await self.configurations.require_context_access_held(self.context_id)
        policy = await self._file_policy(state)
        decision = policy.resolve(
            web_transfer_requirements(admission),
            ownership=self._ownership(admission, source),
            refusal_aliases=admission.refusal_aliases,
        )
        if not decision.permits_effect:
            raise PermissionDeniedError(
                tuple(dict.fromkeys((*decision.denied, *decision.missing))),
                writable_roots_only=decision.writable_roots_only,
                refusal=decision.refusal,
            )

    async def resolve_secret_inputs(
        self, arguments: JsonObject, inputs: tuple[SecretInput, ...]
    ) -> ResolvedSecretArguments | None:
        leaves = declared_secret_leaves(arguments, inputs)
        if not leaves:
            return None
        async with self.coordinator.hold():
            state = await self.contexts.snapshot(self.context_id)
            self._live_source(state)
            policy = await self._file_policy(state)
            configuration = self.configurations.resolve_lineage(policy.lineage)
            bindings: list[SecretBindingMetadata] = []
            for name in leaves_secret_names(leaves):
                binding = current_secret_binding(
                    name, configuration=configuration, instance=self.instance_state()
                )
                if binding is None:
                    raise SecretNotBoundError(
                        f"Secret reference has no committed binding; name={name!r}"
                    )
                bindings.append(binding)
            retained_bindings = tuple(bindings)

            async def authorize(
                requirements: tuple[PermissionRequirement, ...],
                ownership: tuple[PermissionRequirement, ...],
                disclosure: PermissionDisclosureContext,
            ) -> None:
                decision = policy.resolve(requirements, ownership=ownership)
                if not decision.permits_effect:
                    raise PermissionDeniedError(
                        tuple(dict.fromkeys((*decision.denied, *decision.missing))),
                        refusal=decision.refusal,
                        disclosure=disclosure,
                    )

            resolver = await materialize_current_secrets(
                SecretMaterializationRequest(bindings=retained_bindings),
                context_id=self.context_id,
                current_configuration=lambda: configuration,
                binding_configuration=lambda current: current,
                instance_state=self.instance_state,
                inheritance_units=(),
                authorize=authorize,
                backend=self.secret_backend,
            )
            return fill_secret_leaves(arguments, leaves, resolver, retained_bindings)

    async def prepare_web_transfer_admission(
        self,
        *,
        directory: PermissionRequirement,
        endpoint: PermissionRequirement,
        bindings: tuple[SecretBindingMetadata, ...],
        refusal_aliases: FilesystemRefusalAliases = (),
    ) -> WebTransferGrant:
        async with self.coordinator.hold():
            state = await self.contexts.snapshot(self.context_id)
            source = self._live_source(state)
            if endpoint != network_endpoint_requirement(
                http_destination(self._url(source)),
                instance_id=directory.object.instance_id,
                namespace=NetworkNamespace.TASK,
                level=PermissionLevel.READ,
            ) or {str(binding.name) for binding in bindings} != set(
                referenced_secret_names(source.request.arguments)
            ):
                raise PermissionError(
                    "Download authority differs from its source URL or bindings"
                )
            admission = WebTransferAdmission(
                transfer_kind=WebTransferKind.DOWNLOAD,
                source_operation_id=self.operation_id,
                context_id=self.context_id,
                code_run_claim_id=self.origin.claim_message_id,
                goal_epoch=state.record.permission_goal_epoch,
                directory=directory,
                endpoint=endpoint,
                bindings=bindings,
                refusal_aliases=refusal_aliases,
            )
            await self._authorize_held(state, admission, source)
            granted = grant_egress(
                endpoint, revision=self._revision(), lease=AdmissionLease()
            )
            if isinstance(granted, Failure):
                raise PermissionError(granted.failure().sentence)
            return WebTransferGrant(admission, granted.unwrap())

    async def submit_handle_operation(
        self, submission: HandleOperationSubmission
    ) -> None:
        async with self.coordinator.hold():
            state = await self.contexts.snapshot(self.context_id)
            source = self._live_source(state)
            admission = submission.host_admission
            if (
                submission.defer_start
                or submission.operation != "web.download"
                or not isinstance(submission.identity, WebDownloadIdentity)
                or submission.identity.url != self._url(source)
                or not isinstance(admission, WebTransferAdmission)
                or admission.transfer_kind is not WebTransferKind.DOWNLOAD
                or admission.source_operation_id != self.operation_id
                or admission.context_id != self.context_id
                or admission.code_run_claim_id != self.origin.claim_message_id
                or admission.goal_epoch != state.record.permission_goal_epoch
            ):
                raise PermissionError(
                    "Download Handle differs from its admitted CodeRun"
                )
            await self._authorize_held(state, admission, source)
            request = record_handle_request(
                source, submission, admission=admission, requested_at=self.clock()
            )
            await self.commands.submit_held(
                self.context_id,
                Command(
                    command_id=handle_command_id(submission.operation_id, "request"),
                    name=RECORD_SYSCALL_REQUEST,
                    data=request,
                ),
                deadline=self.deadline(),
            )
            await self.commands.submit_held(
                self.context_id,
                handle_started_command(submission.operation_id, self.clock()),
                deadline=self.deadline(),
            )

    def _owned_handle(
        self, state: ContextState, operation_id: OperationId
    ) -> NativeOperationRecord | None:
        record = state.operations.get(operation_id)
        if (
            isinstance(record, NativeOperationRecord)
            and record.context_id == self.context_id
            and record.origin == self.origin
            and record.request.name == "web.download"
            and record.host_handle_source_operation_id == self.operation_id
        ):
            return record
        return None

    def handle_operation_record(
        self, operation_id: OperationId
    ) -> OperationRecord | None:
        return self._owned_handle(
            self.contexts.resident_state(self.context_id), operation_id
        )

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        async with self.coordinator.hold():
            state = await self.contexts.snapshot(self.context_id)
            record = self._owned_handle(state, completion.operation_id)
            if (
                record is None
                or record.request.name != completion.operation
                or handle_public_identity(record) != completion.identity
            ):
                raise PermissionError("Download completion names another Handle")
            if record.outcome is not None:
                return
            await self.commands.submit_held(
                self.context_id,
                handle_completion_command(
                    completion,
                    context_id=self.context_id,
                    owner_run_id=None,
                    command_id=handle_command_id(
                        completion.operation_id, completion.status.value
                    ),
                    occurred_at=self.clock(),
                ),
                deadline=self.deadline(),
            )

    async def _effect_authority_held(
        self, operation_id: OperationId, admission: WebTransferAdmission
    ) -> tuple[ContextLineage, tuple[PermissionRequirement, ...]]:
        state = await self.contexts.snapshot(self.context_id)
        record = self._owned_handle(state, operation_id)
        if (
            record is None
            or record.phase is not OperationPhase.EXECUTING
            or record.host_admission != admission
            or state.record.lifecycle is not ContextLifecycle.OPEN
            or state.record.permission_goal_epoch != admission.goal_epoch
        ):
            raise PermissionUnavailableError(
                web_transfer_requirements(admission),
                reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
            )
        lineage = await self.configurations.lineage_for_held(state)
        require_open_lineage(lineage.nodes)
        configuration = self.configurations.resolve_lineage(lineage)
        for binding in admission.bindings:
            select_secret_materialization(
                binding, configuration=configuration, instance=self.instance_state()
            )
        return lineage, self._ownership(admission, self._source(state))

    def _revision(self) -> object:
        try:
            return self.configurations.permission_revision(self.context_id)
        except (ContextRuntimeUnavailableError, ValueError):
            return object()

    def _write_revision(self, operation_id: OperationId) -> object:
        try:
            state = self.contexts.resident_state(self.context_id)
            record = self._owned_handle(state, operation_id)
            return (
                self._revision(),
                state.record.lifecycle,
                state.record.permission_goal_epoch,
                None if record is None else record.phase,
            )
        except (ContextRuntimeUnavailableError, ValueError):
            return object()

    def web_transfer_operation(
        self, operation_id: OperationId, grant: WebTransferGrant
    ) -> WebTransferOperationPort:
        return WebTransferOperation(
            coordinator=self.coordinator,
            grant=grant,
            read_authority_held=partial(
                self._effect_authority_held, operation_id, grant.admission
            ),
            permission_revision=self._revision,
            write_revision=partial(self._write_revision, operation_id),
        )
