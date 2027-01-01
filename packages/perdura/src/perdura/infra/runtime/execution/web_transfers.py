"""Admit the transfer of a call, and say what it may still do."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.syscall import (
    OperationPhase,
    SyscallName,
)
from perdura.abi.execution.verified_route import (
    AdmissionLease,
)
from perdura.abi.execution.web_transfer_admission import (
    WebTransferAdmission,
    WebTransferGrant,
    WebTransferKind,
    WebTransferOperationPort,
)
from perdura.abi.json import (
    JsonObject,
)
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import (
    FilesystemRefusalAliases,
    NetworkNamespace,
    PermissionLevel,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.abi.plugin.secret_binding_permission import (
    owned_secret_requirements,
)
from perdura.abi.plugin.security import (
    SecretBindingMetadata,
    referenced_secret_names,
)
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextRuntimeUnavailableError,
)
from perdura.app.secret_materialization import (
    select_secret_materialization,
)
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.runtime.egress_grant import grant_egress
from perdura.infra.runtime.execution.long_text_spill import resolve_json_value
from perdura.infra.runtime.execution.recorded_call import RecordedCall
from perdura.infra.runtime.execution.web_transfer_operation import (
    WebTransferOperation,
    web_transfer_requirements,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.now import context_now
from perdura.kernel.context.resolution import (
    ContextLineage,
)
from perdura.kernel.context.rows import (
    OPERATION,
    context_of,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID, InstanceRows
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.records import (
    NativeOperationRecord,
)
from perdura.primitive.identities import (
    OperationId,
)
from returns.result import Failure


@dataclass(frozen=True)
class WebTransfers:
    call: RecordedCall
    filesystem: ContextFilesystemProjection
    instance_state: Callable[[], InstanceRows]

    async def prepare(
        self,
        *,
        directory: PermissionRequirement,
        endpoint: PermissionRequirement,
        bindings: tuple[SecretBindingMetadata, ...],
        refusal_aliases: FilesystemRefusalAliases = (),
    ) -> WebTransferGrant:
        async with self.call.coordinator.hold():
            state = await self.call.live_held()
            source, goal_epoch = await self.call.read(
                lambda rows: (self.call.recorded(rows), self.call.goal_epoch(rows))
            )
            if source.request.name not in {
                SyscallName("web.download"),
                SyscallName("web.request"),
            }:
                raise ContextAccessDenied(
                    "Web transfer admission requires its actual download source"
                )
            if (
                source.phase is not OperationPhase.EXECUTING
                or state.record.lifecycle is not ContextLifecycle.OPEN
            ):
                raise PermissionUnavailableError(
                    (directory, endpoint),
                    reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
                )
            arguments = self._source_arguments(source)
            if {str(binding.name) for binding in bindings} != set(
                referenced_secret_names(arguments)
            ):
                raise ContextAccessDenied(
                    "Web transfer bindings differ from its source secret references"
                )
            raw_url = arguments.get("url") if isinstance(arguments, dict) else None
            if not isinstance(raw_url, str):
                raise ContextAccessDenied("Web transfer source requires its exact URL")
            parts = urlsplit(raw_url)
            if parts.scheme not in {"http", "https"} or not parts.hostname:
                raise ContextAccessDenied(
                    "Web transfer source requires an HTTP endpoint"
                )
            expected = network_endpoint_requirement(
                NetworkDestinationRequirement(
                    host=parts.hostname,
                    port=parts.port or (443 if parts.scheme == "https" else 80),
                ),
                instance_id=LOCAL_INSTANCE_ID,
                namespace=NetworkNamespace.TASK,
                level=PermissionLevel.READ,
            ).object
            if endpoint.object != expected:
                raise ContextAccessDenied(
                    "Web transfer endpoint differs from its actual source URL"
                )
            admission = WebTransferAdmission(
                transfer_kind=WebTransferKind.DOWNLOAD
                if source.request.name == SyscallName("web.download")
                else WebTransferKind.REQUEST,
                source_operation_id=self.call.operation_id,
                context_id=self.call.context_id,
                run_id=None,
                step_id=None,
                code_run_claim_id=self.call.code_claim_id,
                goal_epoch=goal_epoch,
                directory=directory,
                endpoint=endpoint,
                bindings=bindings,
                refusal_aliases=refusal_aliases,
            )
            await self.call.require_permissions_held(
                web_transfer_requirements(admission),
                ownership=self._ownership(admission, source),
                reason="Admit this exact native Web transfer effect",
                refusal_aliases=admission.refusal_aliases,
            )
            # The endpoint was just resolved above, in this hold: grant it once
            # so the transfer's transport does not resolve it again.
            granted = grant_egress(
                admission.endpoint,
                revision=self.call.permission_revision(),
                lease=AdmissionLease(),
            )
            if isinstance(granted, Failure):
                raise ContextAccessDenied(granted.failure().sentence)
            return WebTransferGrant(admission, granted.unwrap())

    def operation(
        self, operation_id: OperationId, grant: WebTransferGrant
    ) -> WebTransferOperationPort:
        if operation_id != self.call.operation_id:
            raise ContextAccessDenied("A Web transfer runs as the call that made it")
        return WebTransferOperation(
            coordinator=self.call.coordinator,
            grant=grant,
            read_authority_held=partial(self._handle_held, grant.admission),
            permission_revision=self.call.permission_revision,
            write_revision=partial(self._write_revision, operation_id),
        )

    def _source_arguments(self, source: NativeOperationRecord) -> JsonObject:
        arguments = resolve_json_value(
            source.request.arguments,
            repository=FilesystemPythonValueRepository(
                context_store_root(self.call.instance_root, self.call.context_id)
            ),
        )
        if not isinstance(arguments, dict):
            raise ContextAccessDenied(
                "Web transfer requires its actual source arguments"
            )
        return arguments

    def _ownership(
        self, admission: WebTransferAdmission, source: NativeOperationRecord
    ) -> tuple[PermissionRequirement, ...]:
        arguments = self._source_arguments(source)
        url = arguments.get("url")
        if not isinstance(url, str):
            raise ContextAccessDenied("Web transfer ownership requires its actual URL")
        parts = urlsplit(url)
        destination = NetworkDestinationRequirement(
            host=parts.hostname or "",
            port=parts.port or (443 if parts.scheme == "https" else 80),
        )
        return (
            *self.filesystem.ownership(LOCAL_INSTANCE_ID, resolve=Path.resolve),
            *(
                (admission.endpoint,)
                if destination.names_task_network_environment
                else ()
            ),
            *owned_secret_requirements(
                web_transfer_requirements(admission),
                context_id=self.call.context_id,
            ),
        )

    def _write_revision(self, operation_id: OperationId) -> object:
        try:
            return (
                self.call.configurations.permission_revision(self.call.context_id),
                *self.call.read_at_once(
                    lambda rows: (
                        self.call.goal_epoch(rows),
                        context_of(rows).lifecycle,
                        None
                        if (record := rows.get(OPERATION, str(operation_id))) is None
                        else record.phase,
                    )
                ),
            )
        except (ContextRuntimeUnavailableError, ValueError):
            return object()

    def _require_source(
        self, rows: RowReader, admission: WebTransferAdmission
    ) -> NativeOperationRecord:
        source = self.call.recorded(rows)
        if (
            admission.context_id != self.call.context_id
            or admission.code_run_claim_id != self.call.code_claim_id
            or admission.source_operation_id != self.call.operation_id
            or admission.goal_epoch != self.call.goal_epoch(rows)
            or source.request.name
            != SyscallName(
                "web.download"
                if admission.transfer_kind is WebTransferKind.DOWNLOAD
                else "web.request"
            )
        ):
            raise ContextAccessDenied(
                "Web transfer admission differs from its actual source"
            )
        return source

    async def _handle_held(
        self, admission: WebTransferAdmission
    ) -> tuple[ContextLineage, tuple[PermissionRequirement, ...]]:
        self.call.coordinator.require_held()
        state, source = await self.call.read(
            lambda rows: (
                context_now(rows),
                self._require_source(rows, admission),
            )
        )
        if (
            source.phase is not OperationPhase.EXECUTING
            or state.record.lifecycle is not ContextLifecycle.OPEN
        ):
            raise PermissionUnavailableError(
                web_transfer_requirements(admission),
                reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
            )
        queries = self.call.configurations
        lineage = await queries.lineage_for_held(state)
        configuration = queries.resolve_lineage(lineage)
        try:
            for binding in admission.bindings:
                select_secret_materialization(
                    binding,
                    configuration=configuration,
                    instance=self.instance_state(),
                )
        except PermissionError:
            raise PermissionUnavailableError(
                web_transfer_requirements(admission),
                reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
            ) from None
        return lineage, self._ownership(admission, source)
