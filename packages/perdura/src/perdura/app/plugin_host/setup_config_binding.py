"""Setup configuration through canonical Instance and Context authorities."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.plugin.gateway import IMSetupSessionStartRequest
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.app.application_boundary import MutationCallContext
from perdura.app.messaging_credential_admission import VerifiedMessagingProfile
from perdura.app.operator_im_setup import OperatorIMSetupAdmission
from perdura.app.plugin.catalog import PluginCatalogRuntime
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId, OperationId, PluginName


class OperatorSetupAdmitter(Protocol):
    async def __call__(
        self,
        call: MutationCallContext,
        request: IMSetupSessionStartRequest,
        session_id: str,
        deadline_at: float,
    ) -> OperatorIMSetupAdmission: ...


class OperatorSetupWriter(Protocol):
    async def __call__(
        self,
        admission: OperatorIMSetupAdmission,
        values: JsonObject,
        authenticated_profile: VerifiedMessagingProfile | None,
    ) -> None: ...


@dataclass
class SetupPluginConfigs:
    lifecycle: PluginCatalogRuntime
    context_config: Callable[[ContextId, str], Awaitable[dict[str, object]]]
    use_cases: PluginUseCases | None = None
    operator_admitter: OperatorSetupAdmitter | None = None
    operator_writer: OperatorSetupWriter | None = None
    context_continuation: (
        Callable[
            [
                ContextId,
                OperationId,
                str,
                str,
                JsonObject,
                float | None,
                VerifiedMessagingProfile | None,
            ],
            Awaitable[None],
        ]
        | None
    ) = None

    def bind(self, use_cases: PluginUseCases) -> None:
        if self.use_cases is not None:
            raise RuntimeError("SetupPluginConfigs is already bound")
        self.use_cases = use_cases

    def bind_operator_setup(
        self,
        admitter: OperatorSetupAdmitter,
        writer: OperatorSetupWriter,
    ) -> None:
        if self.operator_admitter is not None or self.operator_writer is not None:
            raise RuntimeError("Operator setup authority is already bound")
        self.operator_admitter, self.operator_writer = admitter, writer

    async def admit_operator_setup(
        self,
        call: MutationCallContext,
        request: IMSetupSessionStartRequest,
        session_id: str,
        deadline_at: float,
    ) -> OperatorIMSetupAdmission:
        if self.operator_admitter is None:
            raise PermissionError("Operator Context setup authority is not bound")
        return await self.operator_admitter(call, request, session_id, deadline_at)

    def bind_context_continuation(
        self,
        writer: Callable[
            [
                ContextId,
                OperationId,
                str,
                str,
                JsonObject,
                float | None,
                VerifiedMessagingProfile | None,
            ],
            Awaitable[None],
        ],
    ) -> None:
        if self.context_continuation is not None:
            raise RuntimeError(
                "SetupPluginConfigs Context continuation is already bound"
            )
        self.context_continuation = writer

    def read(self, plugin_name: str, *, owner: IMProfileOwner) -> dict[str, object]:
        if owner != IMProfileOwner.instance():
            raise ValueError(
                "Context setup reads require asynchronous owner resolution"
            )
        return self._require_use_cases().read_instance_config(
            self.lifecycle, plugin_name
        )

    async def read_owner(
        self, plugin_name: str, *, owner: IMProfileOwner
    ) -> dict[str, object]:
        if owner.scope is OwnerScopeKind.INSTANCE:
            return self.read(plugin_name, owner=owner)
        return await self.context_config(ContextId(owner.owner_id), plugin_name)

    async def write(
        self,
        plugin_name: str,
        values: dict[str, object],
        idempotency_key: IdempotencyKey,
        *,
        owner: IMProfileOwner,
        lifecycle_operation_id: OperationId | None = None,
        session_id: str | None = None,
        continuation_deadline_at: float | None = None,
        authenticated_profile: VerifiedMessagingProfile | None = None,
        operator_admission: OperatorIMSetupAdmission | None = None,
    ) -> None:
        if operator_admission is not None:
            if (
                owner != IMProfileOwner.context(operator_admission.context_id)
                or plugin_name != str(operator_admission.binding.name)
                or session_id != operator_admission.session_id
                or lifecycle_operation_id is not None
                or self.operator_writer is None
            ):
                raise PermissionError("Operator setup changed its admitted source")
            await self.operator_writer(
                operator_admission,
                validate_json_object_projection(
                    values, location="Operator setup profile values"
                ),
                authenticated_profile,
            )
            return
        if owner.scope is OwnerScopeKind.CONTEXT:
            if (
                lifecycle_operation_id is None
                or session_id is None
                or self.context_continuation is None
            ):
                raise PermissionError(
                    "Context setup writes require their admitted lifecycle operation"
                )
            await self.context_continuation(
                ContextId(owner.owner_id),
                lifecycle_operation_id,
                session_id,
                plugin_name,
                validate_json_object_projection(
                    values,
                    location="SetupPluginConfigs Context continuation values",
                ),
                continuation_deadline_at,
                authenticated_profile,
            )
            return
        if owner != IMProfileOwner.instance() or lifecycle_operation_id is not None:
            raise PermissionError(
                "Instance setup configuration cannot use a Context lifecycle"
            )
        binding = self.lifecycle.state.plugins.binding(PluginName(plugin_name))
        if binding is None:
            raise ValueError(
                "Setup configuration requires its exact Instance Plugin binding"
            )
        await self._require_use_cases().write_instance_config(
            self.lifecycle,
            plugin_name,
            str(binding.version),
            values,
            idempotency_key,
            authenticated_profile=authenticated_profile,
        )

    def _require_use_cases(self) -> PluginUseCases:
        if self.use_cases is None:
            raise RuntimeError("SetupPluginConfigs is not bound to PluginUseCases")
        return self.use_cases
